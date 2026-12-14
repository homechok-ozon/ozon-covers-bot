#!/usr/bin/env python3
"""Бот ротации обложек (главного фото) товаров Ozon с итоговым CTR.

Как пользоваться: положите обложки в папку covers/<артикул или SKU>/ —
бот сам поставит их по очереди, каждую на config.json → days_per_cover суток
(сутки считаются по Москве, как в аналитике Ozon), а когда все простоят и
аналитика подтянется, посчитает показы и CTR каждой обложки и пришлёт итог.

Команды:
  python bot.py run [--dry-run]   плановый запуск (раз в час)
  python bot.py check             проверить ключ, права и папки
  python bot.py show ID           текущие фото товара
  python bot.py report ID         посчитать CTR сейчас (по уже прошедшим дням)
  python bot.py restore ID        вернуть фото, какими они были до ротации

Переменные окружения: OZON_CLIENT_ID, OZON_API_KEY; COVERS_BASE_URL (публичный
адрес папки covers/, по умолчанию raw.githubusercontent.com репозитория);
GITHUB_TOKEN + GITHUB_REPOSITORY — чтобы итог пришёл письмом (через issue).
"""
import csv
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parent
COVERS = ROOT / "covers"
STATE = ROOT / "state.json"
BACKUPS = ROOT / "backups"
REPORTS = ROOT / "reports"
LOG = ROOT / "log.csv"
CONFIG = json.loads((ROOT / "config.json").read_text(encoding="utf-8"))

API = os.environ.get("OZON_API_BASE", "https://api-seller.ozon.ru").rstrip("/")
MSK = ZoneInfo("Europe/Moscow")
LOCAL = ZoneInfo(CONFIG.get("local_tz", "Asia/Novosibirsk"))
IMG_EXT = {".jpg", ".jpeg", ".png"}
IMPORT_METHOD = "/v2/product/pictures/import"


class OzonError(Exception):
    pass


class NotReady(Exception):
    """Аналитика за последний день теста ещё не появилась — попробовать позже."""


def now_msk():
    override = os.environ.get("BOT_NOW")  # для тестов: 2026-12-10 00:05
    if override:
        return datetime.strptime(override, "%Y-%m-%d %H:%M").replace(tzinfo=MSK)
    return datetime.now(MSK)


def local_str(dt):
    return dt.astimezone(LOCAL).strftime("%d.%m.%Y %H:%M")


# ---------------------------------------------------------------- API Ozon

def call(path, body, retries=5):
    cid, key = os.environ.get("OZON_CLIENT_ID"), os.environ.get("OZON_API_KEY")
    if not cid or not key:
        raise OzonError("не заданы OZON_CLIENT_ID и OZON_API_KEY")
    data = json.dumps(body).encode()
    delay = 1
    for attempt in range(retries + 1):
        req = urllib.request.Request(API + path, data=data, method="POST", headers={
            "Client-Id": cid, "Api-Key": key, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read() or b"{}")
        except urllib.error.HTTPError as e:
            text = e.read().decode(errors="replace")[:500]
            if e.code in (429, 500, 502, 503, 504) and attempt < retries:
                ra = e.headers.get("Item-Retry-After")
                time.sleep(float(ra) if ra else delay)
                delay *= 2
                continue
            hint = ""
            if e.code == 403:
                hint = " — у ключа нет нужной роли или подписки"
            raise OzonError(f"{path}: HTTP {e.code}{hint}: {text} "
                            f"trace={e.headers.get('x-o3-trace-id', '')}")
        except urllib.error.URLError as e:
            if attempt < retries:
                time.sleep(delay)
                delay *= 2
                continue
            raise OzonError(f"{path}: нет связи с Ozon: {e.reason}")


def find_product(ident):
    """Артикул продавца или SKU Ozon -> {offer_id, sku, product_id, name}."""
    def pick(items):
        if not items:
            return None
        i = items[0]
        sku = i.get("sku") or next((s.get("sku") for s in i.get("sources", []) if s.get("sku")), None)
        return {"offer_id": str(i["offer_id"]), "sku": int(sku) if sku else None,
                "product_id": int(i["id"]), "name": i.get("name", "")}
    found = pick(call("/v3/product/info/list", {"offer_id": [ident]}).get("items"))
    if not found and ident.isdigit():
        found = pick(call("/v3/product/info/list", {"sku": [int(ident)]}).get("items"))
    if not found and ident.isdigit():
        found = pick(call("/v3/product/info/list", {"product_id": [int(ident)]}).get("items"))
    return found


def as_list(v):
    if not v:
        return []
    return [v] if isinstance(v, str) else [x for x in v if x]


def current_photos(product_id):
    res = call("/v2/product/pictures/info", {"product_id": [str(product_id)]})
    items = res.get("items") or res.get("result", {}).get("items") or []
    item = next((i for i in items if int(i.get("product_id", 0)) == product_id), None)
    if item is None:
        raise OzonError(f"Ozon не вернул фото товара {product_id}")
    primary = as_list(item.get("primary_photo"))
    color = as_list(item.get("color_photo"))
    return {"primary": primary[0] if primary else None,
            "gallery": [u for u in as_list(item.get("photo")) if u not in primary],
            "color": color[0] if color else None}


def set_photos(offer_id, primary, gallery, color):
    item = {"offer_id": offer_id, "primary_image": primary, "images": gallery}
    if color:
        item["color_image"] = color
    res = call(IMPORT_METHOD, {"items": [item]})
    task_id = res.get("task_id") or res.get("result", {}).get("task_id")
    if not task_id:
        raise OzonError(f"Ozon не вернул task_id: {json.dumps(res, ensure_ascii=False)[:300]}")
    deadline = time.time() + 180
    while time.time() < deadline:
        time.sleep(5)
        items = call("/v1/product/import/info", {"task_id": task_id}).get("result", {}).get("items", [])
        it = next((i for i in items if str(i.get("offer_id")) == offer_id), items[0] if items else None)
        if it and it.get("status") == "imported":
            return
        if it and it.get("status") == "failed":
            raise OzonError("Ozon отклонил фото: " + json.dumps(it.get("errors", []), ensure_ascii=False))
    raise OzonError(f"задача {task_id} не обработана за 3 минуты")


def analytics_by_day(sku, d_from, d_to, metrics):
    """{date: [значения метрик]} по одному SKU."""
    out, offset = {}, 0
    while True:
        res = call("/v1/analytics/data", {
            "date_from": d_from.isoformat(), "date_to": d_to.isoformat(),
            "metrics": metrics, "dimension": ["sku", "day"],
            "filters": [{"key": "sku", "op": "EQ", "value": str(sku)}],
            "limit": 1000, "offset": offset})
        rows = res.get("result", {}).get("data", [])
        for r in rows:
            dims = {d.get("id") for d in r.get("dimensions", [])}
            day = next((d for d in dims if len(d or "") == 10 and d[4] == "-"), None)
            if day and str(sku) in dims:
                out[date.fromisoformat(day)] = [float(x or 0) for x in r.get("metrics", [])]
        if len(rows) < 1000:
            return out
        offset += 1000
        time.sleep(0.5)


# ------------------------------------------------------------------ данные

def load_state():
    return json.loads(STATE.read_text(encoding="utf-8")) if STATE.exists() else {}


def save_state(s):
    STATE.write_text(json.dumps(s, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def cover_files(folder):
    return sorted(p.name for p in folder.iterdir() if p.suffix.lower() in IMG_EXT)


def cover_url(folder_name, cover):
    base = os.environ.get("COVERS_BASE_URL")
    if not base:
        repo = os.environ.get("GITHUB_REPOSITORY")
        if not repo:
            raise OzonError("не задан COVERS_BASE_URL (публичный адрес папки covers/)")
        base = f"https://raw.githubusercontent.com/{repo}/{os.environ.get('GITHUB_REF_NAME', 'main')}/covers"
    return f"{base.rstrip('/')}/{urllib.parse.quote(folder_name)}/{urllib.parse.quote(cover)}"


def periods(p):
    """[(индекс, обложка, первый день, последний день)] — дни по Москве."""
    start, d = date.fromisoformat(p["start"]), CONFIG["days_per_cover"]
    return [(i, c, start + timedelta(days=i * d), start + timedelta(days=i * d + d - 1))
            for i, c in enumerate(p["covers"])]


def log(ident, text):
    new = not LOG.exists()
    with LOG.open("a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        if new:
            w.writerow(["время (местное)", "товар", "событие"])
        w.writerow([local_str(now_msk()), ident, text])


def write_schedule(state):
    """schedule.csv — понятная человеку таблица: что когда стоит (её пишет бот)."""
    with (ROOT / "schedule.csv").open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.writer(f, delimiter=";")
        w.writerow(["товар", "обложка", "с (местное)", "по (местное)", "статус"])
        for ident, p in state.items():
            for i, c, d1, d2 in periods(p):
                t1 = datetime.combine(d1, datetime.min.time(), MSK)
                t2 = datetime.combine(d2 + timedelta(days=1), datetime.min.time(), MSK)
                st = "стоит сейчас" if p.get("applied") == i and not p.get("finished") else (
                    "простояла" if t2 <= now_msk() else "ожидает")
                w.writerow([ident, c, local_str(t1), local_str(t2), st])


# ------------------------------------------------------------------- отчёт

def build_report(ident, p, partial=False):
    m = CONFIG["metrics"]
    keys = [m["impressions"], m["clicks"]]
    today = now_msk().date()
    pers = [x for x in periods(p) if x[2] < today] if partial else periods(p)
    if not pers:
        raise OzonError("ещё ни одна обложка не простояла полный день")
    last = min(pers[-1][3], today - timedelta(days=1))
    data = analytics_by_day(p["sku"], pers[0][2], last, keys)
    waited = (today - pers[-1][3]).days
    if not partial and not data.get(last, [0])[0] and waited < 5:
        raise NotReady(f"в аналитике ещё нет данных за {last:%d.%m}")
    lines, rows = [], []
    for i, c, d1, d2 in pers:
        days = [d1 + timedelta(days=k) for k in range((min(d2, last) - d1).days + 1)]
        imp = sum(data.get(d, [0, 0])[0] for d in days)
        clk = sum(data.get(d, [0, 0])[1] for d in days)
        ctr = clk / imp * 100 if imp else 0.0
        rows.append((c, d1, d2, imp, clk, ctr))
    best = max(rows, key=lambda r: r[5])
    url = cover_url
    lines.append(f"## {p.get('name') or ident}")
    lines.append(f"Артикул {p['offer_id']}, SKU {p['sku']}. Каждая обложка стояла {CONFIG['days_per_cover']} дн., "
                 f"даты по Москве. CTR = клики / показы.\n")
    lines.append("| Обложка | Период | Показы | Клики | CTR |")
    lines.append("|---|---|--:|--:|--:|")
    for c, d1, d2, imp, clk, ctr in sorted(rows, key=lambda r: -r[5]):
        mark = " 🏆" if (c, d1) == (best[0], best[1]) else ""
        lines.append(f"| [{c}]({url(ident, c)}){mark} | {d1:%d.%m}–{d2:%d.%m} | {imp:,.0f} | {clk:,.0f} | {ctr:.2f}% |"
                     .replace(",", " "))
    lines.append(f"\nПоказы — «{m['impressions_title']}», клики — «{m['clicks_title']}», "
                 f"за период, пока стояла обложка.")
    has_data = any(r[3] for r in rows)
    if not has_data:
        lines.append("\n⚠️ Ozon вернул нулевые показы — проверьте роль «Аналитика» и подписку Premium.")
    return "\n".join(lines) + "\n", (best[0] if has_data else None)


def md_to_tg(md):
    """Markdown-итог -> HTML для Telegram (таблица -> строки)."""
    import html
    import re
    out = []
    for line in md.splitlines():
        if line.startswith("|---") or line.startswith("| Обложка"):
            continue
        m = re.match(r"\| \[(.+?)\]\(.*?\)(.*?) \| (.+?) \| (.+?) \| (.+?) \| (.+?) \|", line)
        if m:
            c, mark, per, imp, clk, ctr = m.groups()
            out.append(f"{html.escape(c)}{mark} — CTR <b>{ctr}</b>, показы {imp}, клики {clk} ({per})")
            continue
        line = re.sub(r"^## (.*)", r"<b>\1</b>", html.escape(line))
        line = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", line)
        out.append(line)
    return "\n".join(out).strip()


def notify_tg(text, photo_url=None):
    token, chat = os.environ.get("TG_BOT_TOKEN"), os.environ.get("TG_CHAT_ID")
    if not token or not chat:
        return
    for cid in [c for c in chat.replace(" ", "").split(",") if c]:
        calls = [("sendMessage", {"chat_id": cid, "text": text[:4000], "parse_mode": "HTML"})]
        if photo_url:
            calls.append(("sendPhoto", {"chat_id": cid, "photo": photo_url, "caption": "🏆 Лучшая обложка"}))
        for method, body in calls:
            req = urllib.request.Request(f"https://api.telegram.org/bot{token}/{method}", method="POST",
                                         data=json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"})
            try:
                urllib.request.urlopen(req, timeout=30).read()
            except urllib.error.HTTPError as e:
                raise OzonError(f"Telegram {method}: HTTP {e.code} {e.read().decode(errors='replace')[:200]}")
            except urllib.error.URLError as e:
                print("Telegram:", e)


def notify(title, body):
    """Итог — issue в репозитории: GitHub пришлёт его владельцу письмом."""
    token, repo = os.environ.get("GITHUB_TOKEN"), os.environ.get("GITHUB_REPOSITORY")
    if not token or not repo:
        print("(GITHUB_TOKEN не задан — итог только в файле reports/)")
        return
    owner = os.environ.get("GITHUB_REPOSITORY_OWNER")
    if owner:
        body = f"@{owner}\n\n{body}"
    req = urllib.request.Request(f"https://api.github.com/repos/{repo}/issues", method="POST",
                                 data=json.dumps({"title": title, "body": body}).encode(),
                                 headers={"Authorization": f"Bearer {token}",
                                          "Accept": "application/vnd.github+json"})
    try:
        urllib.request.urlopen(req, timeout=30).read()
    except urllib.error.URLError as e:
        print("не удалось создать issue:", e)


# ----------------------------------------------------------------- команды

def cmd_run(dry=False):
    state = load_state()
    now = now_msk()
    today = now.date()
    errors = 0
    COVERS.mkdir(exist_ok=True)

    # 1. новые папки -> новые ротации (старт со следующих суток по Москве)
    for folder in sorted(x for x in COVERS.iterdir() if x.is_dir()):
        ident = folder.name
        if ident in state:
            continue
        covers = cover_files(folder)
        if len(covers) < 2:
            print(f"{ident}: в папке меньше 2 обложек — жду")
            continue
        try:
            prod = find_product(ident)
            if not prod:
                raise OzonError("товар не найден ни по артикулу, ни по SKU")
            if not prod["sku"]:
                raise OzonError("у товара ещё нет SKU (не прошёл модерацию?)")
        except OzonError as e:
            errors += 1
            print(f"{ident}: ОШИБКА {e}")
            continue
        start = today + timedelta(days=1)
        state[ident] = {**prod, "covers": covers, "start": start.isoformat(), "applied": None}
        print(f"{ident}: новая ротация, {len(covers)} обложек, старт {start:%d.%m} 00:00 МСК")
        if not dry:
            log(ident, f"запланирована ротация {len(covers)} обложек с {start:%d.%m}")

    # 2. смены и итоги
    for ident, p in state.items():
        if p.get("reported") or p.get("stopped"):
            continue
        pers = periods(p)
        current = next((x for x in pers if x[2] <= today <= x[3]), None)
        try:
            if current and p.get("applied") != current[0]:
                i, c = current[0], current[1]
                print(f"{ident}: ставлю обложку {i + 1}/{len(pers)} {c}")
                if not dry:
                    photos = current_photos(p["product_id"])
                    if p.get("applied") is None and "original" not in p:
                        p["original"] = photos  # как было до ротации — для restore
                    BACKUPS.mkdir(exist_ok=True)
                    (BACKUPS / f"{ident}_{now:%Y-%m-%d_%H-%M}.json").write_text(
                        json.dumps(photos, ensure_ascii=False, indent=2), encoding="utf-8")
                    set_photos(p["offer_id"], cover_url(ident, c), photos["gallery"], photos["color"])
                    p["applied"] = i
                    log(ident, f"обложка {i + 1}/{len(pers)}: {c}")
                    save_state(state)

            end = pers[-1][3]
            if today > end and not p.get("finished"):
                p["finished"] = True
                print(f"{ident}: ротация закончена, жду аналитику, чтобы поставить лучшую")
                if not dry:
                    log(ident, "ротация закончена")
                    save_state(state)

            if today >= end + timedelta(days=1 + CONFIG.get("report_delay_days", 2)):
                print(f"{ident}: считаю итог")
                rep, winner = build_report(ident, p)
                if not dry and winner and CONFIG.get("set_winner", True):
                    photos = current_photos(p["product_id"])
                    set_photos(p["offer_id"], cover_url(ident, winner), photos["gallery"], photos["color"])
                    log(ident, f"поставлена лучшая обложка: {winner}")
                    rep += f"\n✅ На главное фото поставлена лучшая обложка: **{winner}**.\n"
                elif winner is None:
                    rep += "\nЛучшую обложку не ставил: нет данных аналитики.\n"
                if not dry:
                    REPORTS.mkdir(exist_ok=True)
                    (REPORTS / f"{ident}.md").write_text(rep, encoding="utf-8")
                    notify(f"Итог обложек: {p.get('name') or ident}", rep)
                    notify_tg("✅ <b>Тест обложек завершён</b>\n\n" + md_to_tg(rep),
                              cover_url(ident, winner) if winner else None)
                    p["reported"] = True
                    log(ident, "итог отправлен")
                    save_state(state)
                else:
                    print(rep)
        except NotReady as e:
            print(f"{ident}: итог пока не считаю — {e}; проверю через час")
        except OzonError as e:
            errors += 1
            print(f"{ident}: ОШИБКА {e}")
            if not dry:
                log(ident, f"ошибка: {e}")

    if not dry:
        save_state(state)
        write_schedule(state)
    return 1 if errors else 0


def cmd_check():
    problems = 0
    roles = call("/v1/roles", {})
    methods = {m for r in roles.get("roles", []) for m in r.get("methods", [])}
    print("Ключ действует до:", roles.get("expires_at", "?"))
    for m in (IMPORT_METHOD, "/v2/product/pictures/info", "/v3/product/info/list",
              "/v1/product/import/info", "/v1/analytics/data"):
        ok = m in methods
        problems += not ok
        print(f"  {'ок ' if ok else 'НЕТ'} {m}")
    for folder in sorted(x for x in COVERS.iterdir() if x.is_dir()) if COVERS.exists() else []:
        prod = find_product(folder.name)
        n = len(cover_files(folder))
        if not prod:
            problems += 1
            print(f"  {folder.name}: НЕ НАЙДЕН на Ozon")
        else:
            print(f"  {folder.name}: {prod['name'][:50]} (SKU {prod['sku']}), обложек: {n}, "
                  f"ротация {n * CONFIG['days_per_cover']} дн.")
    print("Всё в порядке" if not problems else f"Проблем: {problems}")
    return 1 if problems else 0


def get_p(ident):
    p = load_state().get(ident)
    if not p:
        raise OzonError("этого товара нет в ротации (state.json)")
    return p


def cmd_show(ident):
    prod = find_product(ident)
    if not prod:
        raise OzonError("товар не найден")
    ph = current_photos(prod["product_id"])
    print("Главное:", ph["primary"])
    for i, u in enumerate(ph["gallery"], 2):
        print(f"{i:>2}. {u}")
    return 0


def cmd_report(ident):
    print(build_report(ident, get_p(ident), partial=True)[0])
    return 0


def cmd_metrics(ident):
    """Показы и клики товара за последние 7 дней — проверка, что аналитика отдаёт данные."""
    prod = find_product(ident)
    if not prod:
        raise OzonError("товар не найден")
    m = CONFIG["metrics"]
    today = now_msk().date()
    data = analytics_by_day(prod["sku"], today - timedelta(days=7), today - timedelta(days=1),
                            [m["impressions"], m["clicks"]])
    print(f"{prod['name'][:60]} (SKU {prod['sku']})")
    print("день        показы   клики   CTR")
    for d in sorted(data):
        imp, clk = data[d]
        print(f"{d:%d.%m}   {imp:>9,.0f} {clk:>7,.0f}  {(clk / imp * 100 if imp else 0):5.2f}%".replace(",", " "))
    if not data:
        print("Ozon не вернул данных — проверьте подписку Premium")
    return 0


def cmd_search(text):
    """Товары кабинета, в названии или артикуле которых есть text."""
    ids, last = [], ""
    while True:
        r = call("/v3/product/list", {"filter": {"visibility": "ALL"}, "last_id": last, "limit": 1000}).get("result", {})
        ids += [i["product_id"] for i in r.get("items", [])]
        last = r.get("last_id")
        if not last or not r.get("items"):
            break
    text = text.lower()
    found = 0
    for k in range(0, len(ids), 1000):
        for i in call("/v3/product/info/list", {"product_id": ids[k:k + 1000]}).get("items", []):
            if text in (i.get("name", "") + " " + str(i.get("offer_id"))).lower():
                found += 1
                sku = i.get("sku") or next((x.get("sku") for x in i.get("sources", []) if x.get("sku")), "")
                print(f"SKU {sku} | ID {i['id']} | {i['offer_id']} | {i.get('name', '')[:80]}")
    print(f"Всего товаров в кабинете: {len(ids)}, найдено: {found}")
    return 0


def cmd_restore(ident):
    p = get_p(ident)
    o = p.get("original")
    if not o:
        raise OzonError("исходные фото не сохранены (ротация ещё не начиналась)")
    set_photos(p["offer_id"], o["primary"], o["gallery"], o.get("color"))
    state = load_state()
    state[ident]["stopped"] = True
    save_state(state)
    log(ident, "ротация остановлена, фото возвращены")
    print("Фото возвращены как до ротации, ротация остановлена")
    return 0


def cmd_tgtest():
    if not os.environ.get("TG_BOT_TOKEN") or not os.environ.get("TG_CHAT_ID"):
        raise OzonError("в GitHub не заданы секреты TG_BOT_TOKEN и TG_CHAT_ID")
    notify_tg("✅ Бот обложек подключён: итог теста придёт сюда.")
    print("Тестовое сообщение отправлено в Telegram")
    return 0


def main(argv):
    cmds = {"tgtest": lambda a: cmd_tgtest(), "run": lambda a: cmd_run("--dry-run" in a), "check": lambda a: cmd_check(),
            "show": lambda a: cmd_show(a[0]), "metrics": lambda a: cmd_metrics(a[0]), "search": lambda a: cmd_search(" ".join(a)), "report": lambda a: cmd_report(a[0]),
            "restore": lambda a: cmd_restore(a[0])}
    if not argv or argv[0] not in cmds or (argv[0] in ("show", "report", "restore", "metrics", "search") and len(argv) < 2):
        print(__doc__)
        return 2
    try:
        return cmds[argv[0]](argv[1:])
    except OzonError as e:
        print("ОШИБКА:", e)
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

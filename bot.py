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

Переменные окружения: OZON_CLIENT_ID, OZON_API_KEY (+ OZON2_… для второго кабинета); COVERS_BASE_URL (публичный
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

ACC = 1           # текущий кабинет Ozon (номер)
_STORE_NAMES = {}


def accounts():
    """{номер: (client_id, api_key)} — все кабинеты, ключи которых заданы."""
    out = {}
    for n, prefix in ((1, "OZON"), (2, "OZON2"), (3, "OZON3")):
        cid, key = os.environ.get(f"{prefix}_CLIENT_ID"), os.environ.get(f"{prefix}_API_KEY")
        if cid and key:
            out[n] = (cid, key)
    return out


def use_account(n):
    global ACC
    ACC = int(n or 1)


def store_name(n=None):
    """Название магазина: config.json → stores, иначе из кабинета Ozon."""
    n = int(n or ACC)
    custom = CONFIG.get("stores", {}).get(str(n))
    if custom:
        return custom
    if n not in _STORE_NAMES:
        name = None
        prev = ACC
        try:
            use_account(n)
            r = call("/v1/seller/info", {}, retries=1)
            for path in (("company", "name"), ("name",), ("result", "company_name"),
                         ("result", "name"), ("company_name",)):
                v = r
                for k in path:
                    v = v.get(k) if isinstance(v, dict) else None
                if isinstance(v, str) and v.strip():
                    name = v.strip()
                    break
        except OzonError:
            pass
        finally:
            use_account(prev)
        _STORE_NAMES[n] = name or f"Кабинет {n}"
    return _STORE_NAMES[n]


def call(path, body, retries=5):
    creds = accounts().get(ACC)
    if not creds:
        raise OzonError(f"не заданы ключи кабинета {ACC} (OZON{'' if ACC == 1 else ACC}_CLIENT_ID / _API_KEY)")
    cid, key = creds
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
    """Ищет товар во всех кабинетах; ставит найденный кабинет текущим."""
    for n in accounts():
        use_account(n)
        prod = _find_in_account(ident)
        if prod:
            prod["account"] = n
            return prod
    use_account(1)
    return None


def _find_in_account(ident):
    """Артикул продавца, SKU или ID товара -> {offer_id, sku, product_id, name}."""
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
    use_account(p.get("account", 1))
    m = CONFIG["metrics"]
    keys = list(dict.fromkeys([m["impressions"], m["clicks"], CART_TOCART, CART_VIEWS]))
    i_tc, i_vw = keys.index(CART_TOCART), keys.index(CART_VIEWS)
    today = now_msk().date()
    pers = [x for x in periods(p) if x[2] < today] if partial else periods(p)
    if not pers:
        raise OzonError("ещё ни одна обложка не простояла полный день")
    last = min(pers[-1][3], today - timedelta(days=1))
    base_days = CONFIG.get("baseline_days", 14)
    start = date.fromisoformat(p["start"])
    test_len = len(periods(p)) * CONFIG["days_per_cover"]
    data = analytics_by_day(p["sku"], start - timedelta(days=max(base_days, test_len)), last, keys)
    waited = (today - pers[-1][3]).days
    if not partial and not data.get(last, [0])[0] and waited < 5:
        raise NotReady(f"в аналитике ещё нет данных за {last:%d.%m}")

    def col(d, k):
        v = data.get(d)
        return v[k] if v else 0.0

    bdays = [start - timedelta(days=k) for k in range(1, base_days + 1)]
    b_imp = sum(col(d, 0) for d in bdays)
    b_clk = sum(col(d, 1) for d in bdays)
    b_ctr = b_clk / b_imp * 100 if b_imp else None

    def cart(d1, d2):
        days = [d1 + timedelta(days=k) for k in range((d2 - d1).days + 1)]
        tc, vw = sum(col(d, i_tc) for d in days), sum(col(d, i_vw) for d in days)
        sv = sum(col(d, 0) for d in days)
        # CR1 = CTR × конверсия в корзину = добавления в корзину из карточки / показы в поиске и каталоге
        return {"from": d1.isoformat(), "to": d2.isoformat(), "tocart": tc, "views": vw, "search": sv,
                "conv": round(tc / vw * 100, 4) if vw else None,
                "cr1": round(tc / sv * 100, 4) if sv else None}

    cart_before = cart(start - timedelta(days=test_len), start - timedelta(days=1))
    cart_during = cart(start, last)

    lines, rows, cover_cart = [], [], {}
    for i, c, d1, d2 in pers:
        days = [d1 + timedelta(days=k) for k in range((min(d2, last) - d1).days + 1)]
        imp = sum(col(d, 0) for d in days)
        clk = sum(col(d, 1) for d in days)
        ctr = clk / imp * 100 if imp else 0.0
        rows.append((c, d1, d2, imp, clk, ctr))
        cover_cart[(c, d1)] = cart(d1, min(d2, last))
    best = max(rows, key=lambda r: r[5])
    url = cover_url

    def delta(ctr):
        if b_ctr is None:
            return "—"
        d = ctr - b_ctr
        return f"{d:+.2f} п.п.".replace("-", "−")

    store = p.get("store") or store_name(p.get("account", 1))
    lines.append(f"## {store} · {p['offer_id']}")
    lines.append(f"{p.get('name') or ''}")
    lines.append(f"SKU {p['sku']}. Каждая обложка стояла {CONFIG['days_per_cover']} дн., "
                 f"даты по Москве. CTR = клики / показы.\n")
    if b_ctr is not None:
        n_imp, n_clk = f"{b_imp:,.0f}".replace(",", " "), f"{b_clk:,.0f}".replace(",", " ")
        lines.append(f"**CTR до теста: {b_ctr:.2f}%** — {base_days} дн. до старта "
                     f"({bdays[-1]:%d.%m}–{bdays[0]:%d.%m}), показы {n_imp}, клики {n_clk}\n")
    else:
        lines.append(f"CTR до теста: нет данных за {base_days} дн. до старта\n")
    lines.append(cart_line(cart_before, cart_during))
    lines.append(cr1_line(cart_before, cart_during))
    lines.append("CR1 по обложкам: " + ", ".join(
        f"{c} {_fmt_pct(cover_cart[(c, d1)]['cr1'])}" for c, d1, d2, *_ in rows) + "\n")
    lines.append("| Обложка | Период | Показы | Клики | CTR | К «до» |")
    lines.append("|---|---|--:|--:|--:|--:|")
    for c, d1, d2, imp, clk, ctr in sorted(rows, key=lambda r: -r[5]):
        mark = " 🏆" if (c, d1) == (best[0], best[1]) else ""
        lines.append((f"| [{c}]({url(ident, c)}){mark} | {d1:%d.%m}–{d2:%d.%m} | {imp:,.0f} | {clk:,.0f} | "
                      f"{ctr:.2f}% |").replace(",", " ") + f" {delta(ctr)} |")
    lines.append(f"\nПоказы — «{m['impressions_title']}», клики — «{m['clicks_title']}», "
                 f"за период, пока стояла обложка.")
    lines.append("Все цифры — по данным API Ozon: они отличаются от кабинетных (CTR ниже, конверсия в корзину выше), сравнивать стоит разницу «до» и «после», "
                 "а не проценты с кабинетом.")
    has_data = any(r[3] for r in rows)
    if not has_data:
        lines.append("\n⚠️ Ozon вернул нулевые показы — проверьте роль «Аналитика» и подписку Premium.")
    winner = best[0] if has_data else None
    result = {
        "baseline": {"ctr": round(b_ctr, 4) if b_ctr is not None else None, "imp": b_imp, "clk": b_clk,
                     "days": base_days},
        "covers": [{"cover": c, "from": d1.isoformat(), "to": d2.isoformat(), "imp": imp, "clk": clk,
                    "ctr": round(ctr, 4), "cart": cover_cart[(c, d1)]["conv"], "cr1": cover_cart[(c, d1)]["cr1"]}
                   for c, d1, d2, imp, clk, ctr in rows],
        "cart": {"before": cart_before, "during": cart_during},
        "winner": winner,
    }
    return "\n".join(lines) + "\n", winner, result


CART_TOCART, CART_VIEWS = "hits_tocart_pdp", "session_view_pdp"


def _fmt_pct(x):
    return "—" if x is None else f"{x:.2f}%"


def cart_line(before, during):
    """Строка про конверсию из карточки в корзину: до теста и за время теста."""
    d1, d2 = date.fromisoformat(before["from"]), date.fromisoformat(before["to"])
    t1, t2 = date.fromisoformat(during["from"]), date.fromisoformat(during["to"])
    s = (f"🛒 **Конверсия из карточки в корзину (API):** до теста {_fmt_pct(before['conv'])} "
         f"({(d2 - d1).days + 1} дн., {d1:%d.%m}–{d2:%d.%m}) → за тест {_fmt_pct(during['conv'])} "
         f"({(t2 - t1).days + 1} дн., {t1:%d.%m}–{t2:%d.%m})")
    if before["conv"] is not None and during["conv"] is not None:
        s += f", {during['conv'] - before['conv']:+.2f} п.п.".replace("-", "−")
    return s


def cr1_line(before, during):
    """CR1 = CTR × конверсия в корзину: эффективность обложки и карточки вместе."""
    s = (f"🎯 **CR1 (CTR × в корзину):** до теста {_fmt_pct(before.get('cr1'))} → за тест {_fmt_pct(during.get('cr1'))}")
    if before.get("cr1") is not None and during.get("cr1") is not None:
        s += f", {during['cr1'] - before['cr1']:+.2f} п.п.".replace("-", "−")
    return s


def md_to_tg(md):
    """Markdown-итог -> HTML для Telegram (таблица -> строки)."""
    import html
    import re
    out = []
    for line in md.splitlines():
        if line.startswith("|---") or line.startswith("| Обложка"):
            continue
        m = re.match(r"\| \[(.+?)\]\(.*?\)(.*?) \| (.+?) \| (.+?) \| (.+?) \| (.+?) \| (.+?) \|", line)
        if m:
            c, mark, per, imp, clk, ctr, dl = m.groups()
            dl = "" if dl == "—" else f" ({dl} к «до»)"
            out.append(f"{html.escape(c)}{mark} — CTR <b>{ctr}</b>{dl}, показы {imp}, клики {clk}, {per}")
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
        state[ident] = {**prod, "store": store_name(prod["account"]), "covers": covers,
                        "start": start.isoformat(), "applied": None}
        print(f"{ident}: новая ротация, {len(covers)} обложек, старт {start:%d.%m} 00:00 МСК")
        if not dry:
            log(ident, f"запланирована ротация {len(covers)} обложек с {start:%d.%m}")

    # 2. смены и итоги
    for ident, p in state.items():
        use_account(p.get("account", 1))
        if not p.get("account") or not p.get("store"):
            p["account"] = p.get("account", 1)
            p["store"] = store_name(p["account"])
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
                rep, winner, result = build_report(ident, p)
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
                    notify(f"Итог обложек: {p.get('store', '')} · {p['offer_id']}", rep)
                    notify_tg(f"✅ <b>Тест обложек завершён</b> · 🏪 {p.get('store', '')}\n\n" + md_to_tg(rep),
                              cover_url(ident, winner) if winner else None)
                    p["reported"] = True
                    p["result"] = {**result, "set_winner": bool(winner and CONFIG.get("set_winner", True)),
                                   "reported_at": now_msk().date().isoformat()}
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
    accs = accounts()
    if not accs:
        raise OzonError("не задан ни один ключ Ozon")
    for n in accs:
        use_account(n)
        print(f"== Кабинет {n}: {store_name(n)}")
        roles = call("/v1/roles", {})
        methods = {m for r in roles.get("roles", []) for m in r.get("methods", [])}
        print("Ключ действует до:", roles.get("expires_at", "?"))
        for m in (IMPORT_METHOD, "/v2/product/pictures/info", "/v3/product/info/list",
                  "/v1/product/import/info", "/v1/analytics/data"):
            ok = m in methods
            problems += not ok
            print(f"  {'ок ' if ok else 'НЕТ'} {m}")
    state = load_state()
    for folder in sorted(x for x in COVERS.iterdir() if x.is_dir()) if COVERS.exists() else []:
        if folder.name in state:
            continue
        prod = find_product(folder.name)
        n = len(cover_files(folder))
        if not prod:
            problems += 1
            print(f"  {folder.name}: НЕ НАЙДЕН ни в одном кабинете")
        else:
            print(f"  {folder.name}: {store_name(prod['account'])} · {prod['offer_id']}, обложек: {n}")
    print("Всё в порядке" if not problems else f"Проблем: {problems}")
    return 1 if problems else 0


def get_p(ident):
    p = load_state().get(ident)
    if not p:
        raise OzonError("этого товара нет в ротации (state.json)")
    use_account(p.get("account", 1))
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


def cmd_probe(ident, metrics="session_view_pdp,hits_tocart_pdp,conv_tocart_pdp"):
    """Сырые метрики аналитики по дням за 7 дней (для сверки с кабинетом)."""
    prod = find_product(ident)
    if not prod:
        raise OzonError("товар не найден")
    ms = metrics.split(",")
    today = now_msk().date()
    data = analytics_by_day(prod["sku"], today - timedelta(days=7), today - timedelta(days=1), ms)
    print(f"{prod['offer_id']} (SKU {prod['sku']})")
    print("день   " + "  ".join(ms))
    for d in sorted(data):
        print(f"{d:%d.%m}  " + "  ".join(f"{v:g}" for v in data[d]))
    return 0


def cmd_probeperiod(ident, d_from, d_to, metrics):
    """Метрики за весь период одной цифрой (dimension sku) — как в кабинете за выбранные даты."""
    prod = find_product(ident)
    ms = metrics.split(",")
    for m in ms:
        try:
            res = call("/v1/analytics/data", {"date_from": d_from, "date_to": d_to, "metrics": [m],
                                              "dimension": ["sku"],
                                              "filters": [{"key": "sku", "op": "EQ", "value": str(prod["sku"])}],
                                              "limit": 10, "offset": 0}, retries=2)
            rows = res.get("result", {}).get("data", [])
            print(m, [r.get("metrics") for r in rows])
        except OzonError as e:
            print(m, "ОШИБКА", str(e)[:150])
    return 0


def cmd_search(text):
    """Товары всех кабинетов, в названии или артикуле которых есть text."""
    for n in accounts():
        use_account(n)
        print(f"== {store_name(n)}")
        _search_account(text)
    return 0


def _search_account(text):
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


def cmd_backfill():
    """Сохранить результаты в state.json для уже завершённых тестов (для архива)."""
    state = load_state()
    for ident, p in state.items():
        if not p.get("reported") or p.get("result"):
            continue
        use_account(p.get("account", 1))
        try:
            _, winner, result = build_report(ident, p)
        except (OzonError, NotReady) as e:
            print(f"{ident}: не удалось — {e}")
            continue
        # победителя бот уже поставил при итоге; берём его из журнала, если он отличается
        logged, when = None, None
        if LOG.exists():
            for line in LOG.read_text(encoding="utf-8-sig").splitlines():
                if f";{ident};поставлена лучшая обложка: " in line:
                    logged = line.rsplit(": ", 1)[1].strip()
                if f";{ident};итог отправлен" in line:
                    when = datetime.strptime(line.split(";")[0][:10], "%d.%m.%Y").date().isoformat()
        p["result"] = {**result, "winner": logged or winner, "set_winner": bool(logged),
                       "reported_at": when or now_msk().date().isoformat()}
        print(f"{ident}: сохранено, победитель {p['result']['winner']}")
    save_state(state)
    return 0


def cmd_cartfill():
    """Дописать конверсию в корзину в результаты уже завершённых тестов (архив)."""
    state = load_state()
    for ident, p in state.items():
        if not p.get("reported") or not p.get("result"):
            continue
        use_account(p.get("account", 1))
        try:
            _, _, result = build_report(ident, p)
        except (OzonError, NotReady) as e:
            print(f"{ident}: не удалось — {e}")
            continue
        p["result"]["cart"] = result["cart"]
        by = {(c["cover"], c["from"]): c.get("cart") for c in result["covers"]}
        by1 = {(c["cover"], c["from"]): c.get("cr1") for c in result["covers"]}
        for c in p["result"].get("covers", []):
            c["cart"] = by.get((c["cover"], c["from"]))
            c["cr1"] = by1.get((c["cover"], c["from"]))
        print(f"{ident}: " + cart_line(result["cart"]["before"], result["cart"]["during"]))
        print(f"{ident}: " + cr1_line(result["cart"]["before"], result["cart"]["during"]))
    save_state(state)
    return 0


def cmd_tgtest():
    if not os.environ.get("TG_BOT_TOKEN") or not os.environ.get("TG_CHAT_ID"):
        raise OzonError("в GitHub не заданы секреты TG_BOT_TOKEN и TG_CHAT_ID")
    notify_tg("✅ Бот обложек подключён: итог теста придёт сюда.")
    print("Тестовое сообщение отправлено в Telegram")
    return 0


def main(argv):
    cmds = {"probe": lambda a: cmd_probe(*a[:2]), "probeperiod": lambda a: cmd_probeperiod(*a[:4]), "tgtest": lambda a: cmd_tgtest(), "cartfill": lambda a: cmd_cartfill(), "backfill": lambda a: cmd_backfill(), "run": lambda a: cmd_run("--dry-run" in a), "check": lambda a: cmd_check(),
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

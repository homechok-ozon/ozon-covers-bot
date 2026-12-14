// Telegram-бот теста обложек Ozon — Cloudflare Worker.
//
// Команды в Telegram:
//   /sku 4812546408   (или просто 4812546408) — текущая обложка, лучшая на сейчас, сколько осталось
//   /list             — все тесты
//
// Секреты Worker (Settings → Variables and Secrets):
//   TG_BOT_TOKEN      — токен бота от @BotFather
//   OZON_CLIENT_ID    — Client-Id Ozon
//   OZON_API_KEY      — ключ API Ozon (роль «Аналитика»)
//   ALLOWED_CHAT_IDS  — кому бот отвечает, через запятую (свой id бот покажет при первом сообщении)
// Переменная (не секрет):
//   REPO              — homechok-ozon/ozon-covers-bot
//
// Один раз после публикации откройте в браузере https://<адрес-воркера>/setup — бот подключится к Telegram.

const MSK_OFFSET_H = 3;
const LOCAL_OFFSET_H = 7; // Новосибирск

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const secret = await webhookSecret(env);

    if (url.pathname === "/setup") {
      const r = await tg(env, "setWebhook", {
        url: `${url.origin}/tg`,
        secret_token: secret,
        allowed_updates: ["message"],
      });
      await tg(env, "setMyCommands", {
        commands: [
          { command: "sku", description: "Состояние теста: /sku 4812546408" },
          { command: "list", description: "Все тесты" },
        ],
      });
      return new Response(r.ok ? "Готово: бот подключён к Telegram." : "Ошибка: " + JSON.stringify(r),
        { headers: { "content-type": "text/plain; charset=utf-8" } });
    }

    if (url.pathname === "/tg" && request.method === "POST") {
      if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== secret) {
        return new Response("forbidden", { status: 403 });
      }
      const update = await request.json();
      const msg = update.message;
      if (msg && msg.text) {
        try {
          await handle(env, msg);
        } catch (e) {
          await send(env, msg.chat.id, "Ошибка: " + esc(String(e && e.message || e)));
        }
      }
      return new Response("ok");
    }

    return new Response("Бот обложек Ozon работает.", { headers: { "content-type": "text/plain; charset=utf-8" } });
  },
};

// ---------------------------------------------------------------- команды

async function handle(env, msg) {
  const chatId = msg.chat.id;
  const allowed = String(env.ALLOWED_CHAT_IDS || "").split(/[,\s]+/).filter(Boolean);
  if (!allowed.includes(String(chatId))) {
    await send(env, chatId,
      `Доступ закрыт.\nВаш chat id: <code>${chatId}</code>\n` +
      `Добавьте его в ALLOWED_CHAT_IDS в настройках Cloudflare Worker.`);
    return;
  }

  const text = msg.text.trim();
  const arg = (text.match(/\d{5,}|[A-Za-z0-9_\-]{3,}$/) || [""])[0];

  if (/^\/start|^\/help/.test(text)) {
    await send(env, chatId,
      "Пришлите SKU или артикул товара (например <code>/sku 4812546408</code>) — " +
      "покажу текущую обложку, лучшую на сейчас и сколько осталось до конца теста.\n/list — все тесты.");
    return;
  }

  const [state, config] = await Promise.all([repoJson(env, "state.json"), repoJson(env, "config.json")]);

  if (/^\/list/.test(text)) {
    const ids = Object.keys(state || {});
    if (!ids.length) return send(env, chatId, "Тестов пока нет.");
    const today = mskToday();
    const lines = ids.map((id) => {
      const p = state[id];
      const per = periods(p, config);
      const end = per[per.length - 1].d2;
      const st = p.reported ? "завершён, итог отправлен" : today < p.start ? `старт ${dm(p.start)}`
        : today > end ? "закончен, жду аналитику" : `идёт, до ${dm(addDays(end, 1))}`;
      return `<code>${esc(id)}</code> — ${esc(short(p.name))}: ${st}`;
    });
    return send(env, chatId, lines.join("\n"));
  }

  if (!arg) return send(env, chatId, "Пришлите SKU или артикул, например <code>/sku 4812546408</code>");

  const key = findKey(state, arg);
  if (!key) {
    return send(env, chatId,
      `Теста по <code>${esc(arg)}</code> нет. Если обложки только что загружены — ` +
      "тест появится в течение часа и начнётся со следующих суток по Москве.");
  }
  await status(env, chatId, key, state[key], config);
}

async function status(env, chatId, key, p, config) {
  const per = periods(p, config);
  const n = per.length;
  const today = mskToday();
  const end = per[n - 1].d2;
  const coverUrl = (c) => `https://raw.githubusercontent.com/${env.REPO}/main/covers/` +
    `${encodeURIComponent(key)}/${encodeURIComponent(c)}`;

  // аналитика по прошедшим дням теста
  const yesterday = addDays(today, -1);
  const lastDay = end < yesterday ? end : yesterday;
  let data = {};
  if (lastDay >= p.start) {
    data = await analytics(env, p.sku, p.start, lastDay,
      [config.metrics.impressions, config.metrics.clicks]);
  }
  const stats = per.map((x) => {
    let imp = 0, clk = 0, days = 0;
    for (let d = x.d1; d <= x.d2 && d <= lastDay; d = addDays(d, 1)) {
      const v = data[d];
      if (v) { imp += v[0]; clk += v[1]; days++; }
    }
    return { ...x, imp, clk, days, ctr: imp ? (clk / imp) * 100 : null, done: x.d2 <= lastDay && days > 0 };
  });

  const head = `<b>${esc(short(p.name))}</b>\nSKU ${p.sku} · ${n} обложек по ${config.days_per_cover} дн.`;

  // текущая обложка
  const cur = per.find((x) => x.d1 <= today && today <= x.d2);
  if (today < p.start) {
    await send(env, chatId, `${head}\n\nТест ещё не начался: старт ${when(p.start)}.`);
    return;
  }
  if (cur) {
    const s = stats[cur.i];
    const sofar = s.imp ? `\nПока: CTR ${pct(s.ctr)}, показы ${num(s.imp)} (${s.days} дн.)` : "\nДанных аналитики по ней пока нет.";
    await photo(env, chatId, coverUrl(cur.c),
      `${head}\n\n<b>Сейчас стоит: ${cur.i + 1}/${n}</b> · ${esc(cur.c)}\n` +
      `${when(cur.d1)} — ${when(addDays(cur.d2, 1))}${sofar}`);
  } else {
    const winner = p.reported ? "Тест завершён, лучшая обложка поставлена на главное фото." :
      "Все обложки отработали, жду аналитику за последний день — итог придёт сам.";
    await send(env, chatId, `${head}\n\n${winner}`);
  }

  // лучшая среди полностью отработавших
  const done = stats.filter((s) => s.done && s.ctr !== null);
  if (done.length) {
    const best = done.reduce((a, b) => (b.ctr > a.ctr ? b : a));
    const table = [...done].sort((a, b) => b.ctr - a.ctr)
      .map((s) => `${s.i + 1}. ${esc(s.c)} — CTR ${pct(s.ctr)}, показы ${num(s.imp)}`).join("\n");
    await photo(env, chatId, coverUrl(best.c),
      `🏆 <b>Лучшая на сейчас: ${best.i + 1}/${n}</b> · ${esc(best.c)}\n` +
      `CTR ${pct(best.ctr)}, показы ${num(best.imp)}, клики ${num(best.clk)}\n\n` +
      `Отработали ${done.length} из ${n}:\n${table}`);
  } else {
    await send(env, chatId, "Лучшей пока нет: ни одна обложка ещё не отработала полностью.");
  }

  // сколько осталось
  const left = per.filter((x) => x.d1 > today).length;
  const endAt = addDays(end, 1);
  const msLeft = Date.parse(endAt + "T00:00:00+03:00") - Date.now();
  if (msLeft > 0) {
    const d = Math.floor(msLeft / 864e5), h = Math.floor((msLeft % 864e5) / 36e5);
    await send(env, chatId,
      `⏳ После текущей осталось обложек: ${left}.\n` +
      `Тест закончится ${when(endAt)} (через ${d} дн. ${h} ч), итог придёт после выгрузки аналитики за последний день.`);
  }
}

// ---------------------------------------------------------------- данные

function periods(p, config) {
  const d = config.days_per_cover;
  return p.covers.map((c, i) => ({ i, c, d1: addDays(p.start, i * d), d2: addDays(p.start, i * d + d - 1) }));
}

function findKey(state, arg) {
  if (!state) return null;
  if (state[arg]) return arg;
  return Object.keys(state).find((k) =>
    String(state[k].sku) === arg || String(state[k].offer_id) === arg ||
    String(state[k].product_id) === arg) || null;
}

async function repoJson(env, path) {
  const r = await fetch(`https://raw.githubusercontent.com/${env.REPO}/main/${path}?t=${Date.now()}`,
    { cf: { cacheTtl: 0 } });
  if (r.status === 404) return null;
  if (!r.ok) throw new Error(`GitHub ${path}: ${r.status}`);
  return r.json();
}

async function analytics(env, sku, from, to, metrics) {
  const r = await fetch("https://api-seller.ozon.ru/v1/analytics/data", {
    method: "POST",
    headers: { "Client-Id": env.OZON_CLIENT_ID, "Api-Key": env.OZON_API_KEY, "Content-Type": "application/json" },
    body: JSON.stringify({
      date_from: from, date_to: to, metrics, dimension: ["sku", "day"],
      filters: [{ key: "sku", op: "EQ", value: String(sku) }], limit: 1000, offset: 0,
    }),
  });
  if (!r.ok) throw new Error(`Ozon аналитика: HTTP ${r.status} ${(await r.text()).slice(0, 200)}`);
  const out = {};
  for (const row of (await r.json()).result?.data || []) {
    const ids = (row.dimensions || []).map((d) => d.id);
    const day = ids.find((x) => /^\d{4}-\d{2}-\d{2}$/.test(x || ""));
    if (day && ids.includes(String(sku))) out[day] = (row.metrics || []).map((v) => Number(v) || 0);
  }
  return out;
}

// ---------------------------------------------------------------- Telegram

async function tg(env, method, body) {
  const r = await fetch(`https://api.telegram.org/bot${env.TG_BOT_TOKEN}/${method}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  return r.json();
}

function send(env, chatId, text) {
  return tg(env, "sendMessage", { chat_id: chatId, text, parse_mode: "HTML", disable_web_page_preview: true });
}

async function photo(env, chatId, url, caption) {
  const r = await tg(env, "sendPhoto", { chat_id: chatId, photo: url, caption, parse_mode: "HTML" });
  if (!r.ok) await send(env, chatId, `${caption}\n\n<a href="${url}">картинка</a>`);
}

async function webhookSecret(env) {
  const h = await crypto.subtle.digest("SHA-256", new TextEncoder().encode("covers:" + env.TG_BOT_TOKEN));
  return [...new Uint8Array(h)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 48);
}

// ---------------------------------------------------------------- форматирование

function mskToday() {
  return new Date(Date.now() + MSK_OFFSET_H * 36e5).toISOString().slice(0, 10);
}
function addDays(iso, n) {
  const d = new Date(iso + "T00:00:00Z");
  d.setUTCDate(d.getUTCDate() + n);
  return d.toISOString().slice(0, 10);
}
function dm(iso) {
  return `${iso.slice(8, 10)}.${iso.slice(5, 7)}`;
}
// начало суток iso по Москве → время по Новосибирску
function when(iso) {
  const t = new Date(Date.parse(iso + "T00:00:00+03:00") + LOCAL_OFFSET_H * 36e5);
  const s = t.toISOString();
  return `${s.slice(8, 10)}.${s.slice(5, 7)} ${s.slice(11, 16)}`;
}
function pct(x) {
  return x === null ? "—" : x.toFixed(2).replace(".", ",") + "%";
}
function num(x) {
  return Math.round(x).toLocaleString("ru-RU");
}
function short(s) {
  s = String(s || "");
  return s.length > 60 ? s.slice(0, 57) + "…" : s;
}
function esc(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

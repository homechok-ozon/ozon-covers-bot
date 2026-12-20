// Telegram-бот теста обложек Ozon — Cloudflare Worker.
//
// В Telegram:
//   /start или /list      — выбрать магазин и увидеть тесты по артикулам (кнопки)
//   /sku <артикул или SKU> — состояние теста: текущая обложка, лучшая, CTR до теста, сколько осталось
//   /archive [артикул]     — архив завершённых тестов: все обложки с CTR и фото лучшей
//   можно просто прислать артикул сообщением
//
// Секреты Worker (Settings → Variables and Secrets):
//   TG_BOT_TOKEN                       — токен бота от @BotFather
//   OZON_CLIENT_ID, OZON_API_KEY       — кабинет 1 (роль «Аналитика»)
//   OZON2_CLIENT_ID, OZON2_API_KEY     — кабинет 2 (если есть)
//   ALLOWED_CHAT_IDS                   — кому бот отвечает, через запятую
// Переменная: REPO — homechok-ozon/ozon-covers-bot
//
// После публикации новой версии откройте https://<адрес-воркера>/setup — бот переподключится к Telegram.

const MSK_OFFSET_H = 3;
const LOCAL_OFFSET_H = 7; // Новосибирск
const BASELINE_DAYS = 14;
// конверсия из карточки в корзину = добавления в корзину из карточки / уникальные посетители карточки
const CART_METRICS = ["hits_tocart_pdp", "session_view_pdp"];

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const secret = await webhookSecret(env);

    if (url.pathname === "/setup") {
      const r = await tg(env, "setWebhook", {
        url: `${url.origin}/tg`, secret_token: secret, allowed_updates: ["message", "callback_query"],
      });
      await tg(env, "setMyCommands", {
        commands: [
          { command: "list", description: "Тесты по магазинам" },
          { command: "sku", description: "Тест товара: /sku артикул" },
          { command: "archive", description: "Архив завершённых тестов" },
        ],
      });
      return text(r.ok ? "Готово: бот подключён к Telegram." : "Ошибка: " + JSON.stringify(r));
    }

    if (url.pathname === "/tg" && request.method === "POST") {
      if (request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== secret) {
        return new Response("forbidden", { status: 403 });
      }
      const u = await request.json();
      const chatId = u.message?.chat?.id ?? u.callback_query?.message?.chat?.id;
      if (!chatId) return new Response("ok");
      try {
        if (!allowed(env, chatId)) {
          await send(env, chatId, `Доступ закрыт.\nВаш chat id: <code>${chatId}</code>\n` +
            "Добавьте его в ALLOWED_CHAT_IDS в настройках Cloudflare Worker.");
        } else if (u.callback_query) {
          await tg(env, "answerCallbackQuery", { callback_query_id: u.callback_query.id });
          await onButton(env, chatId, u.callback_query.data || "");
        } else if (u.message?.text) {
          await onMessage(env, chatId, u.message.text.trim());
        }
      } catch (e) {
        await send(env, chatId, "Ошибка: " + esc(String(e?.message || e)));
      }
      return new Response("ok");
    }
    return text("Бот обложек Ozon работает.");
  },
};

// ---------------------------------------------------------------- команды

async function onMessage(env, chatId, msg) {
  const [cmd, ...rest] = msg.split(/\s+/);
  const arg = rest.join(" ").trim();
  if (/^\/(start|list|help)(@\w+)?$/i.test(cmd)) return chooseStore(env, chatId);
  if (/^\/(archive|архив)(@\w+)?$/i.test(cmd)) {
    return arg ? archiveByArg(env, chatId, arg) : chooseStore(env, chatId, "archive");
  }
  if (/^\/sku(@\w+)?$/i.test(cmd)) {
    if (!arg) return send(env, chatId, "Напишите артикул: <code>/sku артикул</code>, или нажмите /list");
    return showByArg(env, chatId, arg);
  }
  if (!msg.startsWith("/")) return showByArg(env, chatId, msg);
  return chooseStore(env, chatId);
}

async function onButton(env, chatId, data) {
  if (data.startsWith("s:")) return listStore(env, chatId, Number(data.slice(2)));
  if (data.startsWith("as:")) return listArchive(env, chatId, Number(data.slice(3)));
  if (data.startsWith("a:")) {
    const { state, config } = await load(env);
    const key = data.slice(2);
    if (!state[key]) return send(env, chatId, "Этого теста нет.");
    return archiveItem(env, chatId, key, state[key], config);
  }
  if (data.startsWith("p:")) {
    const { state, config } = await load(env);
    const key = data.slice(2);
    if (!state[key]) return send(env, chatId, "Этого теста уже нет.");
    return status(env, chatId, key, state[key], config);
  }
}

async function chooseStore(env, chatId, mode = "list") {
  const { state } = await load(env);
  const arch = mode === "archive";
  const pick = arch ? Object.fromEntries(Object.entries(state).filter(([, p]) => p.reported)) : state;
  const stores = storesOf(pick);
  if (!stores.length) return send(env, chatId, arch ? "В архиве пока пусто: ни один тест не завершён." : "Тестов пока нет.");
  if (stores.length === 1) return arch ? listArchive(env, chatId, stores[0].acc) : listStore(env, chatId, stores[0].acc);
  return send(env, chatId, arch ? "Архив — выберите магазин:" : "Выберите магазин:", {
    inline_keyboard: stores.map((s) => [{ text: `🏪 ${s.name} (${s.count})`, callback_data: `${arch ? "as" : "s"}:${s.acc}` }]),
  });
}

// ---------------------------------------------------------------- архив

async function listArchive(env, chatId, acc) {
  const { state } = await load(env);
  const keys = Object.keys(state).filter((k) => state[k].reported && (state[k].account || 1) === acc);
  if (!keys.length) return send(env, chatId, "В архиве этого магазина пусто.");
  const doneAt = (p) => p.result?.reported_at || "";
  keys.sort((a, b) => doneAt(state[b]).localeCompare(doneAt(state[a])));
  const lines = keys.map((k) => {
    const p = state[k], r = p.result;
    const w = r?.covers?.find((c) => c.cover === r.winner);
    const best = w ? ` · 🏆 ${esc(w.cover)} ${pct(w.ctr)}` : "";
    const date = r?.reported_at ? ` · ${dm(r.reported_at)}` : "";
    return `<code>${esc(p.offer_id)}</code>${best}${date}`;
  });
  const buttons = [];
  for (let i = 0; i < keys.length; i += 2) {
    buttons.push(keys.slice(i, i + 2).map((k) => ({ text: short(state[k].offer_id, 30), callback_data: `a:${k}` })));
  }
  return send(env, chatId,
    `🗂 <b>Архив · ${esc(state[keys[0]].store || "Кабинет " + acc)}</b> · тестов: ${keys.length}\n\n${lines.join("\n")}\n\n` +
    "Нажмите на кнопку, чтобы открыть результаты, или отправьте <code>/archive артикул</code>.",
    { inline_keyboard: buttons });
}

async function archiveByArg(env, chatId, arg) {
  const { state, config } = await load(env);
  const key = findKey(state, arg);
  if (!key || !state[key].reported) {
    return send(env, chatId, `В архиве нет <code>${esc(arg)}</code>. Список — /archive`);
  }
  return archiveItem(env, chatId, key, state[key], config);
}

async function archiveItem(env, chatId, key, p, config) {
  let r = p.result;
  if (!r) r = await computeResult(env, p, config);
  const coverUrl = (c) => `https://raw.githubusercontent.com/${env.REPO}/main/covers/` +
    `${encodeURIComponent(key)}/${encodeURIComponent(c)}`;
  const base = r.baseline?.ctr ?? null;
  const vs = (ctr) => base === null ? "" : ` (${delta(ctr - base)} к «до»)`;
  const covers = [...r.covers].sort((a, b) => a.cover.localeCompare(b.cover));
  const first = covers[0], last = covers[covers.length - 1];
  const head = `🗂 ${esc(p.store || "Кабинет " + (p.account || 1))} · <code>${esc(p.offer_id)}</code>\n` +
    `Тест ${dm(first.from)}–${dm(last.to)}, обложек: ${covers.length}, по ${config.days_per_cover} дн.`;
  const baseLine = base === null ? "CTR до теста: нет данных"
    : `📊 CTR до теста: <b>${pct(base)}</b> (показы ${num(r.baseline.imp)}, клики ${num(r.baseline.clk)})`;
  let cart = r.cart;
  if (!cart) {
    try { cart = await cartLive(env, p, config, last.to); } catch (e) { cart = null; }
  }
  const w = covers.find((c) => c.cover === r.winner) || covers.reduce((a, b) => (b.ctr > a.ctr ? b : a));
  await photo(env, chatId, coverUrl(w.cover),
    `${head}\n\n🏆 <b>Лучшая: ${esc(w.cover)}</b>\nCTR <b>${pct(w.ctr)}</b>${vs(w.ctr)}\n` +
    `показы ${num(w.imp)}, клики ${num(w.clk)}, ${dm(w.from)}–${dm(w.to)}` +
    (r.set_winner ? "\n✅ Поставлена на главное фото" : ""));
  const rows = covers.map((c) =>
    `${c.cover === w.cover ? "🏆" : "▫️"} <b>${esc(c.cover)}</b> — CTR ${pct(c.ctr)}${vs(c.ctr)}\n` +
    `      показы ${num(c.imp)}, клики ${num(c.clk)}` +
    (c.cart !== undefined && c.cart !== null ? `, в корзину ${pct(c.cart)}` : "") +
    (c.cr1 !== undefined && c.cr1 !== null ? `, CR1 ${pct(c.cr1)}` : "") + `, ${dm(c.from)}–${dm(c.to)}`);
  return send(env, chatId, `${baseLine}\n${cartLine(cart)}\n\n${rows.join("\n")}`);
}

async function computeResult(env, p, config) {
  const per = periods(p, config);
  const L = testLen(p, config);
  const from = addDays(p.start, -Math.max(BASELINE_DAYS, L)), to = per[per.length - 1].d2;
  const { ms, ix } = withCart(config);
  const data = await analytics(env, p.account || 1, p.sku, from, to, ms);
  const sum = (a, b) => {
    let imp = 0, clk = 0;
    for (let d = a; d <= b; d = addDays(d, 1)) if (data[d]) { imp += data[d][0]; clk += data[d][1]; }
    return { imp, clk, ctr: imp ? (clk / imp) * 100 : 0 };
  };
  const b = sum(addDays(p.start, -BASELINE_DAYS), addDays(p.start, -1));
  const covers = per.map((x) => ({ cover: x.c, from: x.d1, to: x.d2, ...sum(x.d1, x.d2),
    cart: cartSum(data, x.d1, x.d2, ix).conv, cr1: cartSum(data, x.d1, x.d2, ix).cr1 }));
  const cart = { before: cartSum(data, addDays(p.start, -L), addDays(p.start, -1), ix), during: cartSum(data, p.start, to, ix) };
  return { baseline: { ...b, ctr: b.imp ? b.ctr : null }, covers, cart,
    winner: covers.reduce((a, c) => (c.ctr > a.ctr ? c : a)).cover };
}

function testLen(p, config) {
  return p.covers.length * config.days_per_cover;
}

// сумма конверсии в корзину за дни a..b; i — индекс hits_tocart_pdp в данных (следом session_view_pdp)
// метрики CTR + корзины без повторов (Ozon не принимает одну метрику дважды); ix — где в данных корзина
function withCart(config) {
  const ms = [...new Set([config.metrics.impressions, config.metrics.clicks, ...CART_METRICS])];
  return { ms, ix: [ms.indexOf(CART_METRICS[0]), ms.indexOf(CART_METRICS[1]), ms.indexOf(config.metrics.impressions)] };
}

function cartSum(data, a, b, ix) {
  let tocart = 0, views = 0, search = 0;
  for (let d = a; d <= b; d = addDays(d, 1)) {
    if (data[d]) { tocart += data[d][ix[0]]; views += data[d][ix[1]]; search += data[d][ix[2]]; }
  }
  // CR1 = CTR × конверсия в корзину = добавления в корзину из карточки / показы в поиске и каталоге
  return { from: a, to: b, tocart, views, search, conv: views ? (tocart / views) * 100 : null,
    cr1: search ? (tocart / search) * 100 : null };
}

function days(a, b) {
  return Math.round((Date.parse(b) - Date.parse(a)) / 864e5) + 1;
}

function cartLine(c) {
  if (!c) return "";
  const b = c.before, t = c.during;
  let s = `🛒 <b>В корзину из карточки (API):</b> до теста <b>${pct(b.conv)}</b> (${days(b.from, b.to)} дн., ` +
    `${dm(b.from)}–${dm(b.to)}) → за тест <b>${pct(t.conv)}</b> (${days(t.from, t.to)} дн., ${dm(t.from)}–${dm(t.to)})`;
  if (b.conv !== null && t.conv !== null) s += `, ${delta(t.conv - b.conv)}`;
  const b1 = b.cr1 ?? null, t1 = t.cr1 ?? null;
  s += `\n🎯 <b>CR1 (CTR × в корзину):</b> до теста <b>${pct(b1)}</b> → за тест <b>${pct(t1)}</b>`;
  if (b1 !== null && t1 !== null) s += `, ${delta(t1 - b1)}`;
  return s + "\n<i>Цифры API Ozon отличаются от кабинетных — смотрим на разницу «до» и «после».</i>";
}

async function cartLive(env, p, config, lastDay) {
  const L = testLen(p, config);
  const from = addDays(p.start, -L);
  const { ms, ix } = withCart(config);
  const data = await analytics(env, p.account || 1, p.sku, from, lastDay, ms);
  return { before: cartSum(data, from, addDays(p.start, -1), ix), during: cartSum(data, p.start, lastDay, ix) };
}

async function listStore(env, chatId, acc) {
  const { state, config } = await load(env);
  const keys = Object.keys(state).filter((k) => (state[k].account || 1) === acc);
  if (!keys.length) return send(env, chatId, "В этом магазине тестов нет.");
  const today = mskToday();
  const order = (k) => {
    const p = state[k];
    return p.stopped ? 4 : p.reported ? 3 : today < p.start ? 1 : 0;
  };
  keys.sort((a, b) => order(a) - order(b) || state[a].start.localeCompare(state[b].start));
  const lines = keys.map((k) => `<code>${esc(state[k].offer_id)}</code> — ${statusLine(state[k], config, today)}`);
  const name = state[keys[0]].store || `Кабинет ${acc}`;
  const buttons = [];
  for (let i = 0; i < keys.length; i += 2) {
    buttons.push(keys.slice(i, i + 2).map((k) => ({ text: short(state[k].offer_id, 30), callback_data: `p:${k}` })));
  }
  return send(env, chatId,
    `🏪 <b>${esc(name)}</b> · тестов: ${keys.length}\n\n${lines.join("\n")}\n\n` +
    "Нажмите на артикул, чтобы скопировать, или на кнопку ниже, чтобы открыть результат.",
    { inline_keyboard: buttons });
}

function statusLine(p, config, today) {
  if (p.stopped) return "остановлен";
  const per = periods(p, config);
  const end = per[per.length - 1].d2;
  if (p.reported) return "завершён, лучшая обложка поставлена";
  if (today < p.start) return `старт ${when(p.start)}`;
  if (today > end) return "закончен, жду аналитику для итога";
  const cur = per.find((x) => x.d1 <= today && today <= x.d2);
  return `обложка ${cur.i + 1}/${per.length}, до ${when(addDays(end, 1))}`;
}

async function showByArg(env, chatId, arg) {
  const { state, config } = await load(env);
  const key = findKey(state, arg);
  if (!key) {
    return send(env, chatId, `Теста по <code>${esc(arg)}</code> нет. Список тестов — /list`);
  }
  return status(env, chatId, key, state[key], config);
}

async function status(env, chatId, key, p, config) {
  const per = periods(p, config);
  const n = per.length;
  const today = mskToday();
  const end = per[n - 1].d2;
  const coverUrl = (c) => `https://raw.githubusercontent.com/${env.REPO}/main/covers/` +
    `${encodeURIComponent(key)}/${encodeURIComponent(c)}`;
  const head = `🏪 ${esc(p.store || "Кабинет " + (p.account || 1))} · <code>${esc(p.offer_id)}</code>\n` +
    `обложек: ${n}, по ${config.days_per_cover} дн.`;

  if (p.stopped) return send(env, chatId, `${head}\n\nТест остановлен, исходные фото возвращены.`);

  // аналитика: 14 дней до старта + дни теста
  const yesterday = addDays(today, -1);
  const lastDay = end < yesterday ? end : yesterday;
  const L = testLen(p, config);
  const from = addDays(p.start, -Math.max(BASELINE_DAYS, L));
  const data = lastDay >= from
    ? await analytics(env, p.account || 1, p.sku, from, lastDay, withCart(config).ms)
    : {};
  const ix = withCart(config).ix;
  let bImp = 0, bClk = 0;
  for (let d = addDays(p.start, -BASELINE_DAYS); d < p.start && d <= lastDay; d = addDays(d, 1)) {
    if (data[d]) { bImp += data[d][0]; bClk += data[d][1]; }
  }
  const base = bImp ? (bClk / bImp) * 100 : null;
  const baseLine = base === null ? "📊 CTR до теста: нет данных"
    : `📊 <b>CTR до теста: ${pct(base)}</b> (${BASELINE_DAYS} дн. до старта, показы ${num(bImp)})`;
  const vs = (ctr) => (base === null || ctr === null) ? "" : ` (${delta(ctr - base)} к «до»)`;
  const bEnd = addDays(p.start, -1) < lastDay ? addDays(p.start, -1) : lastDay;
  const cartB = cartSum(data, addDays(p.start, -L), bEnd, ix);
  const cart = { before: { ...cartB, to: addDays(p.start, -1) }, during: lastDay >= p.start
    ? cartSum(data, p.start, lastDay, ix) : null };
  const cartText = cart.during ? cartLine(cart)
    : `🛒 <b>В корзину из карточки до теста:</b> <b>${pct(cartB.conv)}</b>, 🎯 CR1 <b>${pct(cartB.cr1)}</b> (${L} дн. до старта)`;

  const stats = per.map((x) => {
    let imp = 0, clk = 0, days = 0;
    for (let d = x.d1; d <= x.d2 && d <= lastDay; d = addDays(d, 1)) {
      if (data[d]) { imp += data[d][0]; clk += data[d][1]; days++; }
    }
    return { ...x, imp, clk, days, ctr: imp ? (clk / imp) * 100 : null, done: x.d2 <= lastDay && days > 0,
      cart: cartSum(data, x.d1, x.d2 < lastDay ? x.d2 : lastDay, ix).conv,
      cr1: cartSum(data, x.d1, x.d2 < lastDay ? x.d2 : lastDay, ix).cr1 };
  });

  if (today < p.start) {
    return send(env, chatId, `${head}\n\n${baseLine}\n${cartText}\n\nТест ещё не начался: старт ${when(p.start)}.`);
  }

  const cur = per.find((x) => x.d1 <= today && today <= x.d2);
  if (cur) {
    const s = stats[cur.i];
    const sofar = s.imp ? `\nПока: CTR ${pct(s.ctr)}${vs(s.ctr)}, показы ${num(s.imp)} (${s.days} дн.)`
      : "\nДанных аналитики по ней пока нет.";
    await photo(env, chatId, coverUrl(cur.c),
      `${head}\n${baseLine}\n${cartText}\n\n<b>Сейчас стоит: ${cur.i + 1}/${n}</b> · ${esc(cur.c)}\n` +
      `${when(cur.d1)} — ${when(addDays(cur.d2, 1))}${sofar}`);
  } else {
    const state = p.reported ? "Тест завершён, лучшая обложка поставлена на главное фото."
      : "Все обложки отработали, жду аналитику за последний день — итог придёт сам.";
    await send(env, chatId, `${head}\n${baseLine}\n${cartText}\n\n${state}`);
  }

  const done = stats.filter((s) => s.done && s.ctr !== null);
  if (done.length) {
    const best = done.reduce((a, b) => (b.ctr > a.ctr ? b : a));
    const table = [...done].sort((a, b) => b.ctr - a.ctr)
      .map((s) => `${s.i + 1}. ${esc(s.c)} — CTR ${pct(s.ctr)}${vs(s.ctr)}, показы ${num(s.imp)}, в корзину ${pct(s.cart)}, CR1 ${pct(s.cr1)}`).join("\n");
    await photo(env, chatId, coverUrl(best.c),
      `🏆 <b>Лучшая на сейчас: ${best.i + 1}/${n}</b> · ${esc(best.c)}\n` +
      `CTR ${pct(best.ctr)}${vs(best.ctr)}, показы ${num(best.imp)}, клики ${num(best.clk)}\n\n` +
      `Отработали ${done.length} из ${n}:\n${table}`);
  } else {
    await send(env, chatId, "Лучшей пока нет: ни одна обложка ещё не отработала полностью.");
  }

  const left = per.filter((x) => x.d1 > today).length;
  const endAt = addDays(end, 1);
  const msLeft = Date.parse(endAt + "T00:00:00+03:00") - Date.now();
  if (msLeft > 0) {
    const d = Math.floor(msLeft / 864e5), h = Math.floor((msLeft % 864e5) / 36e5);
    await send(env, chatId, `⏳ После текущей осталось обложек: ${left}.\n` +
      `Тест закончится ${when(endAt)} (через ${d} дн. ${h} ч), итог придёт после выгрузки аналитики за последний день.`);
  }
}

// ---------------------------------------------------------------- данные

function storesOf(state) {
  const by = {};
  for (const p of Object.values(state)) {
    const acc = p.account || 1;
    by[acc] = by[acc] || { acc, name: p.store || `Кабинет ${acc}`, count: 0 };
    by[acc].count++;
  }
  return Object.values(by).sort((a, b) => a.acc - b.acc);
}

function periods(p, config) {
  const d = config.days_per_cover;
  return p.covers.map((c, i) => ({ i, c, d1: addDays(p.start, i * d), d2: addDays(p.start, i * d + d - 1) }));
}

function findKey(state, arg) {
  if (!state) return null;
  const a = arg.trim().toLowerCase();
  if (state[arg]) return arg;
  return Object.keys(state).find((k) => {
    const p = state[k];
    return [k, p.sku, p.offer_id, p.product_id].some((v) => String(v ?? "").toLowerCase() === a);
  }) || null;
}

async function load(env) {
  const [state, config] = await Promise.all([repoJson(env, "state.json"), repoJson(env, "config.json")]);
  return { state: state || {}, config };
}

async function repoJson(env, path) {
  const r = await fetch(`https://raw.githubusercontent.com/${env.REPO}/main/${path}?t=${Date.now()}`,
    { cf: { cacheTtl: 0 } });
  if (r.status === 404) return null;
  if (!r.ok) throw new Error(`GitHub ${path}: ${r.status}`);
  return r.json();
}

function creds(env, acc) {
  const prefix = acc === 1 ? "OZON" : `OZON${acc}`;
  const cid = env[`${prefix}_CLIENT_ID`], key = env[`${prefix}_API_KEY`];
  if (!cid || !key) throw new Error(`в Cloudflare не заданы ${prefix}_CLIENT_ID и ${prefix}_API_KEY`);
  return { cid, key };
}

async function analytics(env, acc, sku, from, to, metrics) {
  const { cid, key } = creds(env, acc);
  const r = await fetch("https://api-seller.ozon.ru/v1/analytics/data", {
    method: "POST",
    headers: { "Client-Id": cid, "Api-Key": key, "Content-Type": "application/json" },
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

function allowed(env, chatId) {
  return String(env.ALLOWED_CHAT_IDS || "").split(/[,\s]+/).filter(Boolean).includes(String(chatId));
}

async function tg(env, method, body) {
  const r = await fetch(`https://api.telegram.org/bot${env.TG_BOT_TOKEN}/${method}`, {
    method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body),
  });
  return r.json();
}

function send(env, chatId, msg, keyboard) {
  const body = { chat_id: chatId, text: msg, parse_mode: "HTML", disable_web_page_preview: true };
  if (keyboard) body.reply_markup = keyboard;
  return tg(env, "sendMessage", body);
}

async function photo(env, chatId, url, caption) {
  const r = await tg(env, "sendPhoto", { chat_id: chatId, photo: url, caption: caption.slice(0, 1024), parse_mode: "HTML" });
  if (!r.ok) await send(env, chatId, `${caption}\n\n<a href="${url}">картинка</a>`);
}

async function webhookSecret(env) {
  const h = await crypto.subtle.digest("SHA-256", new TextEncoder().encode("covers:" + env.TG_BOT_TOKEN));
  return [...new Uint8Array(h)].map((b) => b.toString(16).padStart(2, "0")).join("").slice(0, 48);
}

function text(s) {
  return new Response(s, { headers: { "content-type": "text/plain; charset=utf-8" } });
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
// начало суток iso по Москве → время по Новосибирску
function when(iso) {
  const s = new Date(Date.parse(iso + "T00:00:00+03:00") + LOCAL_OFFSET_H * 36e5).toISOString();
  return `${s.slice(8, 10)}.${s.slice(5, 7)} ${s.slice(11, 16)}`;
}
function dm(iso) {
  return `${iso.slice(8, 10)}.${iso.slice(5, 7)}`;
}
function pct(x) {
  return x === null ? "—" : x.toFixed(2).replace(".", ",") + "%";
}
function delta(d) {
  return (d >= 0 ? "+" : "−") + Math.abs(d).toFixed(2).replace(".", ",") + " п.п.";
}
function num(x) {
  return Math.round(x).toLocaleString("ru-RU");
}
function short(s, n) {
  s = String(s || "");
  return s.length > n ? s.slice(0, n - 1) + "…" : s;
}
function esc(s) {
  return String(s).replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;");
}

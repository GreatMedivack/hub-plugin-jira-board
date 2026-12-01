// «Задачи Jira»: какие задачи упоминали сессии и поручения хаба, их статус в Jira и в хабе, кто над ними работает.
// Данные — web/data.json от процесса плагина (main.py); состояние сессий и поручений — из снимка хаба.
const ACTIVE = new Set(["busy", "starting", "dialog"]);
const DAY = 86400;
const FILTERS = ["work", "wait", "done", "all"], KEY = "jira-board:filter", QKEY = "jira-board:query";
const recall = (key) => { try { return localStorage.getItem(key) || ""; } catch { return ""; } };
const keep = (key, v) => { try { localStorage.setItem(key, v); } catch { /* без памяти */ } };
let data = null, timer = null, filter = FILTERS.includes(recall(KEY)) ? recall(KEY) : "work", query = recall(QKEY), draw = () => {};

async function load(hub) {
  try {
    const r = await fetch(hub.url("web/data.json") + "?t=" + Date.now());
    if (r.ok) { data = await r.json(); draw(); }
  } catch { /* процесс ещё не написал файл — покажем, когда напишет */ }
}

function ago(ts) {
  const s = Date.now() / 1000 - ts;
  if (s < 90) return "только что";
  if (s < 3600) return `${Math.round(s / 60)} мин назад`;
  if (s < DAY) return `${Math.round(s / 3600)} ч назад`;
  return `${Math.round(s / DAY)} дн назад`;
}

// статус задачи в хабе: ждёт вас > в работе > сдано / тихо. Только то, что относится к этой задаче, а не к агенту
// целиком (владелец 06.10: «как это в done и в работе?» — занятый агент метил всё, что упоминал за полчаса):
// «ждёт вас» — вопрос агента вам называет задачу; «в работе» — агент занят и упоминал её в этом ходе (с начала хода)
// или по ней открыто поручение хаба; закрытая в Jira — не «в работе», что бы ни было в хабе.
function hubState(key, rec, snap, cat) {
  // третьим — сессия, куда ведёт отметка (владелец 06.10: «при нажатии сдали или ждёт вас переходить в нужную сессию»)
  const byName = new Map(snap.sessions.map((s) => [s.name, s]));
  const tasks = new Map((snap.delegations || []).map((d) => [d.id, d]));
  const people = Object.entries(rec.sessions).map(([n, m]) => [byName.get(n), m]).filter(([s]) => s && s.kind !== "hub")
    .sort((a, b) => b[1].last - a[1].last);
  const latest = people[0]?.[0]?.name;
  const owned = Object.entries(rec.tasks).filter(([id, n]) => byName.has(n)).sort((a, b) => b[0].slice(1) - a[0].slice(1));
  const done = owned.length ? ["done", "агенты сдали", owned[0][1]]
    : ["quiet", Date.now() / 1000 - rec.last < DAY ? "сегодня" : "тихо", latest];
  if (cat === "done") return owned.length || people.length ? ["done", "агенты сдали", owned[0]?.[1] || latest] : done;
  const asks = people.find(([s]) => JSON.stringify([s.pending || [], s.waiting || ""]).includes(key));
  if (asks) return ["wait", "ждёт вас", asks[0].name];
  const busy = people.find(([s, m]) => working(s, m));
  if (busy) return ["work", "в работе", busy[0].name];
  const open = owned.find(([id]) => tasks.get(id)?.state === "working");
  if (open) return ["work", "в работе", open[1]];
  return done;
}

const working = (s, m) => ACTIVE.has(s.state) && m.last >= (s.since || 0);

// «?» — спросить хаб про задачу. Состояние живёт вне DOM: draw() пересоздаёт строки каждые 30 с и на каждый снимок.
const ASK_HOLD = 60000;
const asks = new Map();   // ключ → { st: "sending" | "sent" | "fail", at, id, err, cid }
const askOf = (key) => {
  const a = asks.get(key);
  if (a && a.st === "sent" && Date.now() - a.at >= ASK_HOLD) { asks.delete(key); return null; }
  return a || null;
};

function askButton(hub, key, snap) {
  const b = hub.el("button", "jb-chip jb-ask", "?");
  b.type = "button";
  const paint = () => {
    const a = askOf(key);
    b.classList.toggle("sending", a?.st === "sending");
    b.classList.toggle("sent", a?.st === "sent");
    b.classList.toggle("fail", a?.st === "fail");
    b.disabled = a?.st === "sending" || a?.st === "sent";
    b.textContent = a?.st === "sending" ? "…" : a?.st === "sent" ? "✓" : "?";
    b.title = a?.st === "sent" ? `отправлено хабу${a.id ? ` (${a.id})` : ""}`
      : a?.st === "sending" ? "отправляю…"
      : a?.st === "fail" ? `не отправлено: ${a.err}. Нажмите ещё раз`
      : `Спросить хаб: что с задачей ${key}?`;
    b.setAttribute("aria-label", b.title);
    if (a?.st === "sent") setTimeout(() => { if (b.isConnected) paint(); }, Math.max(0, ASK_HOLD - (Date.now() - a.at)) + 50);
  };
  b.addEventListener("click", async () => {
    const cur = askOf(key);
    if (cur && cur.st !== "fail") return;
    const hubS = snap.sessions.find((s) => s.kind === "hub");
    if (!hubS || typeof hub.send !== "function") { asks.set(key, { st: "fail", err: "сессия хаба не найдена" }); paint(); return; }
    // тот же client_id при повторе после «не знаю, дошло ли» — дубля не будет
    const prev = cur;
    const cid = prev?.cid || `jira-ask-${key}-${Date.now()}`;
    asks.set(key, { st: "sending", at: Date.now(), cid });
    paint();
    const r = await hub.send({ session: hubS.name, text: `что с задачей ${key}?`, action: true, client_id: cid });
    if (r.ok) asks.set(key, { st: "sent", at: Date.now(), id: r.data?.id || "" });
    else {
      const err = r.error || "нет ответа";
      asks.set(key, { st: "fail", at: Date.now(), err, cid: r.receipt === "unknown" ? cid : "" });
      if (hub.capabilities?.banner === 1) hub.banner(`Хаб не принял вопрос по ${key}: ${err}`);
    }
    paint();
  });
  paint();
  return b;
}

// расход по задаче: значок «$» в строке и окошко с подробностями. Окошко живёт в body и состояние — вне DOM (draw() пересоздаёт строки)
let costOpen = null, costPop = null;
const usd = (v) => (v >= 100 ? v.toFixed(0) : v >= 1 ? v.toFixed(1) : v.toFixed(2));
const tok = (n) => (n >= 1e9 ? `${(n / 1e9).toFixed(1)} млрд` : n >= 1e6 ? `${(n / 1e6).toFixed(1)} млн` : n >= 1e3 ? `${Math.round(n / 1e3)} тыс.` : String(n));
function costClose() { costOpen = null; costPop?.remove(); costPop = null; }
function costPlace() {
  if (!costPop) return;
  const b = document.querySelector(`.jb-cost[data-key="${CSS.escape(costOpen)}"]`);
  if (!b) { costClose(); return; }
  const r = b.getBoundingClientRect(), w = costPop.offsetWidth, h = costPop.offsetHeight;
  const left = Math.max(8, Math.min(r.right - w, innerWidth - w - 8));
  const top = r.bottom + 6 + h > innerHeight - 8 && r.top - 6 - h > 8 ? r.top - 6 - h : r.bottom + 6;
  costPop.style.left = `${left}px`; costPop.style.top = `${Math.max(8, top)}px`;
}
function costShow(hub, key) {
  const c = data?.keys?.[key]?.cost;
  if (!c) { costClose(); return; }
  costPop?.remove();
  costOpen = key;
  const p = costPop = hub.el("div", "jb-pop");
  p.setAttribute("role", "dialog");
  p.setAttribute("aria-label", `Расход по ${key}`);
  p.append(hub.el("div", "jb-pop-head", `${key} · $${usd(c.usd)}`));
  p.append(hub.el("div", "jb-pop-note", "по ценам API, не счёт подписки"));
  p.append(hub.el("div", "jb-pop-line", `токены: ${tok(c.tin)} in · ${tok(c.tout)} out`));
  p.append(hub.el("div", "jb-pop-note", "in включает чтение кэша"));
  if (c.est > 0) p.append(hub.el("div", "jb-pop-line", `≈оценка: ${Math.round((c.est / c.usd) * 100)}% суммы`));
  if (c.est > 0) p.append(hub.el("div", "jb-pop-note", "ходы без явной ссылки на задачу, отнесённые по последним 6 ч"));
  if (c.sessions?.length) {
    const t = hub.el("div", "jb-pop-top");
    t.append(hub.el("div", "jb-pop-note", "больше всего потратили"));
    for (const [n, u, i, o] of c.sessions) t.append(hub.el("div", "jb-pop-ses", `${n} — $${usd(u)} · ${tok(i)} / ${tok(o)}`));
    p.append(t);
  }
  p.append(hub.el("div", "jb-pop-note", `учтено с ${new Date((cost_since() || 0) * 1000).toLocaleDateString("ru")}`));
  document.body.append(p);
  costPlace();
}
const cost_since = () => data?.cost_info?.since;
document.addEventListener("click", (e) => { if (costPop && !costPop.contains(e.target) && !e.target.closest?.(".jb-cost")) costClose(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") costClose(); });
addEventListener("resize", () => costPlace());

function costButton(hub, key, rec) {
  const c = rec.cost;
  if (!c || !(c.usd > 0)) return null;
  const b = hub.el("button", "jb-chip jb-cost", `$${usd(c.usd)}`);
  b.type = "button"; b.dataset.key = key;
  b.title = `расход: $${usd(c.usd)} по ценам API (не счёт подписки). Нажмите — подробности`;
  b.setAttribute("aria-label", `Расход по ${key}: $${usd(c.usd)}`);
  b.addEventListener("click", () => { if (costOpen === key) costClose(); else costShow(hub, key); });
  return b;
}

function row(hub, key, rec, snap) {
  const is = data.issues[key] || {};
  const [hs, hl, to] = hubState(key, rec, snap, is.category);
  const tr = hub.el("div", "jb-row");
  const a = hub.el("a", "jb-key", key);
  a.href = `${data.url}/browse/${key}`; a.target = "_blank"; a.rel = "noopener";
  a.className = "jb-key";
  const sum = hub.el("span", "jb-sum", is.summary || "—");
  sum.title = is.summary || "";
  const review = /review|ревью/i.test(is.status || "") ? " review" : "";
  const label = is.status || "не в Jira";
  // у заглавных нет выносных: центр по высоте заглавных, иначе текст сидит выше центра
  const caps = label === label.toUpperCase() && label !== label.toLowerCase() ? " caps" : "";
  const st = hub.el("span", `jb-chip jira-${is.category || "none"}${review}${caps}`, caps ? "" : label);
  if (caps) st.append(hub.el("span", "jb-cap", label));
  st.title = `статус в Jira: ${is.status || "нет"}`;
  if (is.moved_to) { a.href = `${data.url}/browse/${is.moved_to}`; a.title = `теперь ${is.moved_to}`; }
  const hc = hub.el(to ? "button" : "span", `jb-chip hub-${hs}${to ? " go" : ""}`, hl);
  if (to) {
    hc.title = `открыть сессию ${to}`;
    hc.addEventListener("click", () => { location.hash = `#/s/${encodeURIComponent(to)}`; });
  }
  const who = hub.el("div", "jb-who");
  const byName = new Map(snap.sessions.map((s) => [s.name, s]));
  for (const [name, s] of Object.entries(rec.sessions).sort((x, y) => y[1].last - x[1].last)) {
    const sess = byName.get(name);
    if (!sess || sess.kind === "hub") continue;
    const on = is.category !== "done" && working(sess, s);
    const b = hub.el("button", `jb-agent ${on ? "on" : ""}`, `${sess.icon ? sess.icon + " " : ""}${name}`);
    b.title = `${sess.state} · упоминаний ${s.n} · ${ago(s.last)}`;
    b.addEventListener("click", () => { location.hash = `#/s/${encodeURIComponent(name)}`; });
    who.append(b);
  }
  const meta = hub.el("div", "jb-meta", [is.assignee && `в Jira: ${is.assignee}`, ago(rec.last)].filter(Boolean).join(" · "));
  const pills = hub.el("div", "jb-pills");
  pills.append(st, hc);
  const cb = costButton(hub, key, rec);
  if (cb) pills.append(cb);
  pills.append(askButton(hub, is.moved_to || key, snap));
  tr.append(a, sum, pills, who, meta);
  return { node: tr, hs, cat: is.category || "", inJira: !!data.issues[key], last: rec.last };
}

export default function register(hub) {
  hub.addStyle("web/style.css");
  let root = null, snap = null, list = null, note = null, count = null, chips = [];
  // каркас — один раз: строка фильтров и поиск живут между снимками (курсор и набранное не теряются)
  const frame = () => {
    const box = hub.el("div", "jb"), bar = hub.el("div", "jb-bar");
    chips = [["work", "В работе"], ["wait", "Ждут вас"], ["done", "Закрытые"], ["all", "Все"]].map(([id, label]) => {
      const b = hub.el("button", "chip", label);
      b.dataset.id = id;
      b.addEventListener("click", () => { filter = id; keep(KEY, id); draw(); });
      bar.append(b);
      return b;
    });
    const q = hub.el("input", "jb-q");
    q.placeholder = "Номер или слово";
    q.value = query;
    q.addEventListener("input", () => { query = q.value; keep(QKEY, query); draw(); });
    const find = hub.el("label", "jb-find");
    find.insertAdjacentHTML("beforeend", '<svg viewBox="0 0 24 24" width="14" height="14" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="11" cy="11" r="7"/><path d="m21 21-4.3-4.3"/></svg>');
    find.append(q);
    bar.append(find);
    note = hub.el("p", "hint warn"); count = hub.el("div", "jb-count"); list = hub.el("div", "jb-list");
    box.append(bar, note, count, list);
    root.replaceChildren(box);
  };
  draw = () => {
    if (!root || !snap) return;
    if (!root.querySelector(".jb")) frame();
    for (const c of chips) c.classList.toggle("on", c.dataset.id === filter);
    if (!data) { count.textContent = "Собираю задачи из журнала хаба…"; note.hidden = true; return; }
    note.hidden = !data.jira_error;
    note.textContent = data.jira_error ? `${data.jira_error} — статусы Jira от ${ago(data.jira_at)}` : "";
    const known = Object.keys(data.issues).length > 0;
    const rows = Object.entries(data.keys).map(([k, r]) => [k, row(hub, k, r, snap)])
      .filter(([, r]) => r.inJira || !known)   // номер, которого нет в Jira, — случайное совпадение (UTF-8 и т. п.)
      .filter(([k, r]) => {
        const t = (k + " " + (data.issues[k]?.summary || "")).toLowerCase();
        if (query && !t.includes(query.toLowerCase())) return false;
        if (filter === "work") return r.hs === "work" || r.hs === "wait" || r.cat === "indeterminate";
        if (filter === "wait") return r.hs === "wait";
        if (filter === "done") return r.cat === "done";
        return true;
      })
      .sort((a, b) => ({ wait: 0, work: 1 }[a[1].hs] ?? 2) - ({ wait: 0, work: 1 }[b[1].hs] ?? 2) || b[1].last - a[1].last);
    count.textContent = `${rows.length} задач`;
    list.replaceChildren(...rows.map(([, r]) => r.node));
    if (!rows.length) list.append(hub.el("p", "hint", "Здесь пусто."));
    if (costOpen) costPlace();
  };
  hub.addView({
    id: "jira", title: "Задачи Jira", subtitle: "что в работе у агентов", icon: "board",
    render(r, s) { root = r; snap = s; draw(); },
    show() { load(hub); timer = setInterval(() => load(hub), 30000); },
    hide() { clearInterval(timer); costClose(); },
  });
  load(hub);
}

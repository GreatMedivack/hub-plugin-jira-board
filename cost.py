"""Расход по задачам Jira: деньги и токены по ходам сессий, привязанные к ключам задач.

Деньги — из ядра (core.usage: facts + spends — приращения накопительного total_cost_usd по ходам, цены Claude Code).
Токены (in/out) и упоминания ключей — из журнала хаба: последние 30 дней при первом запуске, дальше инкрементально.
Хранилище (state/jira-board/cost/) переживает ротацию журнала; index.json плагина здесь не участвует.

Привязка хода (turn.result) к ключу:
  • исполнитель, поставленный на ключи (ключи в поручении или поле board) — все его ходы целиком на эти ключи, поровну;
  • иначе — ключи, упомянутые в событиях сессии между предыдущим результатом и этим, и в тексте самого результата,
    поровну (явная привязка);
  • иначе, если сессия упоминала ключи не дольше STICKY назад, — те же ключи, но это «≈оценка»;
  • иначе ход ни к какой задаче не относится.
"""
import glob
import json
import os
import sys
import time

STICKY = 6 * 3600
DAYS = 30
TOP = 5
# не упоминание задачи: служебное ядра и вывод команд (как в main.SKIP)
SKIP = ("catalog.loaded", "session.info", "account.limits", "owner.", "news.", "core.", "tools.", "turn.started",
        "host.", "session.recap", "watch.", "turn.tool_result", "task.noted")


def events(path, start, rx, add):
    """Строки журнала с позиции start → записи в add. Возвращает позицию после последней целой строки."""
    pos = start
    with open(path, "rb") as f:
        f.seek(start)
        for line in f:
            if not line.endswith(b"\n"):
                break
            pos += len(line)
            if b'"type":"core.snapshot"' in line[:200]:
                continue
            try:
                e = json.loads(line)
            except ValueError:
                continue
            rec = record(e, rx)
            if rec:
                add(rec)
    return pos


def record(e, rx):
    t, ent, d = e.get("type") or "", e.get("entity"), e.get("data") or {}
    seq, ts = e.get("seq"), e.get("ts")
    if not isinstance(seq, int) or not isinstance(ts, (int, float)):
        return None
    if t == "turn.result":
        if not ent:
            return None
        n = lambda v: v if isinstance(v, int) and not isinstance(v, bool) else 0   # noqa: E731
        return ["r", seq, ts, ent, n(d.get("tokens_in")), n(d.get("tokens_out")), sorted(set(rx.findall(str(d.get("text") or ""))))]
    if t == "delegation.created":
        keys = sorted(set(rx.findall(f"{d.get('context') or ''} {d.get('board') or ''}")))
        return ["x", seq, ts, d["session"], keys] if keys and isinstance(d.get("session"), str) else None
    if t == "session.renamed":
        return ["n", seq, ts, ent, d["to"]] if ent and isinstance(d.get("to"), str) else None
    if t.startswith(SKIP):
        return None
    keys = sorted(set(rx.findall(json.dumps(d, ensure_ascii=False))))
    who = ent or d.get("to") or d.get("session")
    return ["m", seq, ts, who, keys] if keys and isinstance(who, str) else None


class Store:
    """Записи расхода: append-only records.jsonl (уникальны по seq) + state.json (что уже прочитано)."""

    def __init__(self, folder):
        self.dir = folder
        self.records, self.state = {}, {}
        self.load()

    def load(self):
        os.makedirs(self.dir, exist_ok=True)
        try:
            with open(os.path.join(self.dir, "state.json")) as f:
                self.state = json.load(f)
        except (OSError, ValueError):
            self.state = {}
        try:
            with open(os.path.join(self.dir, "records.jsonl")) as f:
                for line in f:
                    try:
                        r = json.loads(line)
                        self.records[r[1]] = r
                    except (ValueError, IndexError, TypeError):
                        continue   # оборванная строка при падении — перечитается из журнала
        except OSError:
            pass

    def reset(self, **state):
        self.records = {}
        for n in ("records.jsonl", "state.json"):
            try:
                os.remove(os.path.join(self.dir, n))
            except OSError:
                pass
        self.state = dict(state)

    def save(self):
        tmp = os.path.join(self.dir, "state.json.tmp")
        with open(tmp, "w") as f:
            json.dump(self.state, f)
        os.replace(tmp, os.path.join(self.dir, "state.json"))

    def adder(self, out):
        def add(r):
            if r[1] not in self.records:
                self.records[r[1]] = r
                out.append(json.dumps(r, ensure_ascii=False, separators=(",", ":")))
        return add

    def flush(self, lines):
        if lines:
            with open(os.path.join(self.dir, "records.jsonl"), "a") as f:
                f.write("\n".join(lines) + "\n")


def sync(store, state_dir, rx, projects, now=None):
    """Дочитать журналы: архивы за последние DAYS дней (один раз каждый) и текущий журнал с места остановки. Ключи
    проектов изменились — всё заново: записи были собраны по другому регулярному выражению."""
    now = time.time() if now is None else now
    st = store.state
    if st.get("projects") != sorted(projects):
        store.reset(projects=sorted(projects), since=now - DAYS * 86400, done=[], cur={})
        st = store.state
    lines = []
    add = store.adder(lines)
    done = set(st.setdefault("done", []))
    arch = sorted(glob.glob(os.path.join(state_dir, "journal-archive", "journal-*.jsonl")), key=os.path.getmtime)
    for p in arch:
        name = os.path.basename(p)
        if name in done or os.path.getmtime(p) < st["since"]:
            continue
        events(p, 0, rx, add)
        done.add(name)
    cur, path = st.setdefault("cur", {}), os.path.join(state_dir, "journal.jsonl")
    try:
        with open(path, "rb") as f:
            head, size = f.readline(), f.seek(0, 2)
    except FileNotFoundError:
        head, size = None, 0
    if head is not None:
        if head.decode(errors="replace") != cur.get("first") or size < cur.get("offset", 0):
            cur.update(first=head.decode(errors="replace"), offset=0)   # ротация: прежний журнал уже в архиве
        cur["offset"] = events(path, cur.get("offset", 0), rx, add)
    store.flush(lines)
    st["done"] = sorted(done)
    store.save()


def attribute(records, paid, since, sticky=STICKY):
    """records — записи хранилища, paid — [{session, ts, usd}] из core.usage.spends. → {by_key, total, attributed}."""
    usd = {}
    for x in paid:
        usd[(x["session"], x["ts"])] = usd.get((x["session"], x["ts"]), 0) + x["usd"]
    recs = sorted(records, key=lambda r: (r[2], r[1]))
    alias = {}
    for r in recs:
        if r[0] == "n":
            alias[r[3]] = r[4]

    def canon(n):
        for _ in range(8):   # цепочка переименований
            if n not in alias:
                break
            n = alias[n]
        return n
    execs = {}
    for r in recs:
        if r[0] == "x":
            execs.setdefault(canon(r[3]), set()).update(r[4])
    pend, cur, by, total, attributed = {}, {}, {}, 0.0, 0.0

    def put(keys, s, ts, d, tin, tout, est):
        for k in keys:
            b = by.setdefault(k, {"usd": 0.0, "est": 0.0, "tin": 0, "tout": 0, "turns": 0, "last": 0, "sessions": {}})
            share = d / len(keys)
            b["usd"] += share
            b["est"] += share if est else 0
            b["tin"] += tin / len(keys)
            b["tout"] += tout / len(keys)
            b["turns"] += 1
            b["last"] = max(b["last"], ts)
            ss = b["sessions"].setdefault(s, [0.0, 0, 0])
            ss[0] += share
            ss[1] += tin / len(keys)
            ss[2] += tout / len(keys)
    for r in recs:
        kind = r[0]
        if kind == "m":
            pend.setdefault(canon(r[3]), set()).update(r[4])
        elif kind == "r" and r[2] >= since:
            s = canon(r[3])
            d, tin, tout = usd.get((r[3], r[2]), 0.0), r[4], r[5]
            total += d
            if s in execs:
                keys, est = sorted(execs[s]), False
                pend.pop(s, None)
            else:
                keys = sorted(pend.pop(s, set()) | set(r[6]))
                est = False
                if keys:
                    cur[s] = (r[2], keys)
                elif s in cur and r[2] - cur[s][0] < sticky:
                    keys, est = cur[s][1], True
            if keys:
                attributed += d
                put(keys, s, r[2], d, tin, tout, est)
        elif kind == "r":
            pend.pop(canon(r[3]), None)
    for b in by.values():
        top = sorted(b["sessions"].items(), key=lambda kv: -kv[1][0])[:TOP]
        b["sessions"] = [[n, round(v[0], 4), round(v[1]), round(v[2])] for n, v in top]
        b["usd"], b["est"] = round(b["usd"], 4), round(b["est"], 4)
        b["tin"], b["tout"] = round(b["tin"]), round(b["tout"])
    return {"by_key": by, "total": round(total, 4), "attributed": round(attributed, 4)}


def merge(a, b):
    """Расход по старому номеру и по новому, куда задача переехала, — один."""
    if not a or not b:
        return a or b
    ss = {}
    for n, u, i, o in a["sessions"] + b["sessions"]:
        x = ss.setdefault(n, [0.0, 0, 0])
        x[0] += u
        x[1] += i
        x[2] += o
    top = sorted(ss.items(), key=lambda kv: -kv[1][0])[:TOP]
    return {"usd": round(a["usd"] + b["usd"], 4), "est": round(a["est"] + b["est"], 4), "tin": a["tin"] + b["tin"],
            "tout": a["tout"] + b["tout"], "turns": a["turns"] + b["turns"], "last": max(a["last"], b["last"]),
            "sessions": [[n, round(v[0], 4), v[1], v[2]] for n, v in top]}


def load_usage(state_dir):
    """Модуль расхода ядра или (None, причина): ядро другой версии или без модуля — плагин работает без $."""
    try:
        try:
            from core import usage
        except ImportError:
            code = os.path.join(state_dir, "code")   # слой кода хаба; версию не прибиваем
            if code not in sys.path and os.path.isdir(code):
                sys.path.append(code)
            from core import usage
        if not (callable(getattr(usage, "facts", None)) and callable(getattr(usage, "spends", None))):
            return None, "в ядре нет core.usage.facts/spends"
        return usage, None
    except Exception as e:  # noqa: BLE001
        return None, f"core.usage недоступен: {str(e)[:100] or e.__class__.__name__}"


def paid_turns(usage, state_dir):
    items = usage.facts(state_dir)
    paid, _ = usage.spends(items)
    return [x for x in paid if x.get("usd") is not None and not str(x["session"]).startswith("mod:")]


def run(store, state_dir, rx, projects, usage, now=None):
    """Один проход: журналы → записи, деньги из ядра → расход по ключам. Любой сбой — исключение (вызывающий пишет одну строку)."""
    sync(store, state_dir, rx, projects, now)
    res = attribute(list(store.records.values()), paid_turns(usage, state_dir), store.state["since"])
    res["since"] = store.state["since"]
    return res

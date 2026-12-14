"""Процесс плагина «Задачи Jira»: читает журнал хаба (только чтение), собирает, какие задачи Jira упоминали сессии и
поручения, и раз в несколько минут спрашивает у Jira статус, заголовок и исполнителя — через подключение хаба к
Atlassian (вход владельца, rovo.py), только поиском. Итог — web/data.json для вида; Jira недоступна — вид на данных хаба.
"""
import datetime
import json
import os
import re
import sys
import threading
import time
import urllib.request

from core import catalog

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import cost  # noqa: E402

HERE = os.path.dirname(os.path.abspath(__file__))
STATE_DIR = os.environ.get("HUB_STATE_DIR") or open(os.path.join(catalog.config_dir(), "state-dir")).read().strip()
JOURNAL = os.path.join(STATE_DIR, "journal.jsonl")
# индекс — вне папки плагина: хаб считает версию страницы по всем файлам расширения и перезагружает вкладку, когда она
# меняется (владелец 06.10: «браузер постоянно моргает» — файлы плагина менялись каждые 20 с)
INDEX = os.path.join(STATE_DIR, "jira-board", "index.json")
COST_DIR = os.path.join(STATE_DIR, "jira-board", "cost")   # расход: тоже вне папки плагина
COST_EVERY = 120
OUT = os.path.join(HERE, "web", "data.json")
EVERY, JIRA_EVERY = 20, 300
# не упоминание задачи: служебное ядра и вывод команд (там номера бывают случайно — grep, отчёты, списки)
SKIP = ("catalog.loaded", "session.info", "account.limits", "owner.", "news.", "core.", "tools.", "turn.started",
        "host.", "session.recap", "watch.", "turn.tool_result", "task.noted")


# web/data.json отдаётся странице только из папки плагина, а версия страницы — размер и время файлов там. Поэтому файл
# всегда одного размера (добивается пробелами, растёт ступенями) и с одним временем: для хаба он не меняется, а вид
# читает его свежим (?t= в адресе). Новая ступень размера — одна перезагрузка вкладок.
FIXED_MTIME = 1_000_000_000
STEP = 256 << 10


def write(path, data, fixed=False):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    raw = json.dumps(data, ensure_ascii=False).encode()
    if fixed:
        raw += b" " * (-(len(raw) + 1) % STEP + 1)
    with open(path + ".tmp", "wb") as f:
        f.write(raw)
    if fixed:
        os.utime(path + ".tmp", (FIXED_MTIME, FIXED_MTIME))
    os.replace(path + ".tmp", path)


def load_index():
    try:
        with open(INDEX) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"offset": 0, "first": None, "keys": {}, "sessions": []}


def key_re(projects):
    return re.compile(r"(?<![\w/-])((?:%s)-\d+)(?![\w-])" % "|".join(re.escape(p) for p in sorted(projects, key=len, reverse=True)))


def scan(idx, rx):
    """Новые строки журнала → упоминания задач: кто (сессия), когда, в каком поручении. Журнал сменился — заново."""
    try:
        with open(JOURNAL, "rb") as f:
            head = f.readline()
            size = f.seek(0, 2)
            if head != (idx.get("first") or "").encode() or size < idx["offset"]:
                idx.update(offset=0, first=head.decode(errors="replace"), keys={}, sessions=[])   # moved — оставить
            f.seek(idx["offset"])
            chunk = f.read()
    except FileNotFoundError:
        return
    end = chunk.rfind(b"\n") + 1
    idx["offset"] += end
    sessions = set(idx["sessions"])
    for line in chunk[:end].splitlines():
        try:
            e = json.loads(line)
        except ValueError:
            continue
        t, ent, data = e.get("type", ""), e.get("entity"), e.get("data") or {}
        if t == "session.requested" and ent:
            sessions.add(ent)
        if t.startswith(SKIP):
            continue
        keys = set(rx.findall(json.dumps(data, ensure_ascii=False)))
        if not keys:
            continue
        who = data.get("session") if t == "delegation.created" else (ent if ent in sessions else data.get("to"))
        task = f"d{e['seq']}" if t == "delegation.created" else None
        for k in keys:
            rec = idx["keys"].setdefault(k, {"first": e["ts"], "last": e["ts"], "sessions": {}, "tasks": {}})
            rec["last"] = max(rec["last"], e["ts"])
            if who in sessions:
                s = rec["sessions"].setdefault(who, {"first": e["ts"], "last": e["ts"], "n": 0})
                s["last"], s["n"] = e["ts"], s["n"] + 1
            if task and who:
                rec["tasks"][task] = who
    idx["sessions"] = sorted(sessions)


def updated(it):
    try:
        return datetime.datetime.fromisoformat(it["fields"]["updated"]).timestamp()
    except (KeyError, ValueError, TypeError):
        return time.time()


def issue(it):
    f = it.get("fields") or {}
    st = f.get("status") or {}
    return {"summary": f.get("summary") or "", "status": st.get("name") or "",
            "category": (st.get("statusCategory") or {}).get("key") or "",
            "assignee": (f.get("assignee") or {}).get("displayName") or "", "type": (f.get("issuetype") or {}).get("name") or ""}


def jira(keys, cloud, moved, cfg, seed=None):
    """Статус, заголовок, исполнитель — через подключение хаба к Atlassian (rovo.py), только чтение: поиск по JQL.
    Задача, переехавшая в другой проект, по старому номеру в поиске не находится — её читаем по номеру (getJiraIssue)
    и запоминаем новый номер в moved. seed — {ключ: запись индекса} и `jira.open_mine`: открытые задачи владельца в проектах
    плагина добавляются на доску и без упоминаний в журнале (хаб без истории работы с Jira — например, новая машина)."""
    from rovo import Rovo
    fields = ["summary", "status", "assignee", "issuetype"]
    out, r = {}, None
    try:
        r = Rovo(cfg)
        if seed is not None:
            projects = ",".join(f'"{p}"' for p in (cfg.get("jira") or {}).get("projects") or [])
            res = r.tool("searchJiraIssuesUsingJql", {"cloudId": cloud, "maxResults": 100, "fields": fields + ["updated"],
                                                      "jql": f"project in ({projects}) AND assignee = currentUser() AND statusCategory != Done"})
            for it in res.get("issues") or []:
                seed.setdefault(it["key"], {"first": updated(it), "last": updated(it), "sessions": {}, "tasks": {}})
            keys = sorted({*keys, *seed})
        want = sorted({moved.get(k) or k for k in keys})
        for i in range(0, len(want), 100):
            res = r.tool("searchJiraIssuesUsingJql", {"cloudId": cloud, "jql": "key in (%s)" % ",".join(want[i:i + 100]),
                                                      "fields": fields, "maxResults": 100})
            for it in res.get("issues") or []:
                out[it["key"]] = issue(it)
        for k in keys:
            if k in out or (moved.get(k) in out):
                continue
            try:
                it = r.tool("getJiraIssue", {"cloudId": cloud, "issueIdOrKey": k, "fields": fields})
            except RuntimeError:
                continue   # нет такой задачи — случайное совпадение номера
            moved[k] = it["key"]
            out[it["key"]] = issue(it)
        # чьи: только задачи владельца (владелец 10.10, q71817: «только мои задачи») — тот же поиск с assignee =
        # currentUser(): вход в Atlassian — его
        found = sorted(out)
        for i in range(0, len(found), 100):
            res = r.tool("searchJiraIssuesUsingJql", {"cloudId": cloud, "jql": "key in (%s) AND assignee = currentUser()"
                                                      % ",".join(found[i:i + 100]), "fields": ["summary"], "maxResults": 100})
            for it in res.get("issues") or []:
                if it["key"] in out:
                    out[it["key"]]["mine"] = True
        for k, new in moved.items():
            if k in keys and new in out and k != new:
                out[k] = {**out[new], "moved_to": new}
        return out, None
    except Exception as e:  # noqa: BLE001 — Jira недоступна: вид остаётся на данных хаба
        return None, f"Jira недоступна: {str(e)[:120] or e.__class__.__name__}"
    finally:
        if r:
            r.close()


def only_mine(issues, keys):
    """На доске — только задачи владельца (исполнитель в Jira — он). Jira ещё не ответила — пусто, а не все подряд."""
    mine = {k: v for k, v in issues.items() if v.get("mine")}
    return {"issues": mine, "keys": {k: v for k, v in keys.items() if k in mine}}


def cloud_id(url):
    """cloudId сайта; системный прокси (корпоративный) бывает закрыт для Atlassian — тогда напрямую."""
    for opener in (urllib.request.build_opener(), urllib.request.build_opener(urllib.request.ProxyHandler({}))):
        try:
            return json.load(opener.open(url + "/_edge/tenant_info", timeout=20))["cloudId"]
        except (OSError, ValueError, KeyError):
            continue
    return None


COST = {"res": None, "err": None}   # итог последнего прохода расхода; пишет поток cost_loop, читает main


def cost_loop():
    """Расход по задачам — отдельным потоком: первый проход (архивы ядра, 30 дней журнала) идёт минуты и не должен задерживать
    доску. Любой сбой (нет core.usage, формат ядра другой) — одна строка в лог, плагин работает как раньше, без $."""
    store, usage, last = cost.Store(COST_DIR), None, None
    while True:
        try:
            projects = list((catalog.load_config(STATE_DIR).get("jira") or {}).get("projects") or [])
            if projects:
                if usage is None:
                    usage, why = cost.load_usage(STATE_DIR)
                    if usage is None:
                        raise RuntimeError(why)
                COST["res"], COST["err"], last = cost.run(store, STATE_DIR, key_re(projects), projects, usage), None, None
        except Exception as e:  # noqa: BLE001
            COST["res"], COST["err"] = None, f"расход недоступен: {str(e)[:120] or e.__class__.__name__}"
            if COST["err"] != last:
                print("jira-board:", COST["err"], file=sys.stderr, flush=True)
            last = COST["err"]
        time.sleep(COST_EVERY)


def with_cost(keys, moved):
    """Расход в записи ключей для вида: по номеру и по тому, куда задача переехала."""
    res = COST["res"]
    if not res:
        return keys, None
    by = res["by_key"]
    out = {}
    for k, v in keys.items():
        c = cost.merge(by.get(k), by.get(moved.get(k)) if moved.get(k) not in (None, k) else None)
        out[k] = {**v, "cost": c} if c else v
    return out, {"since": res["since"], "total": res["total"], "attributed": res["attributed"]}


def main():
    threading.Thread(target=cost_loop, daemon=True, name="jira-board-cost").start()
    idx, issues, jira_at, err = load_index(), {}, 0, None
    try:
        with open(OUT) as f:
            issues = json.load(f).get("issues") or {}
    except (OSError, ValueError):
        pass
    while True:
        full = catalog.load_config(STATE_DIR)
        cfg = full.get("jira") or {}
        url, projects = str(cfg.get("url") or "").rstrip("/"), list(cfg.get("projects") or [])
        if projects:
            scan(idx, key_re(projects))
            write(INDEX, idx)
        open_mine = bool(cfg.get("open_mine")) and bool(projects)
        if url and (idx["keys"] or open_mine) and time.time() - jira_at > JIRA_EVERY:
            cloud = cloud_id(url)
            got, err = jira(sorted(idx["keys"]), cloud, idx.setdefault("moved", {}), full, idx["keys"] if open_mine else None) \
                if cloud else (None, "не узнать cloudId сайта Jira")
            write(INDEX, idx)
            jira_at = time.time()
            if got is not None:
                issues = got
        board = only_mine(issues, idx["keys"])
        board["keys"], info = with_cost(board["keys"], idx.get("moved") or {})
        write(OUT, {"generated": time.time(), "url": url, "jira_at": jira_at, "jira_error": err, "cost_info": info,
                    **board}, fixed=True)
        time.sleep(EVERY)


if __name__ == "__main__":
    main()

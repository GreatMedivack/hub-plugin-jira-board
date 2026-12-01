import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))
import cost  # noqa: E402

try:   # деньги считает ядро: без него тесты, которым нужен его spends, пропускаются
    sys.path.insert(0, os.environ.get("HUB_CODE") or "/data/hub/state/code")
    from core import usage
except Exception:  # noqa: BLE001
    usage = None

RX = __import__("re").compile(r"(?<![\w/-])((?:DEV|OPS)-\d+)(?![\w-])")
T0 = 1_800_000_000


def ev(seq, ts, typ, ent=None, **data):
    return {"seq": seq, "ts": ts, "src": "host", "type": typ, "entity": ent, "data": data}


def res(seq, ts, s, text="", tin=1000, tout=10, usd=1.0):
    return ev(seq, ts, "turn.result", s, text=text, tokens_in=tin, tokens_out=tout, cost_usd=usd)


def recs(events):
    out = [cost.record(e, RX) for e in events]
    return [r for r in out if r]


def paid(events):
    """Приращения из накопительного cost_usd — то, что отдаёт core.usage.spends."""
    last, out = {}, []
    for e in events:
        if e["type"] == "turn.result":
            s, c = e["entity"], e["data"]["cost_usd"]
            out.append({"session": s, "ts": e["ts"], "usd": c - last.get(s, 0)})
            last[s] = c
    return out


def run(events, since=0):
    return cost.attribute(recs(events), paid(events), since)


class Attribute(unittest.TestCase):
    def test_explicit_mention_goes_to_key(self):
        e = [ev(1, T0, "message.received", "dev", text="сделай DEV-1"), res(2, T0 + 60, "dev", usd=2.0, tin=500, tout=7)]
        r = run(e)["by_key"]["DEV-1"]
        self.assertEqual((r["usd"], r["est"], r["tin"], r["tout"]), (2.0, 0, 500, 7))
        self.assertEqual(r["sessions"], [["dev", 2.0, 500, 7]])

    def test_several_keys_split_equally(self):
        e = [ev(1, T0, "message.received", "dev", text="DEV-1 и OPS-2"), res(2, T0 + 60, "dev", usd=3.0, tin=100)]
        by = run(e)["by_key"]
        self.assertEqual((by["DEV-1"]["usd"], by["OPS-2"]["usd"], by["DEV-1"]["tin"]), (1.5, 1.5, 50))

    def test_key_in_result_text_counts(self):
        r = run([res(1, T0, "dev", text="DEV-7 готово", usd=1.0)])["by_key"]
        self.assertEqual(r["DEV-7"]["usd"], 1.0)

    def test_sticky_is_marked_estimate_and_expires(self):
        e = [ev(1, T0, "message.received", "dev", text="DEV-1"), res(2, T0 + 10, "dev", usd=1.0),
             res(3, T0 + 3600, "dev", usd=3.0),                      # через час, без упоминаний: ≈оценка
             res(4, T0 + 7 * 3600, "dev", usd=6.0)]                  # дальше 6 ч от последнего упоминания: ничьё
        out = run(e)
        b = out["by_key"]["DEV-1"]
        self.assertEqual((b["usd"], b["est"]), (3.0, 2.0))
        self.assertEqual((out["total"], out["attributed"]), (6.0, 3.0))

    def test_sticky_does_not_extend_itself(self):
        e = [ev(1, T0, "message.received", "dev", text="DEV-1"), res(2, T0 + 10, "dev", usd=1),
             res(3, T0 + 5 * 3600, "dev", usd=2), res(4, T0 + 10 * 3600, "dev", usd=3)]
        self.assertEqual(run(e)["by_key"]["DEV-1"]["usd"], 2.0)

    def test_executor_on_key_all_turns_and_not_counted_twice(self):
        e = [ev(1, T0, "delegation.created", None, session="dev-d1", for_session="dev", context="разбери DEV-5"),
             ev(2, T0 + 1, "turn.tool", "dev-d1", name="Bash", input="ничего про ключ"),
             res(3, T0 + 30, "dev-d1", usd=4.0),
             res(4, T0 + 90, "dev-d1", usd=6.0),
             # поручившая сессия упоминает ключ и тратит своё — исполнителя она не удваивает
             ev(5, T0 + 100, "message.received", "dev", text="что там с DEV-5"), res(6, T0 + 120, "dev", usd=1.0)]
        out = run(e)
        b = out["by_key"]["DEV-5"]
        self.assertEqual(b["usd"], 7.0)   # 4 + 2 исполнителя + 1 своя, не 4+2+(4+2+1)
        self.assertEqual(sorted(s[0] for s in b["sessions"]), ["dev", "dev-d1"])
        self.assertEqual(b["est"], 0)

    def test_executor_other_keys_in_its_events_ignored(self):
        e = [ev(1, T0, "delegation.created", None, session="x-d1", for_session="x", context="DEV-5"),
             ev(2, T0 + 1, "turn.tool", "x-d1", cmd="grep DEV-9"), res(3, T0 + 30, "x-d1", usd=2.0)]
        by = run(e)["by_key"]
        self.assertEqual(list(by), ["DEV-5"])

    def test_board_field_names_the_key(self):
        r = cost.record(ev(1, T0, "delegation.created", None, session="x-d1", for_session="x", context="без ключей", board="OPS-3"), RX)
        self.assertEqual(r[4], ["OPS-3"])

    def test_rename_joins_streams(self):
        e = [ev(1, T0, "message.received", "old", text="DEV-1"), ev(2, T0 + 1, "session.renamed", "old", to="new"),
             res(3, T0 + 30, "new", usd=2.0)]
        b = run(e)["by_key"]["DEV-1"]
        self.assertEqual((b["usd"], b["sessions"][0][0]), (2.0, "new"))

    def test_since_cuts_old_turns(self):
        e = [res(1, T0, "dev", text="DEV-1", usd=1.0), res(2, T0 + 100, "dev", text="DEV-1", usd=3.0)]
        self.assertEqual(run(e, since=T0 + 50)["by_key"]["DEV-1"]["usd"], 2.0)

    def test_top5_sessions(self):
        e = []
        for i in range(7):
            e += [res(10 + i, T0 + i, f"s{i}", text="DEV-1", usd=float(i + 1))]
        b = run(e)["by_key"]["DEV-1"]
        self.assertEqual([s[0] for s in b["sessions"]], ["s6", "s5", "s4", "s3", "s2"])

    def test_merge_moved_key(self):
        a = run([res(1, T0, "s", text="DEV-1", usd=1)])["by_key"]["DEV-1"]
        b = run([res(1, T0, "s", text="OPS-1", usd=2)])["by_key"]["OPS-1"]
        m = cost.merge(a, b)
        self.assertEqual((m["usd"], m["turns"], m["sessions"][0][1]), (3.0, 2, 3.0))
        self.assertIs(cost.merge(a, None), a)


@unittest.skipUnless(usage, "нет core.usage")
class WithCoreSpends(unittest.TestCase):
    """Накопительный итог, его сброс и форк — на настоящем core.usage.spends."""

    def facts(self, events):
        return [usage._fact(e) for e in events if usage._fact(e)]

    def test_cumulative_reset_and_fork(self):
        e = [ev(1, T0, "message.received", "dev", text="DEV-1"), res(2, T0 + 1, "dev", usd=10.0),
             res(3, T0 + 2, "dev", text="DEV-1", usd=14.0),          # +4
             res(4, T0 + 3, "dev", text="DEV-1", usd=3.0),           # сброс: новый разговор, весь итог 3.0
             ev(5, T0 + 4, "session.requested", "fork", fork_of="dev", session_id="x"),
             res(6, T0 + 5, "fork", text="DEV-1", usd=5.0)]          # форк начал не с нуля: база — итог родителя не выше 5.0
        paid_, _ = usage.spends(self.facts(e))
        by = cost.attribute(recs(e), paid_, 0)["by_key"]["DEV-1"]
        # 10 + 4 + 3 + (5 - 3)
        self.assertAlmostEqual(by["usd"], 19.0)

    def test_rename_with_core_spends(self):
        e = [ev(1, T0, "message.received", "a", text="DEV-1"), res(2, T0 + 1, "a", usd=2.0),
             ev(3, T0 + 2, "session.renamed", "a", to="b"), res(4, T0 + 3, "b", usd=5.0)]
        paid_, _ = usage.spends(self.facts(e))
        by = cost.attribute(recs(e), paid_, 0)["by_key"]["DEV-1"]
        self.assertAlmostEqual(by["usd"], 5.0)   # итог переехал с сессией: ход b стоит 5 - 2 = 3
        self.assertEqual(by["turns"], 2)


def write_journal(path, events):
    with open(path, "w") as f:
        for e in events:
            f.write(json.dumps(e) + "\n")


class Sync(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.d, "journal-archive"))
        self.store = cost.Store(os.path.join(self.d, "jira-board", "cost"))
        self.cur = os.path.join(self.d, "journal.jsonl")
        self.addCleanup(shutil.rmtree, self.d, True)
        self.now = T0 + 86400

    def sync(self):
        cost.sync(self.store, self.d, RX, ["DEV"], self.now)

    def test_rotation_keeps_everything_once(self):
        a = [ev(1, T0, "message.received", "dev", text="DEV-1"), res(2, T0 + 10, "dev", usd=1.0)]
        write_journal(self.cur, a)
        self.sync()
        self.assertEqual(len(self.store.records), 2)
        # ротация: журнал уходит в архив, новый начинается с хвоста сессии (те же события) и новыми
        os.replace(self.cur, os.path.join(self.d, "journal-archive", "journal-1-2.jsonl"))
        b = a[1:] + [res(3, T0 + 20, "dev", text="DEV-1", usd=2.0)]
        write_journal(self.cur, b)
        self.sync()
        self.sync()
        self.assertEqual(sorted(self.store.records), [1, 2, 3])
        out = cost.attribute(list(self.store.records.values()), paid(a + b[1:]), 0)
        self.assertEqual(out["by_key"]["DEV-1"]["usd"], 2.0)   # итог 2.0: 1.0 + приращение 1.0, ход из хвоста не задвоен

    def test_incremental_and_survives_restart(self):
        write_journal(self.cur, [res(1, T0, "dev", text="DEV-1", usd=1)])
        self.sync()
        with open(self.cur, "a") as f:
            f.write(json.dumps(res(2, T0 + 5, "dev", text="DEV-1", usd=2)) + "\n")
            f.write('{"seq":3,"ts":')   # недописанная строка не теряется и не ломает
        self.sync()
        self.assertEqual(sorted(self.store.records), [1, 2])
        again = cost.Store(self.store.dir)
        self.assertEqual(sorted(again.records), [1, 2])
        self.assertGreater(again.state["cur"]["offset"], 0)

    def test_second_pass_does_not_reread_archives(self):
        arch = os.path.join(self.d, "journal-archive", "journal-1-2.jsonl")
        write_journal(arch, [res(1, T0, "dev", text="DEV-1", usd=1)])
        os.utime(arch, (T0 + 10, T0 + 10))
        write_journal(self.cur, [res(3, T0 + 5, "dev", text="DEV-1", usd=2)])
        read = []
        real = cost.events

        def spy(path, start, rx, add):
            read.append((os.path.basename(path), start))
            return real(path, start, rx, add)
        cost.events = spy
        self.addCleanup(setattr, cost, "events", real)
        self.sync()
        self.assertIn(("journal-1-2.jsonl", 0), read)
        read.clear()
        self.sync()
        self.sync()
        self.assertTrue(all(n == "journal.jsonl" and st > 0 for n, st in read), read)   # архив — ни разу, журнал — с места остановки
        self.assertEqual(sorted(self.store.records), [1, 3])

    def test_old_archives_not_read_and_projects_change_resets(self):
        old = os.path.join(self.d, "journal-archive", "journal-1-2.jsonl")
        write_journal(old, [res(1, T0 - 90 * 86400, "dev", text="DEV-1")])
        os.utime(old, (T0 - 90 * 86400, T0 - 90 * 86400))
        write_journal(self.cur, [res(5, T0, "dev", text="DEV-1")])
        self.sync()
        self.assertEqual(sorted(self.store.records), [5])
        cost.sync(self.store, self.d, RX, ["DEV", "OPS"], self.now)
        self.assertEqual(self.store.state["projects"], ["DEV", "OPS"])

    def test_snapshot_lines_skipped(self):
        with open(self.cur, "w") as f:
            f.write(json.dumps({"seq": 1, "ts": T0, "src": "core", "type": "core.snapshot", "entity": None,
                                "data": {"x": "DEV-1" * 10}}) + "\n")
        self.sync()
        self.assertEqual(self.store.records, {})


class Fallback(unittest.TestCase):
    def test_no_usage_gives_reason_not_exception(self):
        import builtins
        real = builtins.__import__

        def deny(name, *a, **k):
            if name == "core" or name.startswith("core."):
                raise ImportError("нет ядра")
            return real(name, *a, **k)
        builtins.__import__ = deny
        try:
            u, why = cost.load_usage("/nonexistent")
        finally:
            builtins.__import__ = real
        self.assertIsNone(u)
        self.assertIn("core.usage", why)


if __name__ == "__main__":
    unittest.main()

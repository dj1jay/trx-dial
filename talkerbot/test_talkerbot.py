#!/usr/bin/env python3
"""Tests für talkerbot: python3 -m unittest test_talkerbot -v"""
import configparser
import json
import os
import tempfile
import time
import unittest

import talkerbot as tb


def make_cfg(**overrides):
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read_dict(tb.DEFAULTS)
    cfg.set("telegram", "chat_ids", "-100123, 42")
    cfg.set("telegram", "chats_file", "")        # nichts auf die Platte schreiben
    cfg.set("format", "tgnames", "")
    for key, val in overrides.items():
        section, option = key.split("__")
        cfg.set(section, option, val)
    return cfg


class FakeSender:
    def __init__(self):
        self.jobs = []

    def put(self, job):
        self.jobs.append(job)
        if job.kind == "send" and job.ref is not None:
            job.ref["message_id"] = len(self.jobs)


class FakeNames:
    source = "x"

    def __init__(self, names):
        self.names = names

    def get(self, tg):
        return self.names.get(str(tg), "")


class Clock:
    def __init__(self, t=1_700_000_000.0):
        self.t = t

    def __call__(self):
        return self.t


def make_bot(clock=None, names=None, **overrides):
    sender = FakeSender()
    clock = clock or Clock()
    bot = tb.TalkerBot(make_cfg(**overrides), sender, FakeNames(names or {}), clock=clock)
    return bot, sender, clock


class ParseEventTest(unittest.TestCase):
    def test_dashboard_format(self):
        ev = tb.parse_event("/server/statethr/1",
                            '{"time":"18:09:43","talk":"start","call":"DK0GH-HS","tg":"37574"}')
        self.assertEqual((ev.call, ev.tg, ev.active), ("DK0GH-HS", "37574", True))
        ev = tb.parse_event("t", '{"talk":"stop","call":"DK0GH-HS","tg":"37574"}')
        self.assertFalse(ev.active)

    def test_jayreflector_format(self):
        ev = tb.parse_event("svxreflector/trunk/nc1/talker",
                            '{"tg":26298,"callsign":"DJ1JAY-P50","active":true,"timestamp":1}')
        self.assertEqual((ev.call, ev.tg, ev.active), ("DJ1JAY-P50", "26298", True))
        ev = tb.parse_event("t", '{"tg":26298,"callsign":"DJ1JAY-P50","active":false,"timestamp":1}')
        self.assertFalse(ev.active)

    def test_svx2mqtt_format(self):
        ev = tb.parse_event("svxlink/talker",
                            '{"time":"1","talker":"1","TG":"26298","Call":"DJ1JAY-P50","tx":"0","rx":"1"}')
        self.assertEqual((ev.call, ev.tg, ev.active), ("DJ1JAY-P50", "26298", True))
        self.assertIsNone(tb.parse_event("t", '{"talker":"0","TG":"N0TG","Call":"N0Call"}'))

    def test_garbage(self):
        self.assertIsNone(tb.parse_event("t", "42"))
        self.assertIsNone(tb.parse_event("t", "not json"))
        self.assertIsNone(tb.parse_event("t", '{"foo":"bar"}'))
        self.assertIsNone(tb.parse_event("t", '{"talk":"start","call":"","tg":"1"}'))
        self.assertIsNone(tb.parse_event("t", '{"talk":"pause","call":"X","tg":"1"}'))


class MatcherTest(unittest.TestCase):
    def test_empty_matches_all(self):
        self.assertTrue(tb.Matcher("").matches("anything"))

    def test_tgs(self):
        m = tb.Matcher("26298, 262*, 2620-2629")
        for tg in ("26298", "26200", "2625"):
            self.assertTrue(m.matches(tg), tg)
        for tg in ("1", "2630", "37574"):
            self.assertFalse(m.matches(tg), tg)

    def test_calls(self):
        m = tb.Matcher("dj1jay*, DB0?")
        self.assertTrue(m.matches("DJ1JAY-P50"))
        self.assertTrue(m.matches("DB0X"))
        self.assertFalse(m.matches("DB0ASE"))
        self.assertFalse(m.matches("DL1ABC"))


class TgdbTest(unittest.TestCase):
    def test_php_array(self):
        names = tb.parse_tgdb("<?php return array('26298' => 'Thüringen', \"262\" => \"Deutschland\");")
        self.assertEqual(names, {"26298": "Thüringen", "262": "Deutschland"})

    def test_json_forms(self):
        want = {"26298": "Thüringen", "262": "Deutschland"}
        self.assertEqual(tb.parse_tgdb('{"26298":"Thüringen","262":"Deutschland"}'), want)
        self.assertEqual(tb.parse_tgdb('[{"tg":26298,"name":"Thüringen"},{"tg":"262","name":"Deutschland"}]'), want)
        self.assertEqual(tb.parse_tgdb('[[26298,"Thüringen"],["262","Deutschland"]]'), want)
        self.assertEqual(tb.parse_tgdb('{"tgs":{"26298":{"name":"Thüringen"},"262":{"name":"Deutschland"}}}'), want)
        self.assertEqual(tb.parse_tgdb('{"status":"ok","data":[{"id":26298,"label":"Thüringen"},{"id":262,"label":"Deutschland"}]}'), want)
        self.assertEqual(tb.parse_tgdb("[]"), {})

    def test_lines(self):
        names = tb.parse_tgdb("# kommentar\n26298,Thüringen\n262;Deutschland\n1 Welt weit\n\n")
        self.assertEqual(names, {"26298": "Thüringen", "262": "Deutschland", "1": "Welt weit"})


class TgNamesTest(unittest.TestCase):
    def test_file_source_cache_and_retry(self):
        with tempfile.TemporaryDirectory() as d:
            src = os.path.join(d, "tgdb.txt")
            cache = os.path.join(d, "state", "tgnames.csv")
            with open(src, "w", encoding="utf-8") as f:
                f.write("26298,Thüringen\n")
            names = tb.TgNames(src, refresh=3600, cache_file=cache, retry=300)
            self.assertEqual(names.get("26298"), "")           # noch nicht geladen, blockiert nicht
            self.assertTrue(names.load())
            self.assertEqual(names.get("26298"), "Thüringen")
            with open(cache, encoding="utf-8") as f:
                self.assertEqual(f.read(), "26298,Thüringen\n")
            # Quelle weg: Fehlschlag, alte Namen bleiben, Retry statt Refresh
            os.remove(src)
            self.assertFalse(names.load())
            self.assertEqual(names.get("26298"), "Thüringen")
            self.assertLess(names._next - __import__("time").monotonic(), 301)
            # Neustart ohne Quelle: Cache wird gelesen
            again = tb.TgNames(src, 3600, cache_file=cache)
            self.assertEqual(len(again), 1)
            self.assertEqual(again._names["26298"], "Thüringen")

    def test_get_does_not_block(self):
        class Slow(tb.TgNames):
            def _fetch(self):
                import time
                time.sleep(2)
                return "1,Welt"
        names = Slow("http://example.invalid/x", 3600)
        t0 = __import__("time").monotonic()
        self.assertEqual(names.get("1"), "")
        self.assertLess(__import__("time").monotonic() - t0, 0.5)
        import time
        time.sleep(2.5)
        self.assertEqual(names.get("1"), "Welt")

    def test_disabled(self):
        names = tb.TgNames("", 3600)
        self.assertEqual(names.get("1"), "")


class DurationTest(unittest.TestCase):
    def test_format(self):
        self.assertEqual(tb.fmt_duration(42), "42 s")
        self.assertEqual(tb.fmt_duration(65), "1:05 min")
        self.assertEqual(tb.fmt_duration(3661), "1:01:01 h")


class BotMessageModeTest(unittest.TestCase):
    def test_start_and_stop(self):
        bot, sender, clock = make_bot(names={"26298": "Thüringen"})
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        clock.t += 61
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", False))
        texts = [(j.chat_id, j.text) for j in sender.jobs]
        self.assertEqual(len(texts), 4)
        self.assertEqual(texts[0][0], "-100123")
        self.assertEqual(texts[1][0], "42")
        self.assertRegex(texts[0][1], r"^\d\d:\d\d:\d\d DJ1JAY-P50 spricht TG26298 \(Thüringen\)$")
        self.assertRegex(texts[2][1], r"^\d\d:\d\d:\d\d DJ1JAY-P50 Talk end$")
        self.assertEqual(bot.active, {})

    def test_duplicate_start_and_stop_without_start(self):
        bot, sender, _ = make_bot()
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        self.assertEqual(len(sender.jobs), 2)
        bot.on_event(tb.TalkEvent("DL1XYZ", "26298", False))
        self.assertEqual(len(sender.jobs), 2)

    def test_tg_change_without_stop(self):
        bot, sender, _ = make_bot()
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "262", True))
        kinds = [j.text.split(" ", 2)[2] for j in sender.jobs if j.chat_id == "42"]
        self.assertEqual(kinds, ["spricht TG26298", "Talk end", "spricht TG262"])

    def test_filters(self):
        bot, sender, _ = make_bot(filter__tgs="26298", filter__calls="DJ1JAY*")
        bot.on_event(tb.TalkEvent("DL1XYZ", "26298", True))
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "262", True))
        self.assertEqual(sender.jobs, [])
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        self.assertEqual(len(sender.jobs), 2)

    def test_stale_cleanup(self):
        bot, sender, clock = make_bot(format__stale_minutes="10")
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        clock.t += 9 * 60
        bot.tick()
        self.assertIn("DJ1JAY-P50", bot.active)
        clock.t += 2 * 60
        bot.tick()
        self.assertEqual(bot.active, {})
        self.assertEqual(len(sender.jobs), 2)      # kein "Talk end" für vergessene Talker

    def test_status_text(self):
        bot, sender, clock = make_bot(names={"26298": "Thüringen"})
        self.assertIn("niemand", bot.status_text())
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        bot.on_clients("17")
        clock.t += 5
        txt = bot.status_text()
        self.assertIn("DJ1JAY-P50 TG26298 (Thüringen), 5 s", txt)
        self.assertIn("Verbundene Clients: 17", txt)


class BotEditModeTest(unittest.TestCase):
    def test_edit_with_duration(self):
        bot, sender, clock = make_bot(format__stop_mode="edit", filter__min_duration="3")
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        self.assertFalse(sender.jobs[0].mergeable)
        clock.t += 65
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", False))
        edits = [j for j in sender.jobs if j.kind == "edit"]
        self.assertEqual(len(edits), 2)
        self.assertEqual(edits[0].ref["message_id"], 1)        # von der Start-Nachricht
        self.assertRegex(edits[0].text, r"DJ1JAY-P50 sprach TG26298, 1:05 min$")

    def test_kerchunk_deleted(self):
        bot, sender, clock = make_bot(format__stop_mode="edit", filter__min_duration="3")
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        clock.t += 1
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", False))
        self.assertEqual([j.kind for j in sender.jobs], ["send", "send", "delete", "delete"])


class BotSummaryModeTest(unittest.TestCase):
    def test_summary_only_at_end(self):
        bot, sender, clock = make_bot(format__stop_mode="summary", filter__min_duration="3")
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        self.assertEqual(sender.jobs, [])
        clock.t += 2
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", False))
        self.assertEqual(sender.jobs, [])                       # zu kurz
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        clock.t += 30
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", False))
        self.assertEqual(len(sender.jobs), 2)
        self.assertRegex(sender.jobs[0].text, r"sprach TG26298, 30 s$")

    def test_none_mode(self):
        bot, sender, clock = make_bot(format__stop_mode="none")
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", False))
        self.assertEqual(len(sender.jobs), 2)

    def test_bad_mode(self):
        with self.assertRaises(ValueError):
            make_bot(format__stop_mode="bogus")


class FakeTelegram:
    def __init__(self):
        self.calls = []
        self.fail_once = {}

    def send(self, chat_id, text):
        self.calls.append(("send", chat_id, text))
        if self.fail_once.pop("send", None):
            raise tb.TelegramError("Too Many Requests", 429, retry_after=0)
        return len(self.calls)

    def edit(self, chat_id, message_id, text):
        self.calls.append(("edit", chat_id, message_id, text))

    def delete(self, chat_id, message_id):
        self.calls.append(("delete", chat_id, message_id))


class SenderTest(unittest.TestCase):
    def run_sender(self, tg, jobs, **kw):
        s = tb.Sender(tg, group_interval=kw.pop("group_interval", 0), private_interval=0, **kw)
        for j in jobs:
            s.put(j)
        s.stop()
        s.run()
        return s

    def test_merge_and_order(self):
        tg = FakeTelegram()
        ref = {}
        self.run_sender(tg, [
            tb.Job("send", "1", "a"),
            tb.Job("send", "1", "b"),
            tb.Job("send", "2", "c"),
            tb.Job("send", "1", "d"),
            tb.Job("send", "1", "e", ref, mergeable=False),
            tb.Job("edit", "1", "e2", ref),
        ])
        self.assertEqual(tg.calls, [
            ("send", "1", "a\nb\nd"),
            ("send", "2", "c"),
            ("send", "1", "e"),
            ("edit", "1", 3, "e2"),
        ])

    def test_group_pacing_bundles_lines(self):
        """Gruppe: in 0,3 s Abstand kommen 6 Zeilen; bei 0,5 s Intervall
        gehen sie in wenigen Nachrichten raus, keine geht verloren."""
        tg = FakeTelegram()
        s = tb.Sender(tg, group_interval=0.5, private_interval=0)
        s.start()
        for i in range(6):
            s.put(tb.Job("send", "-100", f"z{i}"))
            time.sleep(0.1)
        s.stop()
        s.join(timeout=5)
        sent = [c for c in tg.calls if c[1] == "-100"]
        self.assertLessEqual(len(sent), 3, sent)
        self.assertEqual("\n".join(c[2] for c in sent).split("\n"), [f"z{i}" for i in range(6)])

    def test_429_pauses_only_that_chat_and_keeps_lines(self):
        tg = FakeTelegram()
        tg.fail_once["send"] = True                  # erste Sendung: 429, retry_after 0 -> 1 s Pause
        t0 = time.monotonic()
        self.run_sender(tg, [tb.Job("send", "-100", "a"), tb.Job("send", "-100", "b"), tb.Job("send", "7", "c")])
        self.assertGreaterEqual(time.monotonic() - t0, 1.0)
        self.assertEqual(tg.calls, [("send", "-100", "a\nb"), ("send", "7", "c"), ("send", "-100", "a\nb")])

    def test_transient_error_gives_up_after_four(self):
        tg = FakeTelegram()
        def send(chat_id, text):
            tg.calls.append(("send", chat_id, text))
            raise tb.TelegramError("kaputt", 500)
        tg.send = send
        s = tb.Sender(tg, group_interval=0, private_interval=0)
        job = tb.Job("send", "1", "x")
        pauses = [s._execute(job) for _ in range(4)]
        self.assertEqual(pauses, [2.0, 4.0, 6.0, None])
        self.assertEqual(len(tg.calls), 4)

    def test_interval_by_chat_type(self):
        s = tb.Sender(FakeTelegram(), group_interval=3, private_interval=1.1)
        self.assertEqual(s.interval("-1002114805218"), 3)
        self.assertEqual(s.interval("4592315"), 1.1)


class ChatListTest(unittest.TestCase):
    def test_static_only(self):
        chats = tb.ChatList("1, 2", "", auto=False)
        self.assertEqual(chats.all(), ["1", "2"])
        self.assertFalse(chats.add("3"))
        self.assertEqual(chats.all(), ["1", "2"])

    def test_learn_and_persist(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "sub", "chats.json")
            chats = tb.ChatList("1", path)
            self.assertTrue(chats.add("-100555", "Testgruppe"))
            self.assertFalse(chats.add("-100555", "Testgruppe"))     # schon bekannt
            self.assertFalse(chats.add("1"))                          # fest, nicht lernen
            self.assertEqual(chats.all(), ["1", "-100555"])
            with open(path) as f:
                self.assertEqual(json.load(f), {"chats": {"-100555": "Testgruppe"}, "muted": []})
            again = tb.ChatList("1", path)
            self.assertIn("-100555", again)
            self.assertTrue(again.remove("-100555"))
            self.assertFalse(again.remove("-100555"))
            self.assertTrue(again.remove("1"))                       # fest: wird stumm
            self.assertEqual(again.all(), [])
            with open(path) as f:
                self.assertEqual(json.load(f), {"chats": {}, "muted": ["1"]})
            third = tb.ChatList("1", path)                           # stumm überlebt Neustart
            self.assertEqual(third.all(), [])
            self.assertTrue(third.add("1"))
            self.assertEqual(third.all(), ["1"])

    def test_old_format_file(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "chats.json")
            with open(path, "w") as f:
                json.dump({"-100555": "Alt"}, f)
            chats = tb.ChatList("", path)
            self.assertEqual(chats.all(), ["-100555"])


class CommandsTest(unittest.TestCase):
    def test_id_and_status(self):
        bot, sender, _ = make_bot()
        cmds = tb.Commands(None, bot, sender)
        cmds.handle({"text": "/id", "chat": {"id": 999}})
        self.assertIn("Chat-ID: 999", sender.jobs[-1].text)
        self.assertIn("nicht", sender.jobs[-1].text)
        cmds.handle({"text": "/status@FMFunkNetzHeard_bot", "chat": {"id": 999}})
        self.assertIn("nicht aktiv", sender.jobs[-1].text)
        cmds.handle({"text": "/status", "chat": {"id": 42}})
        self.assertIn("niemand", sender.jobs[-1].text)
        n = len(sender.jobs)
        cmds.handle({"text": "hallo", "chat": {"id": 42}})
        cmds.handle({"text": "/unbekannt", "chat": {"id": 42}})
        self.assertEqual(len(sender.jobs), n)

    def test_an_aus(self):
        bot, sender, _ = make_bot()
        cmds = tb.Commands(None, bot, sender)
        cmds.handle({"text": "/an", "chat": {"id": -100777, "title": "OV-Runde"}})
        self.assertIn("Ab jetzt", sender.jobs[-1].text)
        self.assertEqual(bot.chat_ids, ["-100123", "42", "-100777"])
        cmds.handle({"text": "/start", "chat": {"id": -100777}})
        self.assertIn("schon", sender.jobs[-1].text)
        bot.on_event(tb.TalkEvent("DJ1JAY-P50", "26298", True))
        self.assertEqual([j.chat_id for j in sender.jobs[-3:]], ["-100123", "42", "-100777"])
        cmds.handle({"text": "/aus", "chat": {"id": -100777}})
        self.assertIn("nichts mehr", sender.jobs[-1].text)
        self.assertNotIn("-100777", bot.chat_ids)
        cmds.handle({"text": "/aus", "chat": {"id": 42}})            # fester Chat: stumm
        self.assertIn("nichts mehr", sender.jobs[-1].text)
        self.assertNotIn("42", bot.chat_ids)
        cmds.handle({"text": "/aus", "chat": {"id": 42}})
        self.assertIn("gar nicht aktiv", sender.jobs[-1].text)
        cmds.handle({"text": "/an", "chat": {"id": 42}})
        self.assertIn("Ab jetzt", sender.jobs[-1].text)
        self.assertEqual(bot.chat_ids, ["-100123", "42"])

    def test_an_without_auto(self):
        bot, sender, _ = make_bot(telegram__auto_chats="no")
        cmds = tb.Commands(None, bot, sender)
        cmds.handle({"text": "/an", "chat": {"id": 5}})
        self.assertIn("Trage diese Chat-ID", sender.jobs[-1].text)
        self.assertNotIn("5", bot.chat_ids)

    def test_membership(self):
        bot, sender, _ = make_bot()
        cmds = tb.Commands(None, bot, sender)
        cmds.handle_membership({"chat": {"id": -100888, "title": "FM-Funknetz"},
                                "new_chat_member": {"status": "member"}})
        self.assertIn("-100888", bot.chat_ids)
        self.assertIn("Hallo", sender.jobs[-1].text)
        cmds.handle_membership({"chat": {"id": -100888}, "new_chat_member": {"status": "administrator"}})
        self.assertEqual(len(sender.jobs), 1)                         # keine zweite Begrüßung
        cmds.handle_membership({"chat": {"id": -100888}, "new_chat_member": {"status": "kicked"}})
        self.assertNotIn("-100888", bot.chat_ids)


class UnreachableTest(unittest.TestCase):
    def test_kicked_chat_removed(self):
        bot, _, _ = make_bot()
        bot.chats.add("-100999", "Weg")
        removed = []
        tg = FakeTelegram()
        s = tb.Sender(tg, on_unreachable=lambda c: removed.append(c))
        s.on_unreachable = bot.chats.remove

        def send(chat_id, text):
            raise tb.TelegramError("Forbidden: bot was kicked from the supergroup chat", 403)
        tg.send = send
        s._execute(tb.Job("send", "-100999", "x"))
        self.assertNotIn("-100999", bot.chat_ids)
        s._execute(tb.Job("send", "42", "x"))                          # fest: wird stumm, bleibt bekannt
        self.assertNotIn("42", bot.chat_ids)
        self.assertTrue(bot.chats.known("42"))
        self.assertTrue(bot.chats.add("42"))                            # /an oder erneutes Hinzufügen
        self.assertIn("42", bot.chat_ids)


if __name__ == "__main__":
    unittest.main()

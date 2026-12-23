"""Findings of the three reviews of 1.6.0: who gets a message, who must not, and what is said about it."""
from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import io
import json
import os
import re
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from _helpers import SKILL, FakeApi, PrivateChat, TempHome, no_sleep, story, user, view
from test_review_fixes import FakeSendApi, add_rule, base_db, queue, rule_args, write_cfg

import daemon
import stories as cli
from tgstories import collector, config, db, doctor, notify, rules, sender, tables, tg

HOUR, DAY = 3600, 86400
REPO = SKILL.parent.parent


def rule(cfg, action, rid=None, **kw) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rules.cli(cfg, rule_args(action, rid, **kw))
    return out.getvalue()


def spec_of(**over) -> dict:
    return {"name": "t", "stories": {"mode": "ids", "ids": [100]}, "audience": {"mode": "all"},
            "action": {"type": "dm", "text": "Hi"}, **over}


def digest_of(con, rid):
    return con.execute("SELECT digest FROM rules WHERE id=?", (rid,)).fetchone()[0]


def seen(con, uid, age, reaction=None, sid=100):
    row = {"peer_id": 1, "story_id": sid, "user_id": uid, "viewed_at": db.now() - age, "reaction": reaction}
    db.upsert_view(con, row)
    return row


def send(con, cfg, client, **kw):
    con.execute("UPDATE deliveries SET due_at=0 WHERE status='queued'")
    asyncio.run(sender.Sender(FakeSendApi(client), con, cfg, **kw).run_once())


def states(con) -> dict:
    return {(r[0], r[1]): (r[2], r[3]) for r in con.execute("SELECT rule_id, user_id, status, reason FROM deliveries")}


def named_error(name, text=""):
    return type(name, (Exception,), {})(text)


class ReadingTheChat(unittest.TestCase):
    """1. In a private chat Telethon filters from_user after `limit`: the last message hid all the others."""

    def deliver(self, history, scope="contacts", **auto):
        with TempHome() as home:
            cfg = write_cfg(home, skip_if_owner_wrote_hours=24, **auto)
            con = base_db()
            rid, dg = add_rule(con, cfg, status="active", scope=scope)
            queue(con, rid, digest=dg)
            client = PrivateChat(history)
            send(con, cfg, client)
            return client, states(con)[(rid, 10)]

    def test_a_live_conversation_is_not_interrupted(self):
        client, state = self.deliver([(False, 60), (True, 300), (False, 600)])   # they answered last
        self.assertEqual((client.sent, state), ([], ("skipped", "owner_wrote_recently")))

    def test_someone_who_wrote_and_was_answered_has_a_dialog(self):
        client, state = self.deliver([(True, 3 * DAY), (False, 4 * DAY)], scope="dialog")   # the owner wrote last
        self.assertEqual((client.sent, state[0]), ([(10, "Hi")], "sent"))

    def test_their_message_is_found_behind_many_of_the_owner(self):
        client, state = self.deliver([(True, 3 * DAY + i) for i in range(150)] + [(False, 9 * DAY)], scope="dialog")
        self.assertEqual(state[0], "sent")

    def test_joined_telegram_is_not_a_message_from_them(self):
        client, state = self.deliver([(True, 3 * DAY), (False, 4 * DAY, "MessageActionContactSignUp")], scope="dialog")
        self.assertEqual((client.sent, state), ([], ("skipped", "scope_dialog")))

    def test_no_clear_answer_sends_nothing(self):
        client, state = self.deliver([(False, 60)] * (sender.HISTORY + 5))       # the owner's word is out of reach
        self.assertEqual((client.sent, state[0]), ([], "skipped"))


class SegmentAtSending(unittest.TestCase):
    """2. The segment is asked again right before the message; none — no message."""

    def queued(self, home):
        cfg, con = write_cfg(home), base_db()
        with contextlib.redirect_stdout(io.StringIO()):
            rules.segment_cli(cfg, SimpleNamespace(action="create", name="vip", kind="static", source=None,
                                                   members=["@ann"]))
        rid, dg = add_rule(con, cfg, status="active", audience={"mode": "segment", "segment": "vip"})
        rules.Engine(con, cfg).on_event("view", seen(con, 10, 60))
        self.assertEqual(states(con)[(rid, 10)][0], "queued")
        return cfg, con, rid

    def segment(self, cfg, action, *members, kind="static"):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rules.segment_cli(cfg, SimpleNamespace(action=action, name="vip", kind=kind, source=None,
                                                   members=list(members)))
        return out.getvalue()

    def test_a_member_still_gets_it(self):
        with TempHome() as home:
            cfg, con, _ = self.queued(home)
            client = PrivateChat()
            send(con, cfg, client)
            self.assertEqual(client.sent, [(10, "Hi")])

    def test_removed_after_the_view(self):
        with TempHome() as home:
            cfg, con, rid = self.queued(home)
            self.segment(cfg, "remove", "@ann")
            client = PrivateChat()
            send(con, cfg, client)
            self.assertEqual((client.sent, states(con)[(rid, 10)]), ([], ("skipped", "not_in_segment")))

    def test_deleted_and_made_again_with_other_people(self):
        with TempHome() as home:
            cfg, con, rid = self.queued(home)
            self.assertIn("paused, 1 queued message(s) cancelled", self.segment(cfg, "delete"))
            self.segment(cfg, "create", "@ann", "@bob")
            client = PrivateChat()
            send(con, cfg, client)
            rules.Engine(con, cfg).on_event("view", seen(con, 11, 30))      # the new people were never confirmed
            self.assertEqual(client.sent, [])
            self.assertNotIn((rid, 11), states(con))
            self.assertIn("'vip' was deleted", rule(cfg, "show", rid))

    def test_a_vanished_chat_segment_does_not_switch_the_check_off(self):
        with TempHome() as home:
            cfg, con, rid = self.queued(home)
            con.execute("UPDATE segments SET kind='chat', source='@group'")
            con.execute("DELETE FROM segments")
            client = PrivateChat()
            send(con, cfg, client)
            self.assertEqual((client.sent, states(con)[(rid, 10)]), ([], ("skipped", "not_in_segment")))


class AnotherAccount(unittest.TestCase):
    """3. No command moves the database, its rules and its queue to another account."""

    def test_every_way_in_refuses_and_changes_nothing(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            closed = []

            class Client:
                async def get_me(self):
                    return SimpleNamespace(id=2, first_name="Other", last_name=None, username="other", premium=True)

                async def disconnect(self):
                    closed.append(1)

            async def connect(_cfg):
                return Client()

            api = FakeApi({200: (story(200, db.now() - 60), [])}, [])
            with mock.patch.object(tg, "connect", connect), mock.patch.object(tg, "Api", lambda c: api):
                for way in (lambda: collector.run_once(cfg), lambda: collector.run_backfill(cfg),
                            lambda: collector.run_refresh(cfg, general=False, story=100)):
                    with self.assertRaises(SystemExit) as stop, contextlib.redirect_stdout(io.StringIO()):
                        asyncio.run(way())
                    self.assertIn("belongs to account 1", str(stop.exception))
                err = io.StringIO()
                with contextlib.redirect_stderr(err):          # a table is shown from the stored data, with a note
                    self.assertFalse(cli.freshen(cfg))
            self.assertIn("belongs to account 1", err.getvalue())
            self.assertEqual((db.owner_id(con), len(closed), api.calls), (1, 4, []))
            self.assertIsNone(con.execute("SELECT 1 FROM peers WHERE peer_id=2").fetchone())


class ConfirmedAgain(unittest.TestCase):
    """4. A cancelled or skipped person is open again after a new yes; one who was written to never is."""

    def setUp(self):
        self.home = TempHome()
        self.cfg = write_cfg(self.home.__enter__())
        self.con = base_db()
        for uid in (10, 11):
            seen(self.con, uid, 600)
        self.rid, self.dg = add_rule(self.con, self.cfg, **spec_of(include_seen=True))

    def tearDown(self):
        self.con.close()
        self.home.__exit__(None, None, None)

    def activate(self):
        return rule(self.cfg, "activate", self.rid, confirm=digest_of(self.con, self.rid))

    def count(self, status="queued"):
        return self.con.execute("SELECT COUNT(*) FROM deliveries WHERE status=?", (status,)).fetchone()[0]

    def test_a_corrected_text_reaches_the_people_the_preview_promised(self):
        self.assertIn("2 message(s) queued", self.activate())
        rule(self.cfg, "update", self.rid, json=json.dumps(spec_of(include_seen=True, action={"type": "dm",
                                                                                             "text": "Hello"})))
        self.assertIn("would send to 2", rule(self.cfg, "preview", self.rid))
        self.assertIn("2 message(s) queued", self.activate())
        client = PrivateChat()
        send(self.con, self.cfg, client)
        self.assertEqual(sorted(client.sent), [(10, "Hello"), (11, "Hello")])

    def test_pause_and_stop_do_not_burn_anyone(self):
        self.activate()
        rule(self.cfg, "pause", self.rid)
        self.activate()
        self.assertEqual(self.count(), 2)
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_switch(SimpleNamespace(cmd="stop"), self.cfg)
        self.assertEqual(self.count("skipped"), 2)
        rule(self.cfg, "pause", self.rid)
        self.assertIn("stories.py start", rule(self.cfg, "preview", self.rid))
        with self.assertRaises(SystemExit) as no:              # not "ACTIVE, 2 queued" that die a minute later
            self.activate()
        self.assertIn("stories.py start", str(no.exception))
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_switch(SimpleNamespace(cmd="start"), self.cfg)
        self.assertIn("2 message(s) queued", self.activate())

    def test_a_guard_lifted_later(self):
        stranger = user(12, "Cid", None, "cid")
        db.upsert_person(self.con, tg.user_row(stranger))
        rule(self.cfg, "update", self.rid, json=json.dumps(spec_of()))
        self.activate()
        rules.Engine(self.con, self.cfg).on_event("view", seen(self.con, 12, 0))
        self.assertEqual(states(self.con)[(self.rid, 12)], ("skipped", "scope_contacts"))
        rule(self.cfg, "update", self.rid, json=json.dumps(spec_of(scope="all", include_seen=True)))
        self.activate()
        self.assertEqual(states(self.con)[(self.rid, 12)][0], "queued")

    def test_whoever_was_or_may_have_been_written_to_stays_closed(self):
        self.activate()
        for uid, status, reason in ((10, "sent", None), (11, "failed", "uncertain: TimeoutError")):
            self.con.execute("UPDATE deliveries SET status=?, reason=? WHERE user_id=?", (status, reason, uid))
        seen(self.con, 12, 60)
        db.upsert_person(self.con, tg.user_row(user(12, "Cid", contact=True)))
        self.con.execute("INSERT INTO deliveries(rule_id,user_id,status) VALUES(?,12,'sending')", (self.rid,))
        before = states(self.con)
        rule(self.cfg, "pause", self.rid)
        preview = rule(self.cfg, "preview", self.rid)
        self.assertIn("would send to 0", preview)
        self.assertIn("already_handled 3", preview)
        self.assertNotIn("queued", self.activate())
        self.assertEqual(states(self.con), before)

    def test_a_crash_halfway_leaves_the_rule_inactive_and_the_command_repeatable(self):
        real, calls = rules.add_delivery, []

        def crash_on_the_second(*args, **kw):
            calls.append(1)
            if len(calls) == 2:
                raise KeyboardInterrupt
            return real(*args, **kw)

        with mock.patch.object(rules, "add_delivery", crash_on_the_second), self.assertRaises(KeyboardInterrupt):
            self.activate()
        self.assertEqual(self.con.execute("SELECT status FROM rules").fetchone()[0], "shadow")
        self.assertEqual(states(self.con), {})
        self.assertIn("2 message(s) queued", self.activate())


class Blocking(unittest.TestCase):
    """5. StoryView.blocked and blocked_my_stories_from are what the OWNER did; a refusal tells about the other side."""

    def test_the_owner_blocking_someone_pauses_nothing(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            rid, dg = add_rule(con, cfg, status="active")
            con.execute("INSERT INTO deliveries(rule_id,user_id,status,sent_at) VALUES(?,10,'sent',?)",
                        (rid, db.now() - DAY))
            api = FakeApi({100: (story(100, db.now() - HOUR), [view(11, db.now() - 60, blocked=True),
                                                               view(10, db.now() - 90, hidden=True)])}, [])
            asyncio.run(collector.sync(api, con, cfg, 1))
            self.assertEqual(con.execute("SELECT status FROM rules").fetchone()[0], "active")
            self.assertEqual(states(con)[(rid, 11)], ("skipped", "you_blocked_them"))

    def test_a_recipient_who_blocked_the_owner_pauses_the_rule_once(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            for uid in (10, 11):
                seen(con, uid, 60)
            rid, dg = add_rule(con, cfg, **spec_of(include_seen=True))
            rule(cfg, "activate", rid, confirm=dg)
            told = []

            async def alert(md):
                told.append(md)
                return True

            class Refusing(PrivateChat):
                async def send_message(self, peer, text, **kw):
                    if peer.user_id == 10:
                        raise named_error("UserIsBlockedError", "USER_IS_BLOCKED")
                    return await super().send_message(peer, text, **kw)

            client = Refusing()
            con.execute("UPDATE deliveries SET due_at=user_id-20")       # 10 first
            asyncio.run(sender.Sender(FakeSendApi(client), con, cfg, notify=alert).run_once())
            self.assertEqual(con.execute("SELECT status FROM rules").fetchone()[0], "paused")
            self.assertEqual((client.sent, len(told)), ([], 1))
            self.assertIn("Ann (id 10) has blocked you", told[0])
            rule(cfg, "activate", rid, confirm=dg)                       # the owner says: go on without them
            send(con, cfg, client)
            self.assertEqual(client.sent, [(11, "Hi")])


class ProtectionLists(unittest.TestCase):
    """6. never_message / only_when_named hold for links and after a change of the username, and say what they miss."""

    def reason(self, home, con, **auto):
        cfg = write_cfg(home, **auto)
        return rules.precheck(con, cfg, rules.normalize(spec_of(), cfg), 10)

    def test_links(self):
        with TempHome() as home:
            con = base_db()
            for ref in ("https://t.me/ann", "t.me/Ann", "http://telegram.me/ann/", "https://t.me/ann?text=hi", "ann"):
                self.assertEqual(self.reason(home, con, never_message=[ref]), "never_message", ref)
            self.assertEqual(self.reason(home, con, only_when_named=["https://t.me/ann"]), "only_when_named")
            self.assertIsNone(self.reason(home, con, never_message=["https://t.me/bob"]))

    def test_a_changed_username(self):
        with TempHome() as home:
            con = base_db()
            db.upsert_person(con, tg.user_row(user(10, "Ann", None, "ann_new", contact=True)))
            self.assertEqual(self.reason(home, con, never_message=["@Ann"]), "never_message")
            self.assertEqual(self.reason(home, con, only_when_named=["@ann"]), "only_when_named")

    def test_entries_that_protect_nobody_are_named(self):
        with TempHome() as home:
            con = base_db()
            cfg = write_cfg(home, never_message=["@ann", "@anm", 10, 79990000000], only_when_named=["@bob", "@wfie"])
            want = ["never_message: @anm", "never_message: 79990000000", "only_when_named: @wfie"]
            self.assertEqual(rules.unmatched_entries(cfg, con), want)
            rid, _ = add_rule(con, cfg)
            preview = rule(cfg, "preview", rid)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                doctor.run(cfg, online=False)
            for text in (preview, out.getvalue()):
                self.assertIn(", ".join(want), text)


class StrictSettings(unittest.TestCase):
    """7. A wrong type never switches anything on, and one bad rule does not stop the others."""

    BAD_CONFIG = {"enabled": ["false", "0", 1, None], "delay_s": [[60], [1, 2, 3], ["60", "90"], 60],
                  "cooldown_days": ["7", True, -1], "max_event_age_h": ["24"], "caps": [{"contacts": "40"}, {"al": 5}, 5],
                  "quiet_hours": [["22:00"], ["22", "9"], ["22:00", "24:00"]], "never_message": ["@ann", [True]],
                  "default_scope": ["everyone"], "never_mesage": [["@ann"]]}

    def test_a_wrong_setting_sends_nothing_keeps_the_queue_and_names_itself(self):
        for key, values in self.BAD_CONFIG.items():
            for value in values:
                with self.subTest(key=key, value=value), TempHome() as home:
                    cfg, con = write_cfg(home), base_db()
                    rid, dg = add_rule(con, cfg, status="active")
                    queue(con, rid, digest=dg)
                    bad, client, told = write_cfg(home, **{key: value}), PrivateChat(), []

                    async def alert(md):
                        told.append(md)
                        return True

                    for _ in range(2):
                        send(con, bad, client, notify=alert)
                    self.assertEqual((client.sent, states(con)[(rid, 10)][0]), ([], "queued"))
                    self.assertEqual(len(told), 1)              # told once, not every round
                    self.assertIn(f"autoresponder.{key}", told[0])
                    self.assertIn(f"autoresponder.{key}", doctor.status_text(con, bad))
                    other, _ = add_rule(con, cfg)
                    with self.assertRaises(SystemExit) as no:
                        rule(bad, "activate", other, confirm=digest_of(con, other))
                    self.assertIn(f"autoresponder.{key}", str(no.exception))
                    send(con, write_cfg(home), client)          # fixed in the file: the same message goes
                    self.assertEqual(client.sent, [(10, "Hi")])

    def test_every_documented_setting_is_valid(self):
        with TempHome() as home:
            self.assertEqual(config.load_config()["config_errors"], [])
            example = (SKILL / "examples" / "config.example.json").read_text(encoding="utf-8")
            (home / "telegram-stories.json").write_text(example, encoding="utf-8")
            self.assertEqual(config.load_config()["config_errors"], [])
            self.assertEqual({k for k in json.loads(example)["autoresponder"] if not k.startswith("_")},
                             set(config.DEFAULTS["autoresponder"]))
            cfg = write_cfg(home, enabled=False, quiet_hours=None, never_message=None, _why="a comment")
            self.assertEqual(cfg["config_errors"], [])

    def test_a_wrong_spec_is_refused_with_the_path(self):
        bad = [({"delay_s": [60]}, "delay_s"), ({"delay_s": ["60", "90"]}, "delay_s"),
               ({"limits": {"per_day": "20 per day"}}, "limits.per_day"), ({"limits": {"per_day": 0}}, "limits.per_day"),
               ({"limits": {"per_hour": 3}}, "limits.per_hour"), ({"limits": 20}, "limits"),
               ({"valid_until": "31.01.2027"}, "valid_until"), ({"valid_until": "2027-02-30"}, "valid_until"),
               ({"valid_till": "2027-01-31"}, "valid_till"), ({"include_seen": "false"}, "include_seen"),
               ({"audience": {"mode": "status", "status": "core"}}, "audience.status"),
               ({"audience": {"mode": "status", "status": ["fans"]}}, "audience.status"),
               ({"audience": {"mode": "users", "users": "@ann"}}, "audience.users"),
               ({"audience": {"mode": "all", "users": ["@ann"]}}, "audience.users"), ({"audience": "all"}, "audience"),
               ({"stories": {"mode": "ids", "ids": 100}}, "stories.ids"),
               ({"action": {"type": "notify", "text": "Hi"}}, "action.text"),
               ({"action": {"type": "dm", "variants": "Hi"}}, "action.variants")]
        for over, path in bad:
            with self.subTest(over=over), self.assertRaises(SystemExit) as no:
                rules.normalize(spec_of(**over), {})
            self.assertIn(path, str(no.exception))

    def test_a_heart_typed_on_a_phone(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            sp = spec_of(trigger="reaction", audience={"mode": "reacted", "reactions": ["❤\ufe0f"]})
            self.assertEqual(rules.normalize(sp, cfg)["audience"]["reactions"], ["❤"])
            rid, _ = add_rule(con, cfg, status="active", **sp)
            con.execute("UPDATE rules SET spec=replace(spec,'❤','❤\ufe0f')")          # saved by an older version
            rules.Engine(con, cfg).on_event("view", seen(con, 10, 5, "❤"))
            self.assertEqual(states(con)[(rid, 10)][0], "queued")

    def test_a_rule_broken_in_the_database_stops_only_itself(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            broken, _ = add_rule(con, cfg, status="active")
            good, _ = add_rule(con, cfg, status="active")
            con.execute("UPDATE rules SET spec=json_set(spec,'$.delay_s',json('[60]')) WHERE id=?", (broken,))
            with self.assertLogs("telegram-stories", "WARNING"):
                rules.Engine(con, cfg).on_event("view", seen(con, 10, 5))
            self.assertEqual(states(con)[(good, 10)][0], "queued")
            self.assertIn("fix it with `rule update`", rule(cfg, "show", broken))
            with self.assertRaises(SystemExit) as no:
                rule(cfg, "activate", broken, confirm=digest_of(con, broken))
            self.assertIn("delay_s", str(no.exception))

    def test_broken_limits_do_not_hold_the_queue(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            broken, d1 = add_rule(con, cfg, status="active")
            good, d2 = add_rule(con, cfg, status="active")
            con.execute("UPDATE rules SET spec=json_set(spec,'$.limits.per_day','20 per day') WHERE id=?", (broken,))
            queue(con, broken, 10, d1)
            queue(con, good, 11, d2)
            client = PrivateChat()
            send(con, cfg, client)
            self.assertEqual(client.sent, [(11, "Hi")])
            self.assertEqual(con.execute("SELECT status FROM rules WHERE id=?", (broken,)).fetchone()[0], "paused")


class LateQueue(unittest.TestCase):
    """8. After a downtime an old queue is dropped; a night of quiet hours is not a downtime."""

    def outcome(self, now, created, **auto):
        with TempHome() as home:
            cfg, con = write_cfg(home, **auto), base_db()
            rid, dg = add_rule(con, cfg, status="active")
            queue(con, rid, digest=dg)
            con.execute("UPDATE deliveries SET created_at=?", (created,))
            client = PrivateChat()
            with mock.patch.object(db, "now", lambda: now):
                asyncio.run(sender.Sender(FakeSendApi(client), con, cfg).run_once())
            return client.sent, states(con)[(rid, 10)]

    def test_five_days_later(self):
        now = db.now()
        self.assertEqual(self.outcome(now, now - 5 * DAY), ([], ("skipped", "too_old")))
        self.assertEqual(self.outcome(now, now - 5 * DAY, max_event_age_h=0)[1][0], "sent")    # switched off

    def test_a_long_minimum_delay_is_not_a_downtime(self):
        now = db.now()
        self.assertEqual(self.outcome(now, now - 2 * DAY, min_delay_s=2 * DAY)[1][0], "sent")
        self.assertEqual(self.outcome(now, now - 4 * DAY, min_delay_s=2 * DAY)[1], ("skipped", "too_old"))

    def test_the_night_does_not_count(self):
        at = lambda d, h, m=0: int(datetime(2026, 1, d, h, m, tzinfo=timezone.utc).timestamp())  # noqa: E731
        night = {"quiet_hours": ["22:00", "09:00"], "max_event_age_h": 2}
        self.assertEqual(self.outcome(at(2, 9, 5), at(1, 22, 30), **night)[1][0], "sent")
        self.assertEqual(self.outcome(at(2, 11, 30), at(1, 22, 30), **night)[1], ("skipped", "too_old"))

    def test_a_rule_that_waits_long_on_purpose(self):
        now = db.now()
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            rid, dg = add_rule(con, cfg, status="active", delay_s=[2 * DAY, 2 * DAY])
            queue(con, rid, digest=dg)
            con.execute("UPDATE deliveries SET created_at=?", (now - 2 * DAY - 60,))
            client = PrivateChat()
            send(con, cfg, client)
            self.assertEqual(client.sent, [(10, "Hi")])


class Reactions(unittest.TestCase):
    """9. The only date Telegram gives is the view's; a new reaction is dated by when it was found."""

    def setUp(self):
        self.home = TempHome()
        self.cfg = write_cfg(self.home.__enter__())
        self.con, self.now = base_db(), db.now()
        self.rid, _ = add_rule(self.con, self.cfg, status="active", trigger="reaction")
        self.con.execute("UPDATE rules SET activated_at=?", (self.now - 600,))
        self.api = FakeApi({100: (story(100, self.now - 2 * HOUR), [view(10, self.now - HOUR)])}, [])
        self.col = collector.Collector(self.api, self.con, self.cfg, 1, on_view=collector.rules_hook(self.con, self.cfg),
                                       sleep=no_sleep)
        asyncio.run(self.col.fetch_views(100, full=True))

    def tearDown(self):
        self.con.close()
        self.home.__exit__(None, None, None)

    def read(self, *views):
        self.api.stories[100] = (self.api.stories[100][0], list(views))
        asyncio.run(self.col.fetch_views(100, full=True))
        return states(self.con).get((self.rid, 10), (None,))[0]

    def test_viewed_before_the_activation_reacted_after(self):
        self.assertEqual(self.read(view(10, self.now - HOUR, "❤")), "queued")

    def test_an_old_reaction_is_not_new_when_the_viewer_comes_back(self):
        self.con.execute("UPDATE views SET reaction='❤'")
        self.assertIsNone(self.read(view(10, self.now - 5, "❤")))

    def test_a_reaction_of_unknown_age_after_a_downtime(self):
        self.con.execute("UPDATE stories SET list_synced=?, full_synced=?", (self.now - 3 * DAY,) * 2)
        self.assertIsNone(self.read(view(10, self.now - 2 * DAY, "❤")))

    def test_a_new_viewer_does_not_make_an_old_reaction_fresh(self):
        self.con.execute("UPDATE stories SET list_synced=?, full_synced=?", (self.now - 3 * DAY,) * 2)
        views = [view(11, self.now - 60), view(10, self.now - HOUR), view(12, self.now - 2 * DAY, "❤")]
        seen(self.con, 12, 2 * DAY)
        self.api.stories[100] = (self.api.stories[100][0], views)
        asyncio.run(self.col.fetch_views(100))              # stops at the first viewer it knows
        asyncio.run(self.col.fetch_views(100, full=True))
        self.assertNotIn((self.rid, 12), states(self.con))

    def test_reacted_needs_the_reaction_trigger(self):
        for over in ({}, {"trigger": "view"}, {"trigger": "reply"}):
            with self.assertRaises(SystemExit) as no:
                rules.normalize(spec_of(audience={"mode": "reacted"}, **over), self.cfg)
            self.assertIn('"trigger": "reaction"', str(no.exception))
        self.assertTrue(rules.normalize(spec_of(audience={"mode": "reacted"}, trigger="reaction"), self.cfg))


class SeriesInOneGo(unittest.TestCase):
    """10–12. Two stories watched in a row, the history import and a change of the config while the service runs."""

    def test_the_warm_up_works_for_someone_who_watches_both_at_once(self):
        with TempHome() as home:
            cfg = write_cfg(home, delay_s=[120, 360], quiet_hours=["00:00", "23:59"])      # filling is not a message
            con, now = base_db(), db.now()
            mark, _ = add_rule(con, cfg, status="active", action={"type": "segment", "segment": "warm"})
            follow, _ = add_rule(con, cfg, status="active", stories={"mode": "ids", "ids": [101]},
                                 audience={"mode": "segment", "segment": "warm"})
            api = FakeApi({101: (story(101, now - 1800), [view(10, now - 55)]),
                           100: (story(100, now - 1900), [view(10, now - 60)])}, [])
            asyncio.run(collector.sync(api, con, cfg, 1))                                  # one pass finds both
            self.assertEqual(states(con)[(mark, 10)], ("sent", "segment"))
            self.assertEqual(states(con)[(follow, 10)][0], "queued")

    def test_a_shadow_rule_fills_nothing(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            add_rule(con, cfg, action={"type": "segment", "segment": "warm"})
            rules.Engine(con, cfg).on_event("view", seen(con, 10, 5))
            self.assertEqual(rules.segment_members(con, "warm"), set())

    def test_the_history_import_does_not_swallow_events(self):
        with TempHome() as home:
            cfg, con, now = write_cfg(home), base_db(), db.now()
            rid, _ = add_rule(con, cfg, status="active", stories={"mode": "next"})
            con.execute("UPDATE rules SET activated_at=?", (now - HOUR,))
            api = FakeApi({201: (story(201, now - 600), [view(11, now - 60)]),
                           200: (story(200, now - 900), [view(10, now - 60)]),
                           100: (story(100, now - 90 * DAY), [view(11, now - 90 * DAY)])}, [])

            class Client:
                async def get_me(self):
                    return SimpleNamespace(id=1, first_name="Me", last_name=None, username="me", premium=True)

                async def disconnect(self):
                    pass

            async def connect(_cfg):
                return Client()

            cfg["backfill"]["pause_s"] = 0
            with mock.patch.object(tg, "connect", connect), mock.patch.object(tg, "Api", lambda c: api), \
                    contextlib.redirect_stdout(io.StringIO()):
                asyncio.run(collector.run_backfill(cfg, thumbs=False))
            self.assertEqual(con.execute("SELECT bound_story_id FROM rules").fetchone()[0], 200)   # the first after
            self.assertEqual(states(con), {(rid, 10): ("queued", None)})

    def test_the_running_service_follows_the_file(self):
        with TempHome() as home:
            cfg, con = write_cfg(home, never_message=["@ann"]), base_db()
            rid, _ = add_rule(con, cfg, status="active")
            on_event = collector.rules_hook(con, cfg, reread=True)
            write_cfg(home, never_message=["@bob"], delay_s=[1000, 1000])
            for uid in (10, 11):
                on_event("view", seen(con, uid, 5))
            self.assertEqual(states(con), {(rid, 10): ("queued", None), (rid, 11): ("skipped", "never_message")})
            due = con.execute("SELECT due_at-created_at FROM deliveries WHERE user_id=10").fetchone()[0]
            self.assertGreaterEqual(due, 1000)
            (home / "telegram-stories.json").write_text("{broken", encoding="utf-8")   # saved halfway
            con.execute("DELETE FROM deliveries")
            with self.assertLogs("telegram-stories", "WARNING"):
                on_event("view", seen(con, 11, 5))
            self.assertEqual(states(con)[(rid, 11)], ("skipped", "never_message"))


class QueueAndPauses(unittest.TestCase):
    """14. Notifications go on, a deleted rule stays deleted, an unclear send counts."""

    def test_a_flood_pause_and_a_stop_do_not_hold_notifications(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            dm, d1 = add_rule(con, cfg, status="active")
            note, d2 = add_rule(con, cfg, status="active", action={"type": "notify"})
            for uid in range(20, 27):
                db.upsert_person(con, tg.user_row(user(uid, f"U{uid}", contact=True)))
                queue(con, dm, uid, d1)
            queue(con, note, 10, d2)
            con.execute("UPDATE deliveries SET due_at=5 WHERE rule_id=?", (note,))
            db.set_state(con, "breaker_until", db.now() + 2 * HOUR)
            told = []

            async def alert(md):
                told.append(md)
                return True

            client = PrivateChat()
            asyncio.run(sender.Sender(FakeSendApi(client), con, cfg, notify=alert).run_once())
            self.assertEqual((len(told), client.sent), (1, []))
            self.assertEqual(con.execute("SELECT COUNT(*) FROM deliveries WHERE status='queued'").fetchone()[0], 7)
            queue(con, note, 11, d2)
            with contextlib.redirect_stdout(io.StringIO()):
                cli.cmd_switch(SimpleNamespace(cmd="stop"), cfg)
            self.assertEqual(states(con)[(note, 11)][0], "queued")
            self.assertEqual(states(con)[(dm, 20)], ("skipped", "stopped"))

    def test_a_deleted_rule_does_not_come_back(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            rid, dg = add_rule(con, cfg)
            rule(cfg, "delete", rid)
            for action, kw in (("pause", {}), ("shadow", {}), ("update", {"json": json.dumps(spec_of())}),
                               ("activate", {"confirm": dg}), ("preview", {})):
                with self.subTest(action), self.assertRaises(SystemExit):
                    rule(cfg, action, rid, **kw)
            self.assertEqual(con.execute("SELECT status FROM rules").fetchone()[0], "done")
            self.assertIn("[done]", rule(cfg, "show", rid))

    def test_an_unclear_send_counts_for_the_cooldown_and_the_limits(self):
        with TempHome() as home:
            cfg = write_cfg(home, caps={"contacts": 1, "dialog": 40, "all": 10, "per_hour": 15})
            for crash in (False, True):
                con = base_db()
                con.execute("DELETE FROM deliveries")
                rid, dg = add_rule(con, cfg, status="active")
                queue(con, rid, 10, dg)

                class Lost(PrivateChat):
                    async def send_message(self, peer, text, **kw):
                        raise KeyboardInterrupt if crash else TimeoutError("response lost")

                with contextlib.suppress(KeyboardInterrupt):
                    send(con, cfg, Lost())
                sender.Sender(None, con, cfg).recover_interrupted()
                self.assertEqual(states(con)[(rid, 10)][0], "failed")
                spec = rules.normalize(spec_of(), cfg)
                self.assertEqual(rules.precheck(con, cfg, spec, 10), "cooldown")
                self.assertEqual(sender.caps_ok(con, cfg, spec, rid), "cap_contacts_day")
                con.execute("UPDATE deliveries SET reason='RPCError'")       # refused: nobody got anything
                self.assertIsNone(rules.precheck(con, cfg, spec, 10))
                self.assertIsNone(sender.caps_ok(con, cfg, spec, rid))
                con.close()

    def test_a_deactivated_account_ends_the_service_for_good(self):
        """The whole service on a fake connection: systemd restarts every exit code but 3."""
        for name in ("UserDeactivatedError", "UserDeactivatedBanError", "SessionExpiredError", "SessionRevokedError"):
            with self.subTest(name), TempHome() as home:
                write_cfg(home)
                base_db().close()

                class Client:
                    async def get_me(self):
                        return SimpleNamespace(id=1, first_name="Me", last_name=None, username="me", premium=True)

                    def on(self, _event):
                        return lambda fn: fn

                    def is_connected(self):
                        return True

                    async def disconnect(self):
                        pass

                    @property
                    def disconnected(self):
                        return asyncio.ensure_future(asyncio.sleep(3))     # the connection drops: exit code 1

                class Api(FakeApi):
                    async def archive(self, peer, offset_id=0, limit=100):
                        raise named_error(name)

                async def connect(_cfg):
                    return Client()

                fake = SimpleNamespace(events=SimpleNamespace(NewMessage=lambda **kw: None))
                with mock.patch.object(tg, "connect", connect), mock.patch.object(tg, "Api", lambda c: Api({}, [])), \
                        mock.patch.object(notify, "send_bot"), mock.patch.dict(sys.modules, {"telethon": fake}), \
                        mock.patch.object(daemon.logging, "basicConfig"), \
                        self.assertLogs("telegram-stories"):
                    self.assertEqual(daemon.run(), daemon.EXIT_SESSION_GONE)


class Exports(unittest.TestCase):
    """15. A viewer's name stays text in Excel; the period of `export people` means something."""

    def rows(self, cfg, what, period="all"):
        import csv
        path = tables.export_csv(cfg, what, period)
        with open(path, encoding="utf-8-sig", newline="") as fh:
            return list(csv.DictReader(fh, delimiter=tables._delim(cfg)))

    def test_names_that_are_formulas(self):
        for delimiter in (",", ";"):
            with TempHome() as home:
                cfg, con = write_cfg(home), base_db()
                cfg["tables"]["csv_delimiter"] = delimiter
                posted = con.execute("SELECT posted_at FROM stories").fetchone()[0]
                names = ['=HYPERLINK("http://example.com";"open")', "+1", "-1+2", "@SUM(A1)", "\t=1+1", " =1+1", "Ann = Bob"]
                for i, name in enumerate(names):
                    db.upsert_person(con, tg.user_row(user(50 + i, name, name)))
                    db.upsert_view(con, {"peer_id": 1, "story_id": 100, "user_id": 50 + i, "viewed_at": posted - 60})
                for what in ("views", "people"):
                    rows = {int(r["user_id"]): r for r in self.rows(cfg, what)}
                    for i, name in enumerate(names):
                        want = name if name == "Ann = Bob" else "'" + name
                        self.assertEqual((rows[50 + i]["first_name"], rows[50 + i]["last_name"]), (want, want))
                self.assertEqual(self.rows(cfg, "views")[0]["after_min"], "-1")          # a number stays a number

    def test_people_of_a_period(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            seen(con, 10, DAY)
            seen(con, 11, 180 * DAY)
            self.assertEqual([r["user_id"] for r in self.rows(cfg, "people", "7d")], ["10"])
            self.assertEqual(len(self.rows(cfg, "people")), 2)


class Placement(unittest.TestCase):
    """16–17. A time zone nobody knows, and a chat other people read."""

    def doctor(self, cfg):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = doctor.run(cfg, online=False)
        return code, out.getvalue()

    def test_an_unknown_time_zone_sends_nothing(self):
        with TempHome() as home, mock.patch.dict(os.environ, {"STORIES_SESSION_STRING": "x"}):
            cfg, con = write_cfg(home), base_db()
            rid, dg = add_rule(con, cfg, status="active")
            queue(con, rid, digest=dg)
            self.assertEqual(self.doctor(cfg)[0], 0)
            path = home / "telegram-stories.json"
            path.write_text(path.read_text(encoding="utf-8").replace('"UTC"', '"Europe/Berlinn"'), encoding="utf-8")
            client = PrivateChat()
            send(con, cfg, client)
            self.assertEqual((client.sent, states(con)[(rid, 10)][0]), ([], "queued"))
            code, text = self.doctor(config.load_config())
            self.assertEqual(code, 1)
            self.assertRegex(text, r"FAIL config — timezone: 'Europe/Berlinn'")

    def test_a_group_as_the_destination_of_reports(self):
        with TempHome() as home:
            base_db()
            cases = [("-1001234567890", "17", True, "topic 17"), ("@team_chat", "", True, "@team_chat"),
                     ("12345", "", False, "your private chat 12345")]
            for chat, thread, shared, text in cases:
                env = {"TELEGRAM_BOT_TOKEN": "t", "TELEGRAM_HOME_CHANNEL": chat, "TELEGRAM_HOME_CHANNEL_THREAD_ID": thread}
                with self.subTest(chat), mock.patch.dict(os.environ, env):
                    cfg = write_cfg(home)
                    where, is_shared = notify.destination(cfg)
                    self.assertEqual(is_shared, shared)
                    self.assertIn(text, where)
                    self.assertEqual("everybody there sees the names" in self.doctor(cfg)[1], shared)
            self.assertEqual(notify.destination({"notify": {"via": "saved"}}), ("Saved Messages", False))


def load_installer():
    spec = importlib.util.spec_from_file_location("install_1_6_0", SKILL / "scripts" / "install.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Installer(unittest.TestCase):
    """13. The exit code and the last line tell whether it is installed; --purge leaves no names behind."""

    def install(self, home, *args, telethon=None, pip=1, others=0, state="failed", systemd=False):
        mod, ran = load_installer(), []

        def fake_run(cmd, **kw):
            ran.append([str(c) for c in cmd])
            code = pip if "pip" in ran[-1] else others
            return SimpleNamespace(returncode=code, stdout=state if "is-active" in ran[-1] else "", stderr="")

        out = io.StringIO()
        with mock.patch.object(mod.subprocess, "run", fake_run), \
                mock.patch.object(mod, "telethon_version", lambda py: telethon), \
                mock.patch.object(mod, "module_present", lambda py, m: False), \
                mock.patch.object(mod.shutil, "which", lambda n: "/bin/" + n if systemd else None), \
                mock.patch.object(mod, "unit_path", lambda: home / "unit" / mod.UNIT_NAME), \
                mock.patch.object(sys, "argv", ["install.py", "--no-login", *args]), contextlib.redirect_stdout(out):
            code = mod.main()
        return code, out.getvalue(), ran

    def test_pip_refused_by_the_system_python(self):
        with TempHome() as home:
            code, out, _ = self.install(home)
            self.assertEqual(code, 1)
            self.assertNotIn("Done.", out)
            self.assertNotIn("run without --no-deps", out)
            venv = str(home / "telegram-stories-venv")
            self.assertRegex(out, r'-m venv "' + re.escape(venv))
            self.assertRegex(out, r'install\.py" --python "' + re.escape(venv))
            self.assertFalse((home / "telegram-stories-venv").exists())        # a ready command, not a surprise

    def test_the_service_or_the_import_failed(self):
        with TempHome() as home, mock.patch.dict(os.environ, {"STORIES_SESSION_STRING": "x"}):
            code, out, _ = self.install(home, telethon="1.45", systemd=True)
            self.assertEqual((code, "did not start" in out), (1, True))
            code, out, _ = self.install(home, "--backfill", telethon="1.45", others=1)
            self.assertEqual((code, "import did not finish" in out), (1, True))
            code, out, _ = self.install(home, "--backfill", telethon="1.45", systemd=True, state="active")
            self.assertEqual((code, "Done." in out), (0, True))

    def test_waiting_for_the_login_is_not_a_failure_but_an_import_without_it_is(self):
        with TempHome() as home:
            code, out, _ = self.install(home, telethon="1.45")
            self.assertEqual((code, "waits for the login" in out), (0, True))
            self.assertEqual(self.install(home, "--backfill", telethon="1.45")[0], 1)

    def test_an_update_keeps_the_environment_of_the_service(self):
        with TempHome() as home:
            own = home / "venv-python"
            own.write_text("", encoding="utf-8")
            con = db.connect()
            db.set_meta(con, "python", own)
            mod = load_installer()
            with mock.patch.object(mod, "telethon_version", lambda py: "1.45" if py == str(own) else None), \
                    mock.patch.object(mod, "module_present", lambda py, m: py == str(own)), \
                    mock.patch.object(mod.subprocess, "run", side_effect=AssertionError("nothing to install")), \
                    mock.patch.object(sys, "argv", ["install.py", "--no-login", "--no-service"]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(mod.main(), 0)
            self.assertEqual(db.get_meta(con, "python"), str(own))
            con.close()

    def test_a_group_as_destination_is_said_at_the_installation(self):
        with TempHome() as home, mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "t",
                                                              "TELEGRAM_HOME_CHANNEL": "-1001234567890"}):
            out = self.install(home, telethon="1.45")[1]
            self.assertIn("the group or channel -1001234567890", out)
            self.assertIn("Everybody there will see them", out)

    def test_purge(self):
        with TempHome() as home:
            data = home / "data" / "telegram-stories"
            for name in ("dashboard/dashboard.html", "dashboard/dashboard-anon.html", "exports/a.csv", "thumbs/1_2.jpg",
                         "stories.db", "notes.txt"):
                (data / name).parent.mkdir(parents=True, exist_ok=True)
                (data / name).write_text("Ann", encoding="utf-8")
            first = self.install(home, "--uninstall", "--purge")[1]
            self.assertEqual([p.name for p in data.rglob("*")], ["notes.txt"])
            self.assertIn("notes.txt", first)
            (data / "notes.txt").unlink()
            self.assertEqual(self.install(home, "--uninstall", "--purge")[0], 0)            # again, nothing left
            self.assertFalse(data.exists())


class Previews(unittest.TestCase):
    """18. A preview says what will happen, and only that."""

    def test_the_ready_text_with_the_name_from_the_address_book(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            db.upsert_person(con, tg.user_row(user(10, "Ann Owes Me", None, "ann", contact=True)))
            seen(con, 10, 60)
            rid, _ = add_rule(con, cfg, **spec_of(action={"type": "dm", "text": "Hi {first_name}!"}, include_seen=True))
            out = rule(cfg, "preview", rid)
            self.assertIn("@ann: Hi Ann Owes Me!", out)
            self.assertIn("address book", out)

    def test_notify_and_segment_previews(self):
        with TempHome() as home:
            cfg, con = write_cfg(home, enabled=False), base_db()
            seen(con, 10, 60)
            for action, word in (({"type": "notify"}, "would notify you about 1"),
                                 ({"type": "segment", "segment": "warm"}, "would add 1")):
                rid, dg = add_rule(con, cfg, **spec_of(action=action, include_seen=True))
                out = rule(cfg, "preview", rid)
                self.assertIn(word, out)
                for wrong in ("sends nothing", "contacts only", "/day", "would send", "message(s)"):
                    self.assertNotIn(wrong, out)
                rule(cfg, "activate", rid, confirm=dg)            # and it does work with the autoresponder off
            self.assertEqual(rules.segment_members(con, "warm"), {10})

    def test_the_documents_ask_for_the_telethon_the_installer_installs(self):
        low = re.search(r">=(\d+\.\d+)", load_installer().DEP_TELETHON).group(1)
        docs = [SKILL / "SKILL.md", *(SKILL / "references").glob("*.md"),
                *(p for p in (REPO / "README.md", REPO / "README.ru.md") if p.exists())]
        found = 0
        for path in docs:
            for ver in re.findall(r"[Tt]elethon(?:>=(1\.\d+)| (1\.\d+)\+)", path.read_text(encoding="utf-8")):
                found += 1
                self.assertEqual("".join(ver), low, path.name)
        self.assertGreaterEqual(found, 2)


if __name__ == "__main__":
    unittest.main()

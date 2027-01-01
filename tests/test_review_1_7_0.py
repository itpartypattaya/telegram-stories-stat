"""Findings of the review of 1.7.0: the last day of a rule, sends with an unclear outcome, where the names go, and
the guards of the sender that no test held."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import sqlite3
import sys
import unittest
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest import mock

from _helpers import FakeApi, PrivateChat, TempHome, user
from test_review_fixes import FakeSendApi, add_rule, base_db, queue, rule_args, write_cfg

import daemon
import stories as cli
from tgstories import config, db, notify, rules, sender, tg

HOUR, DAY = 3600, 86400


class Clock:
    """The one clock of the skill (db.now), moved by the test."""

    def __init__(self, *when):
        self.t = int(datetime(*when, tzinfo=timezone.utc).timestamp())

    def __enter__(self):
        self.patch = mock.patch.object(db, "now", lambda: self.t)
        self.patch.start()
        return self

    def __exit__(self, *exc):
        self.patch.stop()

    def to(self, *when):
        self.t = int(datetime(*when, tzinfo=timezone.utc).timestamp())


def coded(name, code, text=""):
    """An error the way Telethon raises it: the class, the numeric code, the text."""
    exc = type(name, (Exception,), {})(text)
    exc.code = code
    return exc


class Refusing(PrivateChat):
    """Telegram answers a message to some people with an error; `delivered` has every message it was handed."""

    def __init__(self, errors: dict):
        super().__init__()
        self.errors, self.delivered = errors, []

    async def send_message(self, peer, text, **kw):
        self.delivered.append((peer.user_id, text))
        if peer.user_id in self.errors:
            raise self.errors[peer.user_id]
        return await super().send_message(peer, text, **kw)


def people(con, *ids):
    for uid in ids:
        db.upsert_person(con, tg.user_row(user(uid, f"P{uid}", contact=True)))


def run(con, cfg, client, *, alerts=None, api=None):
    async def alert(md):
        alerts.append(md)
        return True
    s = sender.Sender(api or FakeSendApi(client), con, cfg, notify=alert if alerts is not None else None)
    return asyncio.run(s.run_once())


def states(con) -> dict:
    return {(r[0], r[1]): (r[2], r[3]) for r in con.execute("SELECT rule_id, user_id, status, reason FROM deliveries")}


def view_now(con, cfg, uid, sid=100):
    row = {"peer_id": 1, "story_id": sid, "user_id": uid, "viewed_at": db.now(), "reaction": None}
    db.upsert_view(con, row)
    rules.Engine(con, cfg).on_event("view", row)


def command(cfg, action, rid, **kw) -> str:
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        rules.cli(cfg, rule_args(action, rid, **kw))
    return out.getvalue()


class LastDay(unittest.TestCase):
    """A rule with `valid_until` writes to nobody after that day, and the preview says which day it is."""

    def ready(self, home, until):
        cfg, con = write_cfg(home, quiet_hours=[]), base_db()
        db.upsert_view(con, {"peer_id": 1, "story_id": 100, "user_id": 10, "viewed_at": db.now() - 60, "reaction": None})
        rid, dg = add_rule(con, cfg, valid_until=until, include_seen=True)
        return cfg, con, rid, dg

    def test_an_expired_rule_is_not_activated(self):
        with TempHome() as home, Clock(2027, 1, 4, 12, 0):
            cfg, con, rid, dg = self.ready(home, "2027-01-03")
            with self.assertRaisesRegex(SystemExit, "2027-01-03"):
                command(cfg, "activate", rid, confirm=dg)
            self.assertEqual(con.execute("SELECT status FROM rules").fetchone()[0], "shadow")
            self.assertEqual(states(con), {})

    def test_the_last_day_itself_still_works(self):
        with TempHome() as home, Clock(2027, 1, 3, 23, 50):
            cfg, con, rid, dg = self.ready(home, "2027-01-03")
            command(cfg, "activate", rid, confirm=dg)
            con.execute("UPDATE deliveries SET due_at=0")
            client = PrivateChat()
            run(con, cfg, client)
            self.assertEqual(client.sent, [(10, "Hi")])

    def test_the_preview_names_the_day(self):
        with TempHome() as home, Clock(2027, 1, 3, 12, 0) as clock:
            cfg, con, rid, _ = self.ready(home, "2027-01-03")
            self.assertIn("2027-01-03", command(cfg, "preview", rid))
            self.assertNotIn("is over", command(cfg, "preview", rid))
            clock.to(2027, 1, 4, 12, 0)
            self.assertIn("is over", command(cfg, "preview", rid))

    def after_the_night(self, home, clock, action):
        """Viewed at 23:30 on the last day; quiet hours hold the delivery until the next morning."""
        cfg, con = write_cfg(home, quiet_hours=["22:00", "09:00"]), base_db()
        rid, _ = add_rule(con, cfg, status="active", valid_until="2027-01-03", action=action)
        view_now(con, cfg, 10)
        self.assertEqual(states(con)[(rid, 10)][0], "queued")
        clock.to(2027, 1, 4, 9, 30)
        client, alerts = PrivateChat(), []
        run(con, cfg, client, alerts=alerts)
        return client.sent, alerts, states(con)[(rid, 10)]

    def test_a_message_held_over_the_night_is_dropped(self):
        with TempHome() as home, Clock(2027, 1, 3, 23, 30) as clock:
            sent, _, state = self.after_the_night(home, clock, {"type": "dm", "text": "Hi"})
            self.assertEqual((sent, state), ([], ("skipped", "expired")))

    def test_a_notification_about_the_last_day_still_comes(self):
        with TempHome() as home, Clock(2027, 1, 3, 23, 30) as clock:
            _, alerts, state = self.after_the_night(home, clock, {"type": "notify"})
            self.assertEqual((len(alerts), state[0]), (1, "sent"))


class UnclearOutcome(unittest.TestCase):
    """The message was handed to Telegram and no clear refusal came back: it may have arrived. It counts for the
    cooldown, so another rule does not write to the same person the same day."""

    def two_rules(self, exc):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            a, da = add_rule(con, cfg, status="active", action={"type": "dm", "text": "A"})
            b, dg = add_rule(con, cfg, status="active", action={"type": "dm", "text": "B"})
            queue(con, a, 10, da)
            first = Refusing({10: exc})
            run(con, cfg, first)
            self.assertEqual(first.delivered, [(10, "A")])
            queue(con, b, 10, dg)
            second = PrivateChat()
            run(con, cfg, second)
            return second.sent, states(con)[(a, 10)], states(con)[(b, 10)]

    def test_no_clear_refusal_counts_as_written(self):
        for exc in (ConnectionResetError("reset"), OSError("network"),
                    ValueError("Request was unsuccessful 6 time(s)"),       # Telethon after repeated 5xx answers
                    coded("RandomIdDuplicateError", 500), coded("TimedOutError", 503),
                    sqlite3.OperationalError("database is locked")):
            with self.subTest(type(exc).__name__):
                sent, a, b = self.two_rules(exc)
                self.assertEqual((sent, b), ([], ("skipped", "cooldown")))
                self.assertEqual(a, ("failed", f"uncertain: {type(exc).__name__}"))

    def test_a_clear_refusal_does_not(self):
        sent, a, _ = self.two_rules(coded("MessageTooLongError", 400))
        self.assertEqual((sent, a), ([(10, "B")], ("failed", "MessageTooLongError")))


class PremiumOnly(unittest.TestCase):
    """People who accept messages from Premium accounts only are skipped one by one: the rule goes on."""

    def test_three_of_them_do_not_stop_the_rule(self):
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            people(con, 21, 22, 23, 24)
            rid, dg = add_rule(con, cfg, status="active")
            for uid in (21, 22, 23, 24):
                queue(con, rid, uid, dg)
            no = coded("ForbiddenError", 403, "RPCError 403: PRIVACY_PREMIUM_REQUIRED (caused by SendMessageRequest)")
            client = Refusing({21: no, 22: no, 23: no})
            run(con, cfg, client)
            self.assertEqual(client.sent, [(24, "Hi")])
            self.assertEqual(states(con)[(rid, 21)], ("skipped", "privacy_premium"))
            self.assertEqual(con.execute("SELECT status FROM rules").fetchone()[0], "active")


class WhileStopped(unittest.TestCase):
    """`stop` … `start`: nobody gets a message about a view that happened while everything was stopped."""

    def switch(self, cfg, cmd):
        with contextlib.redirect_stdout(io.StringIO()):
            cli.cmd_switch(SimpleNamespace(cmd=cmd), cfg)

    def test_a_view_while_stopped_gets_nothing_after_the_start(self):
        with TempHome() as home, Clock(2027, 3, 1, 21, 0) as clock:
            cfg, con = write_cfg(home, quiet_hours=["22:00", "09:00"]), base_db()
            rid, _ = add_rule(con, cfg, status="active")
            tell, _ = add_rule(con, cfg, status="active", action={"type": "notify"})
            self.switch(cfg, "stop")
            clock.to(2027, 3, 1, 23, 0)
            view_now(con, cfg, 10)
            clock.to(2027, 3, 2, 8, 0)
            self.switch(cfg, "start")
            clock.to(2027, 3, 2, 9, 30)
            client, alerts = PrivateChat(), []
            run(con, cfg, client, alerts=alerts)
            self.assertEqual((client.sent, states(con)[(rid, 10)]), ([], ("skipped", "stopped")))
            self.assertEqual((len(alerts), states(con)[(tell, 10)][0]), (1, "sent"))     # the owner is still told
            view_now(con, cfg, 11)                                                       # a view after the start
            self.assertEqual(states(con)[(rid, 11)][0], "queued")


class BeforeTheMessage(unittest.TestCase):
    def test_no_fresh_profile_no_message(self):
        """Telegram gave no profile of the person: whether they are still a contact is not known."""
        class NoProfile(FakeSendApi):
            async def fresh_user(self, peer):
                return None
        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            rid, dg = add_rule(con, cfg, status="active")
            queue(con, rid, 10, dg)
            client = PrivateChat()
            run(con, cfg, client, api=NoProfile(client))
            self.assertEqual((client.sent, states(con)[(rid, 10)]), ([], ("skipped", "profile_unverified")))

    def test_checks_that_ran_into_the_quiet_hours(self):
        """The checks began at 21:55 and waited out a flood pause until 22:10: the message waits for the morning."""
        with TempHome() as home, Clock(2027, 3, 1, 21, 55) as clock:
            class Slow(FakeSendApi):
                async def fresh_user(self, peer):
                    clock.to(2027, 3, 1, 22, 10)
                    return await super().fresh_user(peer)
            cfg, con = write_cfg(home, quiet_hours=["22:00", "09:00"]), base_db()
            rid, dg = add_rule(con, cfg, status="active")
            queue(con, rid, 10, dg)
            client = PrivateChat()
            run(con, cfg, client, api=Slow(client))
            self.assertEqual((client.sent, states(con)[(rid, 10)][0]), ([], "queued"))
            clock.to(2027, 3, 2, 9, 0)
            run(con, cfg, client)
            self.assertEqual(client.sent, [(10, "Hi")])


class GuardsOfTheSender(unittest.TestCase):
    """The promises of references/rules.md that no test held: switched off in the code, all tests stayed green."""

    def queued(self, home, n, *, limits=None, **auto):
        cfg, con = write_cfg(home, **{"quiet_hours": [], **auto}), base_db()
        ids = list(range(21, 21 + n))
        people(con, *ids)
        rid, dg = add_rule(con, cfg, status="active", limits=limits or {})
        for uid in ids:
            queue(con, rid, uid, dg)
        return cfg, con, rid

    def test_a_message_that_comes_due_at_night_waits_for_the_morning(self):
        with TempHome() as home, Clock(2027, 3, 1, 22, 30) as clock:
            cfg, con, _ = self.queued(home, 1, quiet_hours=["22:00", "09:00"])
            client = PrivateChat()
            run(con, cfg, client)
            clock.to(2027, 3, 2, 8, 59)
            run(con, cfg, client)
            self.assertEqual(client.sent, [])
            clock.to(2027, 3, 2, 9, 0)
            run(con, cfg, client)
            self.assertEqual(client.sent, [(21, "Hi")])

    def over_time(self, *, limits=None, caps=None):
        """Three people wait. Messages sent: at once, two hours later, a day and two hours later."""
        with TempHome() as home, Clock(2027, 3, 1, 10, 0) as clock:
            cfg, con, _ = self.queued(home, 3, limits=limits, max_event_age_h=0, **({"caps": caps} if caps else {}))
            client, out = PrivateChat(), []
            for when in ((2027, 3, 1, 10, 0), (2027, 3, 1, 12, 0), (2027, 3, 2, 9, 59), (2027, 3, 2, 10, 1)):
                clock.to(*when)
                con.execute("UPDATE deliveries SET due_at=0 WHERE status='queued'")
                run(con, cfg, client)
                out.append(len(client.sent))
            return out

    def test_the_hourly_cap_of_the_account(self):
        self.assertEqual(self.over_time(caps={"per_hour": 2})[:2], [2, 3])

    def test_the_daily_limit_of_a_rule(self):
        self.assertEqual(self.over_time(limits={"per_day": 1}), [1, 1, 1, 2])

    def test_the_total_limit_of_a_rule(self):
        self.assertEqual(self.over_time(limits={"total": 2}), [2, 2, 2, 2])

    def test_the_anti_spam_answer_stops_everything(self):
        with TempHome() as home:
            cfg, con, _ = self.queued(home, 3)
            client, alerts = Refusing({21: coded("PeerFloodError", 400)}), []
            run(con, cfg, client, alerts=alerts)
            self.assertEqual(len(client.delivered), 1)
            self.assertIn("stopped", alerts[0])
            run(con, cfg, client, alerts=alerts)              # the next round, 15 seconds later
            self.assertEqual(len(client.delivered), 1)

    def test_three_failures_in_a_row_pause_the_rule_and_the_owner_is_told(self):
        for exc in (coded("MessageTooLongError", 400), ValueError("Request was unsuccessful 6 time(s)")):
            with self.subTest(type(exc).__name__), TempHome() as home:
                cfg, con, _ = self.queued(home, 4)
                client, alerts = Refusing({21: exc, 22: exc, 23: exc}), []
                run(con, cfg, client, alerts=alerts)
                self.assertEqual([uid for uid, _ in client.delivered], [21, 22, 23])
                self.assertEqual(con.execute("SELECT status FROM rules").fetchone()[0], "paused")
                self.assertEqual(len(alerts), 1)
                self.assertIn("paused", alerts[0])


class WhereTheNamesGo(unittest.TestCase):
    """The owner moves the notifications from a group to Saved Messages: the running service follows at once."""

    def served(self, home, change):
        """One start of the service with a notification due; `change` happens after it read its config."""
        write = lambda via: (home / "telegram-stories.json").write_text(                          # noqa: E731
            json.dumps({"timezone": "UTC", "notify": via, "autoresponder": {"quiet_hours": []}}), encoding="utf-8")
        write({"via": "bot", "chat_id": "@a_group"})
        cfg, con = config.load_config(), base_db()
        rid, dg = add_rule(con, cfg, status="active", action={"type": "notify"})
        queue(con, rid, 10, dg)
        con.close()
        group, saved = [], []

        class Client:
            async def get_me(self):
                return SimpleNamespace(id=1, first_name="Me", last_name=None, username="me", premium=True)

            def on(self, _event):
                return lambda fn: fn

            def is_connected(self):
                return True

            async def disconnect(self):
                pass

            async def send_message(self, peer, text, **kw):
                saved.append(text)

            @property
            def disconnected(self):
                return asyncio.ensure_future(asyncio.sleep(1))

        class Api(FakeApi):
            async def peer_stories(self, peer):
                change(write)
                return await super().peer_stories(peer)

        async def connect(_cfg):
            return Client()

        fake = SimpleNamespace(events=SimpleNamespace(NewMessage=lambda **kw: None))
        with mock.patch.object(tg, "connect", connect), mock.patch.object(tg, "Api", lambda c: Api({}, [])), \
                mock.patch.object(notify, "send_bot", lambda cfg, md: group.append(md) or True), \
                mock.patch.dict(sys.modules, {"telethon": fake}), \
                mock.patch.object(daemon.logging, "basicConfig"), self.assertLogs("telegram-stories"):
            daemon.run()
        return len(group), len(saved)

    def test_the_new_destination_is_used_without_a_restart(self):
        with TempHome() as home:
            self.assertEqual(self.served(home, lambda write: write({"via": "saved"})), (0, 1))

    def test_a_broken_config_sends_nothing_to_the_old_place(self):
        with TempHome() as home:
            path = home / "telegram-stories.json"
            self.assertEqual(self.served(home, lambda write: path.write_text('{"notify": {"via": ')), (0, 0))

    def test_an_unchanged_destination_keeps_working(self):
        with TempHome() as home:
            self.assertEqual(self.served(home, lambda write: None), (1, 0))


if __name__ == "__main__":
    unittest.main()

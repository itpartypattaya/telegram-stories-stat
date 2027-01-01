"""The layer that speaks to Telethon, on Telethon's own types and errors. No network, no account.

Every other test replaces `tg.Api` with a fake, so a name or a field Telethon does not have would pass unnoticed.
Skipped where Telethon is not installed; the workflow installs it and sets STORIES_REQUIRE_TELETHON, so there a missing
Telethon fails instead of hiding behind a green tick."""
from __future__ import annotations

import asyncio
import os
import unittest
from types import SimpleNamespace

from _helpers import PrivateChat, TempHome
from test_review_fixes import FakeSendApi, add_rule, base_db, queue, write_cfg

from tgstories import sender, tg

try:
    from telethon import TelegramClient, errors
    from telethon.sessions import StringSession
    from telethon.tl import types
    from telethon.tl.functions.messages import SendMessageRequest
except ImportError:
    if os.environ.get("STORIES_REQUIRE_TELETHON"):
        raise
    raise unittest.SkipTest("Telethon is not installed")

ANN = types.InputPeerUser(10, 1)
GROUP, SMALL_GROUP = types.InputPeerChannel(5, 1), types.InputPeerChat(7)


def refusal(code, text):
    return errors.rpc_message_to_error(SimpleNamespace(error_code=code, error_message=text), SendMessageRequest(ANN, "hi"))


def api(answer):
    """tg.Api over a client that gives this answer (or raises it)."""
    async def client(_request):
        if isinstance(answer, Exception):
            raise answer
        return answer
    return tg.Api(client)


class Membership(unittest.TestCase):
    """«Only the members of the group»: who is in it, by Telegram's own answers."""

    def asked(self, answer, chat=GROUP):
        return asyncio.run(api(answer).chat_has_member(chat, ANN, 10))

    def test_supergroup(self):
        peer, rights = types.PeerUser(10), types.ChatBannedRights
        for name, who, want in (
                ("a member", types.ChannelParticipant(10, None), True),
                ("left", types.ChannelParticipantLeft(peer), False),
                ("removed", types.ChannelParticipantBanned(peer, 1, None, rights(None, view_messages=True), left=True), False),
                ("muted but inside", types.ChannelParticipantBanned(peer, 1, None, rights(None, send_messages=True)), True)):
            with self.subTest(name):
                self.assertIs(self.asked(SimpleNamespace(participant=who)), want)
        self.assertIs(self.asked(errors.UserNotParticipantError(None)), False)

    def test_small_group(self):
        def full(members):
            return SimpleNamespace(full_chat=SimpleNamespace(participants=members))
        self.assertIs(self.asked(full(types.ChatParticipants(7, [types.ChatParticipant(10, 1, None)], 1)), SMALL_GROUP), True)
        self.assertIs(self.asked(full(types.ChatParticipants(7, [types.ChatParticipant(11, 1, None)], 1)), SMALL_GROUP), False)

    def test_no_access_is_not_an_answer(self):
        with self.assertRaises(errors.ChannelPrivateError):
            self.asked(errors.ChannelPrivateError(None))
        with self.assertRaises(PermissionError):
            self.asked(SimpleNamespace(full_chat=SimpleNamespace(participants=types.ChatParticipantsForbidden(7))), SMALL_GROUP)


class Profile(unittest.TestCase):
    def test_the_fresh_profile(self):
        ann = types.User(id=10, first_name="Ann", contact=True, access_hash=1, send_paid_messages_stars=50)
        row = asyncio.run(api([ann]).fresh_user(ANN))
        self.assertEqual((row["first_name"], row["is_contact"], row["paid_stars"]), ("Ann", 1, 50))

    def test_an_empty_answer_is_no_profile(self):
        for answer in ([], [types.UserEmpty(10)]):
            self.assertIsNone(asyncio.run(api(answer).fresh_user(ANN)))

    def test_the_recipient_is_the_stored_person(self):
        self.assertEqual(asyncio.run(api(None).input_user(10, 1)), ANN)


class Errors(unittest.TestCase):
    def test_every_name_in_the_lists_exists(self):
        """Errors are recognized by class name: a name Telethon does not have would never match."""
        for name in {*sender.SKIP, *sender.STOP_ALL, *tg.SESSION_GONE, "FloodWaitError"}:
            with self.subTest(name):
                self.assertTrue(hasattr(errors, name))

    def test_what_telegram_says_and_what_the_sender_makes_of_it(self):
        for code, text, want in ((403, "PRIVACY_PREMIUM_REQUIRED", ("skip", "privacy_premium")),
                                 (406, "PRIVACY_PREMIUM_REQUIRED", ("skip", "privacy_premium")),
                                 (403, "ALLOW_PAYMENT_REQUIRED_10", ("skip", "paid_messages")),
                                 (403, "USER_PRIVACY_RESTRICTED", ("skip", "privacy")),
                                 (400, "USER_IS_BLOCKED", ("skip", "blocked_by_user")),
                                 (400, "PEER_FLOOD", ("stop", "peer_flood")),
                                 (420, "FLOOD_WAIT_400", ("retry", "flood_wait_400")),
                                 (401, "SESSION_REVOKED", ("fatal", "SessionRevokedError"))):
            with self.subTest(text, code=code):
                self.assertEqual(sender.classify(refusal(code, text)), want)

    def test_a_refusal_and_an_unclear_outcome(self):
        for code, text in ((400, "MESSAGE_TOO_LONG"), (400, "PEER_FLOOD"), (403, "PRIVACY_PREMIUM_REQUIRED"),
                           (420, "FLOOD_WAIT_400"), (420, "SLOWMODE_WAIT_30")):
            self.assertTrue(sender.refused(refusal(code, text)), text)
        for code, text in ((500, "RPC_SEND_FAIL"), (500, "RANDOM_ID_DUPLICATE"), (-503, "Timeout")):
            self.assertFalse(sender.refused(refusal(code, text)), text)

    def test_repeated_5xx_answers_to_a_message_are_an_unclear_outcome(self):
        """Through Telethon's own retry loop: what comes out of it is not the error Telegram sent."""
        class Connection:
            def send(self, request, ordered=False):
                answer = asyncio.get_running_loop().create_future()
                answer.set_exception(refusal(500, "RPC_SEND_FAIL"))
                return answer

        class Client(PrivateChat):
            async def send_message(self, peer, text, **kw):
                client = TelegramClient(StringSession(), 1, "0" * 32, request_retries=1)
                client._loop = asyncio.get_running_loop()
                await client._call(Connection(), SendMessageRequest(ANN, text))

        with TempHome() as home:
            cfg, con = write_cfg(home), base_db()
            rid, dg = add_rule(con, cfg, status="active")
            queue(con, rid, 10, dg)
            with self.assertLogs("telethon", "WARNING"):
                asyncio.run(sender.Sender(FakeSendApi(Client()), con, cfg).run_once())
            status, reason = con.execute("SELECT status, reason FROM deliveries").fetchone()
            self.assertEqual(status, "failed")
            self.assertTrue(reason.startswith("uncertain"), reason)


if __name__ == "__main__":
    unittest.main()

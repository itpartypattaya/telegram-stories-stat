"""Sends queued automatic messages, with every guard re-checked right before sending."""
from __future__ import annotations

import json
import logging

from . import chats, config, db, rules, tg

log = logging.getLogger("telegram-stories")

HISTORY = 1000       # messages of a private chat read at most to see who wrote (100 per request, usually one)
STOP_ALL = {"PeerFloodError"}                     # Telegram's anti-spam limit on this account
SKIP = {
    "UserPrivacyRestrictedError": "privacy",
    "UserIsBlockedError": "blocked_by_user",
    "InputUserDeactivatedError": "deactivated",
    "PeerIdInvalidError": "peer_invalid",
    "UserBannedInChannelError": "account_restricted",
    "ChatWriteForbiddenError": "write_forbidden",
}


def classify(exc) -> tuple[str, str]:
    """('fatal'|'stop'|'skip'|'retry'|'fail', reason)."""
    name = type(exc).__name__
    text = str(exc).upper()
    if name in tg.SESSION_GONE:
        return "fatal", name   # the session itself is gone — not this recipient's problem
    if name in STOP_ALL:
        return "stop", "peer_flood"
    if "ALLOW_PAYMENT_REQUIRED" in text or "PAYMENT_REQUIRED" in text:
        return "skip", "paid_messages"
    if "PRIVACY_PREMIUM_REQUIRED" in text:        # Telethon has no class for it: a bare ForbiddenError
        return "skip", "privacy_premium"
    if name in SKIP:
        return "skip", SKIP[name]
    if name == "FloodWaitError":
        return "retry", f"flood_wait_{getattr(exc, 'seconds', 0)}"
    if name in ("TimeoutError", "ConnectionError", "ServerError", "RpcCallFailError"):
        return "retry", name
    return "fail", name


def refused(exc) -> bool:
    """Telegram answered that it did not take the message. After any other error the message may have arrived: a
    lost connection, a 5xx answer (Telethon repeats the request, then raises a bare ValueError), our own failure."""
    code = getattr(exc, "code", None)
    return classify(exc)[0] in ("stop", "skip") or type(exc).__name__ == "FloodWaitError" or \
        (isinstance(code, int) and 300 <= code < 500)


def caps_ok(con, cfg, spec, rule_id) -> str | None:
    now = db.now()
    ar = cfg.get("autoresponder", {})
    caps = ar.get("caps", {})
    scope = spec["scope"]
    count = f"SELECT COUNT(*) FROM deliveries WHERE {rules.REACHED}"
    since = " AND COALESCE(sent_at, created_at)>?"
    # the scope recorded at sending time — editing a rule's scope must not reset what was already sent
    day = con.execute(count + since + " AND scope=?", (now - 86400, scope)).fetchone()[0]
    if day >= int(caps.get(scope, 10)):
        return f"cap_{scope}_day"
    hour = con.execute(count + since, (now - 3600,)).fetchone()[0]
    if hour >= int(caps.get("per_hour", 15)):
        return "cap_hour"
    lim = spec.get("limits") or {}
    if lim.get("per_day"):
        n = con.execute(count + since + " AND rule_id=?", (now - 86400, rule_id)).fetchone()[0]
        if n >= int(lim["per_day"]):
            return "rule_per_day"
    if lim.get("total"):
        n = con.execute(count + " AND rule_id=?", (rule_id,)).fetchone()[0]
        if n >= int(lim["total"]):
            return "rule_total"
    return None


def render(text: str, person) -> str:
    first = (person["first_name"] if person else "") or ""
    return text.replace("{first_name}", first).replace("{name}", first)


class Sender:
    def __init__(self, api, con, cfg, *, notify=None):
        self.api = api
        self.con = con
        self.cfg = cfg
        self.notify = notify   # async callable(md)

    def halted(self) -> str | None:
        try:
            cfg = config.load_config()   # re-read: the owner may have just switched it off in the file, and the
        except SystemExit:               # running service must not need a restart for that
            return "config"
        if cfg["config_errors"]:
            return "config"
        if not cfg["autoresponder"]["enabled"]:
            return "disabled"
        if str(db.get_state(self.con, "kill_switch", "0")) == "1":
            return "kill_switch"
        until = int(db.get_state(self.con, "breaker_until", "0") or 0)
        if until > db.now():
            return "breaker"
        return None

    async def _dialog_ok(self, user_id: int, access_hash) -> bool:
        p = self.con.execute("SELECT has_dialog, dialog_checked_at FROM people WHERE user_id=?", (user_id,)).fetchone()
        if p and p["dialog_checked_at"] and db.now() - p["dialog_checked_at"] < 86400:
            return bool(p["has_dialog"])
        peer = await self.api.input_user(user_id, access_hash)
        ok = False
        async for msg in self.api.client.iter_messages(peer, limit=HISTORY):
            if not msg.out and getattr(msg, "action", None) is None:   # "joined Telegram" is not a message
                ok = True
                break
        self.con.execute("UPDATE people SET has_dialog=?, dialog_checked_at=? WHERE user_id=?",
                         (int(ok), db.now(), user_id))
        return ok

    async def _owner_wrote_recently(self, peer) -> bool:
        hours = float(self.cfg.get("autoresponder", {}).get("skip_if_owner_wrote_hours", 24))
        if hours <= 0:
            return False
        read = 0
        async for msg in self.api.client.iter_messages(peer, limit=HISTORY):
            if msg.date.timestamp() <= db.now() - hours * 3600:
                return False
            if msg.out:
                return True
            read += 1
        return read >= HISTORY     # nothing but their fresh messages as far as we read: not a clear "no"

    def _due(self, dm: bool) -> list:
        """Due deliveries, direct messages apart from the rest: a queue that waits (a flood pause, an hourly
        cap) must not stand in front of the notifications and segments."""
        return self.con.execute(
            "SELECT d.* FROM deliveries d LEFT JOIN rules r ON r.id=d.rule_id WHERE d.status='queued' AND d.due_at<=? "
            "AND COALESCE(json_extract(r.spec,'$.action.type'),'')" + ("=" if dm else "<>") + "'dm' "
            "ORDER BY d.due_at LIMIT 5", (db.now(),)).fetchall()

    def _too_old(self, d, spec) -> bool:
        """After a downtime: a message this long after the moment it was meant to go reads as surveillance. That
        moment is after the rule's own delay and, when it falls into quiet hours, in the morning."""
        max_age = float(self.cfg.get("autoresponder", {}).get("max_event_age_h", 24)) * 3600
        if not max_age or not d["created_at"]:
            return False
        meant = d["created_at"] + rules.delay_range(self.cfg, spec)[1]
        morning = rules._in_quiet(self.cfg, meant)
        return db.now() - (morning.timestamp() if morning else meant) > max_age

    async def run_once(self) -> int:
        """Process due deliveries. Owner notifications and segment updates always run; direct messages only
        while the autoresponder is enabled, its settings are valid, it is not stopped and not in a flood pause."""
        sent = 0
        try:
            self.cfg = config.load_config()   # limits, quiet hours, never_message — always the current file
        except SystemExit as exc:
            log.warning("config not readable, nothing sent this round: %s", exc)
            return 0
        due, messages = self._due(dm=False), self._due(dm=True)
        errors = "; ".join(self.cfg["config_errors"])
        if errors and messages and errors != db.get_state(self.con, "config_alert"):
            log.warning("automatic messages wait, the config is wrong: %s", errors)
            db.set_state(self.con, "config_alert", errors)      # once per error, not every 15 seconds
            await self._alert(f"⚠️ Automatic messages wait until the config is fixed: {errors}")
        elif not errors and db.get_state(self.con, "config_alert"):
            db.set_state(self.con, "config_alert", "")
        if self.halted() not in ("breaker", "config"):
            due += messages
        for d in due:
            rule = self.con.execute("SELECT * FROM rules WHERE id=?", (d["rule_id"],)).fetchone()
            if rule is None or rule["status"] != "active":
                self._mark(d, "skipped", "rule_not_active")
                continue
            if d["rule_digest"] and d["rule_digest"] != rule["digest"]:
                self._mark(d, "skipped", "rule changed")
                continue
            spec = json.loads(rule["spec"])
            reason = rules.precheck(self.con, self.cfg, spec, d["user_id"])
            if reason:
                self._mark(d, "skipped", reason)
                continue
            person = self.con.execute("SELECT * FROM people WHERE user_id=?", (d["user_id"],)).fetchone()
            action = spec["action"]
            if action["type"] == "notify":
                if await self._notify_owner(d, person, rule):
                    self._mark(d, "sent", "notified_owner")
                elif db.now() - (d["created_at"] or 0) > 86400:
                    self._mark(d, "failed", "notification not delivered")
                else:
                    self.con.execute("UPDATE deliveries SET due_at=? WHERE rule_id=? AND user_id=?",
                                     (db.now() + 600, d["rule_id"], d["user_id"]))
                continue
            if action["type"] == "segment":
                rules.add_to_segment(self.con, action["segment"], d["user_id"])   # queued by an older version
                self._mark(d, "sent", "segment")
                continue
            halted = self.halted()
            if halted in ("breaker", "config"):
                continue
            if halted:
                self._mark(d, "skipped", "stopped" if halted == "kill_switch" else "autoresponder_disabled")
                continue
            if rules.expired(self.cfg, spec):      # held over the last night by quiet hours or a cap
                self._mark(d, "skipped", "expired")
                continue
            if self._too_old(d, spec):
                self._mark(d, "skipped", "too_old")
                continue
            if self._waits_for_morning(d):
                continue
            try:
                cap = caps_ok(self.con, self.cfg, spec, rule["id"])
            except (TypeError, ValueError) as exc:     # limits saved before they were checked
                self._pause(rule["id"], f"the limits of the rule are not numbers ({exc}) — fix it with `rule update`")
                continue
            if cap:
                # caps reset with time: try again in an hour, give up after a day
                if db.now() - (d["created_at"] or 0) > 86400:
                    self._mark(d, "skipped", cap)
                else:
                    self.con.execute("UPDATE deliveries SET due_at=? WHERE rule_id=? AND user_id=?",
                                     (db.now() + 3600, d["rule_id"], d["user_id"]))
                continue
            claimed = False
            try:
                peer = await self.api.input_user(d["user_id"], person["access_hash"] if person else None)
                if spec["scope"] == "dialog" and not await self._dialog_ok(d["user_id"], person["access_hash"]):
                    self._mark(d, "skipped", "scope_dialog")
                    continue
                chat = chats.chat_segment_of(self.con, spec)
                if chat:
                    # the member list may be minutes old: ask Telegram about this one person now. Not a member,
                    # or no clear answer — no message
                    member = await chats.is_member(self.api, self.con, chat, peer, d["user_id"])
                    if member is not True:
                        self._mark(d, "skipped", "not_in_chat" if member is False else "chat_unverified")
                        continue
                # a person the rule names was chosen by the owner himself: talking to them today is no reason
                # to hold the message back
                if not rules.named(self.con, spec, d["user_id"]) and await self._owner_wrote_recently(peer):
                    self._mark(d, "skipped", "owner_wrote_recently")
                    continue
                # a fresh profile right before writing: contact status and the Stars price can change, and a
                # stored "min" profile may not know them at all
                fresh = await self.api.fresh_user(peer)
                if fresh is None:       # no clear answer — no message
                    self._mark(d, "skipped", "profile_unverified")
                    continue
                db.upsert_person(self.con, fresh)
                person = self.con.execute("SELECT * FROM people WHERE user_id=?", (d["user_id"],)).fetchone()
                reason = rules.precheck(self.con, self.cfg, spec, d["user_id"])
                if reason:
                    self._mark(d, "skipped", reason)
                    continue
                # the owner may have taken this person out of the segment, or deleted it, since the view
                if spec["audience"]["mode"] == "segment" and \
                        d["user_id"] not in rules.segment_members(self.con, spec["audience"]["segment"]):
                    self._mark(d, "skipped", "not_in_segment")
                    continue
                variants = action["variants"]
                text = render(variants[(d["variant"] or 0) % len(variants)], person)
                if self._waits_for_morning(d):      # the checks above can wait out a flood pause of many minutes
                    continue
                # the network checks above took time: claim the message only now, after re-checking in
                # one write transaction everything `stop` / `rule update` / `rule pause` could have changed
                if not self._claim(d):
                    continue
                claimed = True
                msg = await self.api.client.send_message(peer, text, link_preview=False)
                self.con.execute("UPDATE deliveries SET status='sent', sent_at=?, msg_id=? "
                                 "WHERE rule_id=? AND user_id=?",
                                 (db.now(), getattr(msg, "id", None), d["rule_id"], d["user_id"]))
                sent += 1
                log.info("auto-message sent: rule %s → user %s", d["rule_id"], d["user_id"])
            except Exception as exc:  # noqa: BLE001 — classified below
                verdict, reason = classify(exc)
                if verdict == "fatal":
                    if claimed:
                        self._mark(d, "failed", f"uncertain: {reason}")
                    raise
                if verdict == "stop":
                    db.set_state(self.con, "kill_switch", 1)
                    self._mark(d, "failed", reason)
                    await self._alert(f"⛔ Autoresponder stopped: Telegram reported {reason} (anti-spam limit on "
                                      "the account). Nothing more will be sent until `stories.py start`.")
                    break
                if claimed and not refused(exc):
                    # the request left and no refusal came back: it may have been delivered. Never risk a second
                    # copy to a real person: recorded as failed, counted for the cooldown and the limits
                    verdict, reason = "fail", f"uncertain: {type(exc).__name__}"
                if verdict == "retry":
                    wait = int(getattr(exc, "seconds", 60) or 60)
                    if wait > 300:
                        db.set_state(self.con, "breaker_until", db.now() + wait)
                        await self._alert(f"⏸ Autoresponder paused for {wait // 60} min: {reason}.")
                    # FloodWait: Telegram refused, nothing was sent — back to the queue (also out of `sending`)
                    self.con.execute("UPDATE deliveries SET status='queued', due_at=? WHERE rule_id=? AND "
                                     "user_id=? AND status IN ('queued','sending')",
                                     (db.now() + max(wait, 60), d["rule_id"], d["user_id"]))
                    break
                if reason == "blocked_by_user":
                    # final for this person: the rule, confirmed again, must not run into them again
                    self._mark(d, "failed", reason)
                    why = f"{render('{first_name}', person) or 'a recipient'} (id {d['user_id']}) has blocked you"
                    self._pause(rule["id"], why)
                    await self._alert(f"⏸ Rule {rule['id']} «{spec['name']}» paused: {why}. To go on, look at the "
                                      "preview and confirm the rule again.")
                    continue
                if verdict == "skip":
                    self._mark(d, "skipped", reason)
                    continue
                self._mark(d, "failed", reason)
                fails = self.con.execute("SELECT COUNT(*) FROM (SELECT status FROM deliveries WHERE rule_id=? "
                                         "AND status IN ('sent','failed') ORDER BY COALESCE(sent_at, created_at) DESC "
                                         "LIMIT 3) WHERE status='failed'", (d["rule_id"],)).fetchone()[0]
                if fails >= 3:
                    why = f"3 failures in a row ({reason})"
                    self._pause(rule["id"], why)
                    await self._alert(f"⏸ Rule {rule['id']} «{spec['name']}» paused: {why}. Its queue is cancelled. To go "
                                      "on, look at the preview and confirm the rule again.")
        return sent

    def _waits_for_morning(self, d) -> bool:
        """Quiet hours now: the message moves to their end."""
        quiet = rules._in_quiet(self.cfg, db.now())
        if quiet is None:
            return False
        self.con.execute("UPDATE deliveries SET due_at=? WHERE rule_id=? AND user_id=?",
                         (int(quiet.timestamp()), d["rule_id"], d["user_id"]))
        return True

    def _claim(self, d) -> bool:
        """queued → sending, atomically, only if nothing stopped it meanwhile. A crash after this point
        leaves the row in `sending`; recover_interrupted() turns that into `failed`, never a second send."""
        self.con.execute("BEGIN IMMEDIATE")
        try:
            if self.halted():
                self.con.execute("ROLLBACK")
                return False
            cur = self.con.execute(
                "UPDATE deliveries SET status='sending', attempts=attempts+1, sent_at=?, scope=(SELECT json_extract(r.spec,"
                "'$.scope') FROM rules r WHERE r.id=deliveries.rule_id) WHERE rule_id=? AND user_id=? "
                "AND status='queued' AND EXISTS (SELECT 1 FROM rules r WHERE r.id=deliveries.rule_id "
                "AND r.status='active' AND (deliveries.rule_digest IS NULL OR r.digest=deliveries.rule_digest))",
                (db.now(), d["rule_id"], d["user_id"]))
            self.con.execute("COMMIT")
            return cur.rowcount == 1
        except Exception:
            self.con.execute("ROLLBACK")
            raise

    def recover_interrupted(self) -> int:
        """Rows left in `sending` by a crash or a restart: the message may or may not have gone out.
        Never resend — mark failed so the owner sees it in `rule show`."""
        return self.con.execute("UPDATE deliveries SET status='failed', reason='interrupted while sending' "
                                "WHERE status='sending'").rowcount

    def _mark(self, d, status, reason) -> None:
        self.con.execute("UPDATE deliveries SET status=?, reason=?, attempts=attempts+1 WHERE rule_id=? AND user_id=?",
                         (status, reason, d["rule_id"], d["user_id"]))

    def _pause(self, rule_id: int, why: str) -> None:
        self.con.execute("UPDATE rules SET status='paused', paused_reason=? WHERE id=?", (why, rule_id))
        self.con.execute("UPDATE deliveries SET status='skipped', reason='rule paused' WHERE rule_id=? AND "
                         "status='queued'", (rule_id,))
        log.warning("rule %s paused: %s", rule_id, why)

    async def _alert(self, text: str) -> bool:
        if self.notify:
            try:
                return bool(await self.notify(text))
            except Exception:  # noqa: BLE001
                log.exception("alert failed")
        return False

    async def _notify_owner(self, d, person, rule) -> bool:
        """«👀 Kate @kate · Story 221, 14:03 · rule «…»» — with the moment of the view (or reply) itself:
        the notification may arrive later (delay, quiet hours), the time it names is when it happened."""
        from . import i18n
        from .tables import fmt_time, name_cell, nick_cell
        p = dict(person) if person else {"user_id": d["user_id"]}
        spec = json.loads(rule["spec"])
        key = (d["peer_id"], d["story_id"], d["user_id"])
        icon, at = "👀", None
        if spec.get("trigger") == "reply":
            icon = "💬"
            at = self.con.execute("SELECT MAX(at) FROM story_replies WHERE peer_id=? AND story_id=? AND user_id=?",
                                  key).fetchone()[0]
        else:
            v = self.con.execute("SELECT COALESCE(first_viewed_at, viewed_at) AS at, reaction FROM views "
                                 "WHERE peer_id=? AND story_id=? AND user_id=?", key).fetchone()
            if v is not None:
                at = v["at"]
                if spec.get("trigger") == "reaction" and v["reaction"]:
                    icon = v["reaction"]
        when = fmt_time(at or d["created_at"], config.get_tz(self.cfg), db.now())
        nick = f" {nick_cell(p, self.cfg)}" if p.get("username") else ""
        return await self._alert(f"{icon} {name_cell(p, self.cfg)}{nick} · {i18n.t(self.cfg, 'story')} "
                                 f"{d['story_id']}, {when} · {i18n.t(self.cfg, 'rule')} «{spec['name']}»")

    def on_reply(self, user_id: int, reply_to: int | None = None) -> str | None:
        """Link an incoming private message to an automatic message. A reply to that very message is 'direct'.
        Any other message counts only for the latest automatic message this person got in the last 7 days, as
        'after': they wrote after it, maybe about something else. Returns the link made, or None."""
        now = db.now()
        if reply_to:
            if self.con.execute("UPDATE deliveries SET replied_at=COALESCE(replied_at, ?), reply_kind='direct' "
                                "WHERE user_id=? AND status='sent' AND msg_id=?",
                                (now, user_id, int(reply_to))).rowcount:
                return "direct"
        last = self.con.execute("SELECT rule_id, replied_at FROM deliveries WHERE user_id=? AND status='sent' AND "
                                "sent_at>? ORDER BY sent_at DESC LIMIT 1", (user_id, now - 7 * 86400)).fetchone()
        if last is None or last["replied_at"] is not None:
            return None
        self.con.execute("UPDATE deliveries SET replied_at=?, reply_kind='after' WHERE rule_id=? AND user_id=?",
                         (now, last["rule_id"], user_id))
        return "after"

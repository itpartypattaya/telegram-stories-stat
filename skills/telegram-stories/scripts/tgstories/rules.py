"""Autoresponder rules and audience segments.

A rule = which stories × which audience × trigger × action × limits.
Life cycle: draft → shadow (records who WOULD get the message, sends nothing)
→ active (only via `rule activate <id> --confirm <digest>`, where the digest
is printed by `rule preview` and covers everything that decides who gets what)
→ paused / done. Any change to the spec puts the rule back to shadow.

Guards that no rule can switch off: autoresponder.enabled in the config, the
kill switch, scope (contacts by default), never_message, bots and deleted
accounts, people who charge Stars for messages, daily and hourly caps. People
the rule names by @username or id (audience.users) were chosen by the owner
himself: only_when_named lets them in, and the cooldown and "the owner wrote to
them today" do not hold such a message back. Details: references/rules.md.
"""
from __future__ import annotations

import hashlib
import json
import logging
import random
import re
from datetime import datetime, timedelta

from . import config, db

log = logging.getLogger("telegram-stories")

SCOPES = config.SCOPES
TRIGGERS = ("view", "reaction", "reply")
STORY_MODES = ("ids", "next", "tag", "all")
AUDIENCE_MODES = ("all", "users", "segment", "reacted", "new", "status")
ACTIONS = ("dm", "notify", "segment")
SPEC_KEYS = ("name", "stories", "audience", "scope", "trigger", "action", "limits", "delay_s", "valid_until",
             "include_seen")
# what each choice of stories.mode, audience.mode and action.type takes besides the choice itself
PART_KEYS = {
    "stories": {"ids": ("ids", "peer"), "next": ("peer",), "tag": ("tag", "peer"), "all": ("peer",)},
    "audience": {"all": (), "users": ("users",), "segment": ("segment",), "reacted": ("reactions",), "new": (),
                 "status": ("status",)},
    "action": {"dm": ("text", "variants"), "notify": (), "segment": ("segment",)},
}
# Deliveries that are final for this person and rule. A cancelled or skipped one (stop, pause, a guard) is
# cleared by the next activation; these never are: the message went out or may have.
FINAL = "('sent','sending','failed')"
# Direct messages that went out or may have: an unclear send counts for the limits and the cooldown too
# (notify and segment deliveries are `sent` with a reason).
REACHED = ("((status='sent' AND reason IS NULL) OR status='sending' OR (status='failed' AND "
           "(reason LIKE 'uncertain%' OR reason LIKE 'interrupted%')))")

TEMPLATE = {
    "name": "Thank everyone who views the next story",
    "stories": {"mode": "next"},
    "audience": {"mode": "all"},
    "scope": "contacts",
    "trigger": "view",
    "action": {"type": "dm", "text": "Hi {first_name}! Thanks for watching 🙌"},
    "limits": {"per_day": 20, "total": 100},
}


# ── spec ───────────────────────────────────────────────────────────────────

def _part(spec: dict, name: str, default: dict, choices: tuple) -> dict:
    """stories, audience or action of the spec. A key the rule would silently ignore is an error."""
    part = default if spec.get(name) is None else spec[name]
    pick = "type" if name == "action" else "mode"
    if not isinstance(part, dict) or part.get(pick) not in choices:
        raise SystemExit(f"{name}.{pick} must be one of {choices}")
    known = PART_KEYS[name][part[pick]]
    for key in part:
        if key != pick and key not in known:
            raise SystemExit(f"{name}.{key} is not used with {name}.{pick} = {part[pick]}"
                             + (f" (it takes: {', '.join(known)})" if known else ""))
    return dict(part)


def _strings(value, path: str) -> list[str]:
    if not isinstance(value, list) or not value or not all(isinstance(x, str) and x.strip() for x in value):
        raise SystemExit(f'{path} must be a list of texts, e.g. ["…"]')
    return value


def plain_emoji(reaction: str) -> str:
    """❤️ typed on a phone carries an invisible variation selector; Telegram reports the bare ❤."""
    return str(reaction).replace("\ufe0f", "").strip()


def normalize(spec: dict, cfg: dict) -> dict:
    if not isinstance(spec, dict):
        raise SystemExit("rule spec must be a JSON object")
    for key in spec:
        if key not in SPEC_KEYS:
            raise SystemExit(f"unknown key {key!r} in the rule (known: {', '.join(SPEC_KEYS)})")
    limits = {} if spec.get("limits") is None else spec["limits"]
    if not isinstance(limits, dict):
        raise SystemExit('limits must be an object, e.g. {"per_day": 20, "total": 100}')
    out = {
        "name": str(spec.get("name") or "rule").strip()[:80],
        "stories": _part(spec, "stories", {"mode": "next"}, STORY_MODES),
        "audience": _part(spec, "audience", {"mode": "all"}, AUDIENCE_MODES),
        "scope": spec.get("scope") or cfg.get("autoresponder", {}).get("default_scope", "contacts"),
        "trigger": spec.get("trigger") or "view",
        "action": _part(spec, "action", {}, ACTIONS),
        "limits": dict(limits),
    }
    for key, value in limits.items():
        if key not in ("per_day", "total"):
            raise SystemExit(f"limits.{key} is unknown (known: per_day, total)")
        if not isinstance(value, int) or isinstance(value, bool) or value < 1:
            raise SystemExit(f"limits.{key} must be a whole number above 0, without quotes (now: {value!r})")
    if spec.get("delay_s") is not None:
        if not config.is_delay(spec["delay_s"]):
            raise SystemExit("delay_s must be exactly two numbers — the shortest and the longest delay in seconds, "
                             "e.g. [60, 60]")
        out["delay_s"] = [int(x) for x in spec["delay_s"]]
    if spec.get("valid_until") is not None:
        try:
            out["valid_until"] = datetime.strptime(spec["valid_until"], "%Y-%m-%d").strftime("%Y-%m-%d")
        except (TypeError, ValueError):
            raise SystemExit(f"valid_until must be a date like 2026-12-31 (now: {spec['valid_until']!r})") from None
    st, au = out["stories"], out["audience"]
    if st.get("peer", "me") not in ("me", "self", None):
        raise SystemExit("stories.peer: rules work on your own stories only (channel viewers are never listed)")
    if st["mode"] == "ids":
        ids = st.get("ids")
        if not isinstance(ids, list) or not ids or not all(str(x).isdigit() for x in ids):
            raise SystemExit("stories.ids must be a list of story ids, e.g. [221, 222]")
        st["ids"] = sorted(int(x) for x in ids)
    if st["mode"] == "tag" and not (isinstance(st.get("tag"), str) and st["tag"].strip()):
        raise SystemExit("stories.tag is required for mode=tag")
    if au["mode"] == "users":
        users = au.get("users")
        if not isinstance(users, list) or not users or not all(
                str(u).strip() and isinstance(u, (str, int)) and not isinstance(u, bool) for u in users):
            raise SystemExit('audience.users must be a list, e.g. ["@ann", 12345]')
        au["users"] = [str(u).strip() for u in users]
    if au["mode"] == "segment" and not (isinstance(au.get("segment"), str) and au["segment"]):
        raise SystemExit("audience.segment is required for mode=segment")
    if au["mode"] == "reacted" and au.get("reactions"):
        au["reactions"] = [plain_emoji(r) for r in _strings(au["reactions"], "audience.reactions")]
    if au["mode"] == "status":
        from .analytics import STATUS_ORDER
        if any(s not in STATUS_ORDER for s in _strings(au.get("status"), "audience.status")):
            raise SystemExit(f"audience.status: use {', '.join(STATUS_ORDER)}")
    if out["scope"] not in SCOPES:
        raise SystemExit(f"scope must be one of {SCOPES}")
    if out["trigger"] not in TRIGGERS:
        raise SystemExit(f"trigger must be one of {TRIGGERS}")
    if au["mode"] == "reacted" and out["trigger"] != "reaction":
        raise SystemExit('audience.mode = reacted needs "trigger": "reaction" — a view (or a reply) comes before the '
                         "reaction, so this rule would miss almost everybody")
    a = out["action"]
    if a["type"] == "dm":
        if not a.get("variants") and not a.get("text"):
            raise SystemExit("action.text (or action.variants) is required for a dm rule")
        variants = _strings(a.get("variants") or [a["text"]], "action.variants")
        if any(len(v) > 4000 for v in variants):
            raise SystemExit("a message is longer than 4000 characters")
        a["variants"] = variants
        a.pop("text", None)
    if a["type"] == "segment" and not (isinstance(a.get("segment"), str) and a["segment"]):
        raise SystemExit("action.segment is required")
    if not isinstance(spec.get("include_seen", False), bool):
        raise SystemExit("include_seen must be true or false, without quotes")
    if spec.get("include_seen"):
        if out["stories"]["mode"] != "ids":
            raise SystemExit("include_seen needs stories.mode = ids: it writes to the people who already viewed the "
                             "stories named by id")
        out["include_seen"] = True     # only when set: the digest of every older rule stays the same
    return out


def digest(spec: dict) -> str:
    return hashlib.sha256(json.dumps(spec, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()[:12]


def load_spec(args) -> dict:
    if args.file:
        with open(args.file, encoding="utf-8") as fh:
            return json.load(fh)
    if args.json:
        return json.loads(args.json)
    raise SystemExit("pass the rule as --json '{…}' or --file spec.json (see `rule template`)")


def _resolve_users(con, refs, strict: bool = True) -> list[int]:
    """@names and ids → ids. strict=False skips @names nobody in the database has yet: a rule may name
    a person who has never viewed a story — they match by username the moment they first do."""
    ids = []
    for ref in refs:
        ref = str(ref).strip()
        if ref.lstrip("-").isdigit():
            ids.append(int(ref))
            continue
        uid = user_by_username(con, ref)
        if uid is None:
            if strict:
                raise SystemExit(f"{ref}: not in the database yet (they must have viewed a story at least once)")
            continue
        ids.append(uid)
    return ids


def unseen_users(con, refs) -> list[str]:
    """The @names of a rule that nobody in the database has yet."""
    return [str(r).strip() for r in refs
            if not str(r).strip().lstrip("-").isdigit() and user_by_username(con, r) is None]


# ── matching ───────────────────────────────────────────────────────────────

def _story_matches(con, rule, spec, peer_id, story_id) -> bool:
    st = spec["stories"]
    if st.get("peer", "me") not in ("me", "self", None) and peer_id == db.owner_id(con):
        return False
    mode = st["mode"]
    if mode == "all":
        return True
    if mode == "ids":
        return story_id in st["ids"]
    if mode == "next":
        return rule["bound_story_id"] == story_id
    if mode == "tag":
        row = con.execute("SELECT caption FROM stories WHERE peer_id=? AND story_id=?", (peer_id, story_id)).fetchone()
        return bool(row and row[0] and st["tag"].lower() in row[0].lower())
    return False


def _audience_matches(con, spec, user_id, event) -> bool:
    a = spec["audience"]
    mode = a["mode"]
    if mode == "all":
        return True
    if mode == "users":
        # the viewer's profile is stored before the event, so a first-time viewer resolves here
        return user_id in _resolve_users(con, a["users"], strict=False)
    if mode == "segment":
        return user_id in segment_members(con, a["segment"])
    if mode == "reacted":
        r = event.get("reaction")
        wanted = {plain_emoji(x) for x in a.get("reactions") or []}
        return bool(r) and (not wanted or plain_emoji(r) in wanted)
    if mode == "new":
        first = con.execute("SELECT MIN(first_viewed_at) FROM views WHERE user_id=? AND peer_id=?",
                            (user_id, event["peer_id"])).fetchone()[0]
        return first is not None and first >= (event.get("viewed_at") or 0) - 60
    if mode == "status":
        from . import analytics
        wanted = set(a.get("status") or [])
        for p in analytics.people(con, event["peer_id"]):
            if p["user_id"] == user_id:
                return p["status"] in wanted
        return False
    return False


def nick_of(ref) -> str:
    """@Name, name or a t.me/Name link → name."""
    ref = re.sub(r"^(?:https?://)?(?:www\.)?(?:t|telegram)\.me/", "", str(ref).strip(), flags=re.IGNORECASE)
    return re.split(r"[/?#]", ref)[0].lstrip("@").lower()


def user_by_username(con, ref: str) -> int | None:
    """@name → user id, matching the main username and every active collectible username."""
    name = nick_of(ref)
    if not name:
        return None
    row = con.execute("SELECT user_id FROM people WHERE lower(username)=?", (name,)).fetchone()
    if row:
        return int(row[0])
    for uid, raw in con.execute("SELECT user_id, usernames FROM people WHERE usernames LIKE ?", (f'%"{name}"%',)):
        try:
            if name in {u.lower() for u in json.loads(raw or "[]")}:
                return int(uid)
        except ValueError:
            continue
    return None


def named(con, spec: dict, user_id: int) -> bool:
    """The rule names this person (audience.users): the owner chose them himself, by name."""
    a = spec.get("audience") or {}
    return a.get("mode") == "users" and user_id in _resolve_users(con, a.get("users") or [], strict=False)


def _protected(con, ref) -> set:
    """One entry of never_message / only_when_named → ids. A username also stands for whoever had it before:
    a person who changed it stays protected (and so does the next holder of the name)."""
    ref = str(ref).strip()
    if ref.lstrip("-").isdigit():
        return {int(ref)}
    out = {r[0] for r in con.execute("SELECT user_id FROM people_history WHERE field='username' AND lower(old)=?",
                                     (nick_of(ref),))}
    uid = user_by_username(con, ref)
    return out if uid is None else out | {uid}


def _never(cfg, con, key: str = "never_message") -> set:
    """never_message / only_when_named → ids. An @name nobody in the database has yet resolves later, when
    that person shows up — precheck runs it again for every message, so the list is never skipped once they
    are known."""
    refs = cfg.get("autoresponder", {}).get(key) or []
    return set().union(*(_protected(con, r) for r in refs))


def unmatched_entries(cfg, con) -> list[str]:
    """Entries of the two protection lists that stand for nobody in the database: a typo protects no one."""
    known = {r[0] for r in con.execute("SELECT user_id FROM people")}
    return [f"{key}: {ref}" for key in ("never_message", "only_when_named")
            for ref in cfg.get("autoresponder", {}).get(key) or [] if not _protected(con, ref) & known]


def precheck(con, cfg, spec, user_id: int) -> str | None:
    """Cheap, offline exclusions. Returns a skip reason or None.

    Rules that only notify the owner or fill a segment write to nobody, so the
    scope / cooldown / paid-message guards do not apply to them.
    """
    owner = db.owner_id(con)
    if user_id == owner:
        return "owner"
    p = con.execute("SELECT * FROM people WHERE user_id=?", (user_id,)).fetchone()
    if spec.get("action", {}).get("type") != "dm":
        return None if p is not None else "unknown_user"
    if user_id in _never(cfg, con):
        return "never_message"
    by_name = named(con, spec, user_id)
    if not by_name and user_id in _never(cfg, con, "only_when_named"):
        return "only_when_named"     # family and the like: only a rule that names them writes to them
    if p is None:
        return "unknown_user"
    if p["bot"]:
        return "bot"
    if p["deleted"]:
        return "deleted"
    if (p["paid_stars"] or 0) > 0:
        return "paid_messages"
    if spec["scope"] == "contacts" and not p["is_contact"]:
        return "scope_contacts"
    blocked = con.execute("SELECT 1 FROM views WHERE user_id=? AND (blocked=1 OR hidden_from=1) LIMIT 1",
                          (user_id,)).fetchone()
    if blocked:
        return "you_blocked_them"        # both flags are the owner's own choice (tg.view_item)
    cd = int(cfg.get("autoresponder", {}).get("cooldown_days", 7)) * 86400
    recent = con.execute(f"SELECT 1 FROM deliveries WHERE user_id=? AND {REACHED} AND "
                         "COALESCE(sent_at, created_at)>? LIMIT 1", (user_id, db.now() - cd)).fetchone()
    if recent and not by_name:       # a message the owner addressed to this person himself is not spam
        return "cooldown"
    return None


def _in_quiet(cfg, ts: int) -> datetime | None:
    """If ts falls into quiet hours, return the moment they end."""
    qh = cfg.get("autoresponder", {}).get("quiet_hours") or []
    if len(qh) != 2:
        return None
    tz = config.get_tz(cfg)
    dt = datetime.fromtimestamp(ts, tz)
    (sh, sm), (eh, em) = [tuple(int(x) for x in s.split(":")) for s in qh]
    start = dt.replace(hour=sh, minute=sm, second=0, microsecond=0)
    end = dt.replace(hour=eh, minute=em, second=0, microsecond=0)
    if (sh, sm) <= (eh, em):
        return end if start <= dt < end else None
    if dt >= start:
        return end + timedelta(days=1)
    if dt < end:
        return end
    return None


def expired(cfg, spec) -> bool:
    """The last day of the rule (`valid_until`) is over."""
    day = spec.get("valid_until")
    return bool(day) and datetime.fromtimestamp(db.now(), config.get_tz(cfg)).strftime("%Y-%m-%d") > str(day)[:10]


def delay_range(cfg, spec) -> tuple[int, int]:
    """The delay of a rule in seconds, never shorter than min_delay_s."""
    ar = cfg.get("autoresponder", {})
    lo, hi = spec.get("delay_s") or ar.get("delay_s") or [120, 360]
    lo = max(int(ar.get("min_delay_s", 30)), int(lo))
    return lo, max(lo, int(hi))


def due_time(cfg, spec, ts: int | None = None) -> int:
    lo, hi = delay_range(cfg, spec)
    due = (ts or db.now()) + random.randint(lo, hi)
    end = _in_quiet(cfg, due)
    if end is not None:
        due = int(end.timestamp()) + random.randint(0, 900)
    return due


def add_delivery(con, cfg, rule, spec, user_id: int, peer_id: int, story_id: int, status: str,
                 reason: str | None = None) -> int:
    """One person for one rule. Filling a segment writes to nobody, so it is done at once, without the delay
    and quiet hours of messages: the next story may come seconds later, and its rule looks into the segment."""
    if status == "queued" and spec["action"]["type"] == "segment":
        add_to_segment(con, spec["action"]["segment"], user_id)
        status, reason = "sent", "segment"
    variants = spec["action"].get("variants") or [""]
    return con.execute(
        "INSERT OR IGNORE INTO deliveries(rule_id,user_id,peer_id,story_id,status,reason,variant,created_at,"
        "due_at,rule_digest) VALUES(?,?,?,?,?,?,?,?,?,?)",
        (rule["id"], user_id, peer_id, story_id, status, reason, user_id % len(variants), db.now(),
         due_time(cfg, spec) if status == "queued" else None, rule["digest"])).rowcount


class Engine:
    """Turns collector events into deliveries (queued for active rules, shadow for shadow rules)."""

    def __init__(self, con, cfg):
        self.con = con
        self.cfg = cfg

    def rules(self, statuses=("active", "shadow")):
        q = f"SELECT * FROM rules WHERE status IN ({','.join('?' * len(statuses))})"
        return self.con.execute(q, statuses).fetchall()

    def on_event(self, kind: str, row: dict) -> int:
        if kind == "story":
            self._bind_next(row)
            return 0
        trigger = {"view": "view", "view_changed": "reaction", "reply": "reply"}.get(kind)
        if trigger is None:
            return 0
        if trigger == "reaction" and not row.get("reaction"):
            return 0
        # A view is found when the list is read, not when it happens: after a downtime the final read or a
        # table can bring up views of yesterday. A message a day after the view reads as surveillance —
        # an event older than max_event_age_h when it is found wakes no rule.
        at = int(row.get("viewed_at") or 0)
        max_age = float(self.cfg.get("autoresponder", {}).get("max_event_age_h", 24) or 0) * 3600
        if trigger == "reaction":
            if not row.get("reaction_changed", True):
                return 0             # the viewer came back; the reaction is the old one
            # Telegram gives the date of the view only. A reaction happened between the last read of the whole
            # list and now — so now, unless that read is too long ago (a downtime) to call the reaction fresh.
            read = self.con.execute("SELECT full_synced FROM stories WHERE peer_id=? AND story_id=?",
                                    (row["peer_id"], row["story_id"])).fetchone()
            if not (read and read[0]) or db.now() - read[0] <= (max_age or 86400):
                at = db.now()
        if max_age and at and db.now() - at > max_age:
            return 0
        made = 0
        for rule in self.rules():
            try:
                made += self._apply(rule, trigger, row, at)
            except (TypeError, ValueError, KeyError) as exc:   # saved before the spec was checked strictly
                log.warning("rule %s paused, its spec is broken: %s: %s", rule["id"], type(exc).__name__, exc)
                self.con.execute("UPDATE rules SET status='paused', paused_reason=? WHERE id=?",
                                 (f"the rule is broken ({exc}) — fix it with `rule update`", rule["id"]))
        return made

    def _apply(self, rule, trigger: str, row: dict, at: int) -> int:
        # an active rule answers what happened after it was activated, not views of before that were
        # read only now (at the hourly pace up to an hour of them)
        if rule["status"] == "active" and rule["activated_at"] and at and at < rule["activated_at"]:
            return 0
        spec = json.loads(rule["spec"])
        if expired(self.cfg, spec):
            return 0
        want = spec["trigger"]
        # a viewer who reacted at once arrives as a "view" with a reaction
        if not (want == trigger or (want == "reaction" and trigger == "view" and row.get("reaction"))):
            return 0
        if not _story_matches(self.con, rule, spec, row["peer_id"], row["story_id"]):
            return 0
        if not _audience_matches(self.con, spec, row["user_id"], row):
            return 0
        exists = self.con.execute("SELECT 1 FROM deliveries WHERE rule_id=? AND user_id=?",
                                  (rule["id"], row["user_id"])).fetchone()
        if exists:
            return 0
        reason = precheck(self.con, self.cfg, spec, row["user_id"])
        if not reason and rule["status"] == "active" and spec["action"]["type"] == "dm" and \
                str(db.get_state(self.con, "kill_switch", "0")) == "1":
            reason = "stopped"       # queued, it would go out after `start`, about a view from the stop
        status = "shadow" if rule["status"] == "shadow" else ("skipped" if reason else "queued")
        add_delivery(self.con, self.cfg, rule, spec, row["user_id"], row["peer_id"], row["story_id"], status, reason)
        return 1

    def _bind_next(self, story_row: dict) -> None:
        """«The next story» means the next one after ACTIVATION: a shadow rule never binds, so a story
        posted while the owner was still looking at the preview does not become the target."""
        for rule in self.con.execute("SELECT * FROM rules WHERE status='active' AND bound_story_id IS NULL"):
            spec = json.loads(rule["spec"])
            if spec["stories"]["mode"] != "next":
                continue
            since = rule["activated_at"] or 0
            if (story_row.get("posted_at") or 0) >= since and story_row.get("peer_id") == db.owner_id(self.con):
                self.con.execute("UPDATE rules SET bound_story_id=? WHERE id=?", (story_row["story_id"], rule["id"]))


# ── segments ───────────────────────────────────────────────────────────────

def segment_members(con, name: str) -> set:
    seg = con.execute("SELECT * FROM segments WHERE name=?", (name,)).fetchone()
    if seg is None:
        return set()
    kind = seg["kind"]
    if kind in ("static", "chat"):   # chat: the member list the service reads from Telegram
        return {r[0] for r in con.execute("SELECT user_id FROM segment_members WHERE segment=?", (name,))}
    if kind == "contacts":
        return {r[0] for r in con.execute("SELECT user_id FROM people WHERE is_contact=1")}
    if kind == "mutual":
        return {r[0] for r in con.execute("SELECT user_id FROM people WHERE mutual=1")}
    if kind == "close_friends":
        return {r[0] for r in con.execute("SELECT user_id FROM people WHERE close_friend=1")}
    if kind == "status":
        from . import analytics
        return {p["user_id"] for p in analytics.people(con, db.owner_id(con)) if p["status"] == seg["source"]}
    return set()


def add_to_segment(con, name: str, user_id: int) -> None:
    # a rule may fill a segment nobody created by hand; without its row the segment would look
    # empty to the rule that targets it, and that rule would quietly match no one
    con.execute("INSERT OR IGNORE INTO segments(name,kind,created_at) VALUES(?,'static',?)", (name, db.now()))
    con.execute("INSERT OR IGNORE INTO segment_members(segment,user_id,added_at) VALUES(?,?,?)",
                (name, user_id, db.now()))


def chat_note(con, name: str) -> str:
    """«chat "Title", 39 people, list of 14:05» — or the error of the last read."""
    from . import chats
    i = chats.info(con, name)
    when = datetime.fromtimestamp(i["refreshed_at"]).strftime("%d.%m %H:%M") if i.get("refreshed_at") else "never"
    out = f"chat {i.get('title') or '?'!r}, {len(segment_members(con, name))} people, list read {when}"
    if i.get("error"):
        out += f"; last read FAILED: {i['error']}"
    return out


def _refresh_chats(cfg, con, names=None) -> int:
    import asyncio

    from . import chats, tg

    async def go():
        client = await tg.connect(cfg)
        try:
            return await chats.refresh_all(tg.Api(client), con, names)
        finally:
            await client.disconnect()

    results = asyncio.run(go())
    if not results:
        print("no chat segments")
    for name, data in results:
        print(f"segment {name}: {chat_note(con, name)}")
    return 1 if any(d.get("error") for _, d in results) else 0


def segment_cli(cfg, args) -> int:
    con = db.connect(create=False)
    a = args.action
    if a == "list":
        for s in con.execute("SELECT * FROM segments ORDER BY name"):
            if s["kind"] == "chat":
                print(f"{s['name']}\tchat:{s['source']}\t{chat_note(con, s['name'])}")
                continue
            print(f"{s['name']}\t{s['kind']}{(':' + s['source']) if s['source'] else ''}\t"
                  f"{len(segment_members(con, s['name']))} people")
        return 0
    if a == "refresh":
        return _refresh_chats(cfg, con, [args.name] if args.name else None)
    if not args.name:
        raise SystemExit("segment name is required")
    if a == "create":
        source = args.source
        if args.kind == "chat":
            from . import chats
            source = chats.normalize_source(args.source)
        con.execute("INSERT INTO segments(name,kind,source,created_at) VALUES(?,?,?,?)",
                    (args.name, args.kind, source, db.now()))
        if args.kind == "chat":
            code = _refresh_chats(cfg, con, [args.name])
            if code:
                print("The segment is kept; fix the cause and run `segment refresh " + args.name + "`.")
            return code
        if args.members:
            for uid in _resolve_users(con, args.members):
                con.execute("INSERT OR IGNORE INTO segment_members(segment,user_id,added_at) VALUES(?,?,?)",
                            (args.name, uid, db.now()))
        print(f"segment {args.name}: {len(segment_members(con, args.name))} people")
        return 0
    if a in ("add", "remove"):
        seg = con.execute("SELECT kind FROM segments WHERE name=?", (args.name,)).fetchone()
        if seg is None or seg[0] != "static":
            raise SystemExit("only static segments take members")
        for uid in _resolve_users(con, args.members):
            if a == "add":
                con.execute("INSERT OR IGNORE INTO segment_members(segment,user_id,added_at) VALUES(?,?,?)",
                            (args.name, uid, db.now()))
            else:
                con.execute("DELETE FROM segment_members WHERE segment=? AND user_id=?", (args.name, uid))
        print(f"segment {args.name}: {len(segment_members(con, args.name))} people")
        return 0
    if a == "show":
        ids = segment_members(con, args.name)
        for uid in sorted(ids):
            p = con.execute("SELECT first_name,last_name,username FROM people WHERE user_id=?", (uid,)).fetchone()
            name = " ".join(x for x in ((p["first_name"], p["last_name"]) if p else ()) if x)
            print(f"{uid}\t{name}\t{('@' + p['username']) if p and p['username'] else ''}")
        return 0
    if a == "delete":
        con.execute("DELETE FROM segment_members WHERE segment=?", (args.name,))
        con.execute("DELETE FROM segments WHERE name=?", (args.name,))
        con.execute("DELETE FROM state WHERE k=?", (f"chat_segment:{args.name}",))
        print("deleted")
        # a new segment under the same name may be other people: the owner confirms the rule again
        for rule in con.execute("SELECT * FROM rules WHERE status='active' AND "
                                "json_extract(spec,'$.audience.segment')=?", (args.name,)).fetchall():
            con.execute("UPDATE rules SET status='paused', paused_reason=? WHERE id=?",
                        (f"its segment {args.name!r} was deleted", rule["id"]))
            n = _drop_queue(con, rule["id"], "segment deleted")
            print(f"rule {rule['id']} «{rule['name']}» wrote to this segment — paused, {n} queued message(s) cancelled")
        return 0
    return 1


# ── rule CLI ───────────────────────────────────────────────────────────────

def _summary(con, cfg, rule) -> str:
    spec = json.loads(rule["spec"])
    st, au, ac = spec["stories"], spec["audience"], spec["action"]
    stories = {"ids": f"stories {st.get('ids')}", "next": "the next story you post"
               + (f" (bound: {rule['bound_story_id']})" if rule["bound_story_id"] else ""),
               "tag": f"stories whose caption contains {st.get('tag')!r}", "all": "every story"}[st["mode"]]
    unseen = unseen_users(con, au.get("users", [])) if au["mode"] == "users" else []
    seg = con.execute("SELECT kind FROM segments WHERE name=?", (au.get("segment"),)).fetchone() \
        if au["mode"] == "segment" else None
    if au["mode"] != "segment":
        seg_text = ""
    elif seg is None:
        seg_text = f"segment {au.get('segment')!r} (does not exist yet — matches nobody)"
    elif seg["kind"] == "chat":
        seg_text = (f"members of the chat — segment {au.get('segment')!r}: {chat_note(con, au['segment'])}; "
                    "each one checked with Telegram again right before a message")
    else:
        seg_text = f"segment {au.get('segment')!r}"
    audience = {"all": "everyone", "users": f"only {', '.join(au.get('users', []))}"
                + (f" ({', '.join(unseen)}: no views yet — matched by username at the first one)" if unseen else ""),
                "segment": seg_text, "reacted": "people who reacted"
                + (f" with {''.join(au.get('reactions') or [])}" if au.get("reactions") else ""),
                "new": "first-time viewers", "status": f"audience status {au.get('status')}"}[au["mode"]]
    scope = {"contacts": "your contacts only", "dialog": "people who have written to you before",
             "all": "anyone (strangers included)"}[spec["scope"]]
    lines = [f"Rule {rule['id']} — {spec['name']} [{rule['status']}]",
             f"  when: {spec['trigger']} on {stories}"
             + (" — also to the people who already did it (sent right after activation)"
                if spec.get("include_seen") else ""),
             f"  who:  {audience}" + (f"; limited to {scope}" if ac["type"] == "dm" else "")]
    if ac["type"] == "dm":
        for i, v in enumerate(ac["variants"]):
            lines.append(f"  sends{f' (variant {i + 1})' if len(ac['variants']) > 1 else ''}: {v}")
    elif ac["type"] == "notify":
        lines.append("  action: notify you (no message to the viewer)")
    else:
        lines.append(f"  action: add to segment {ac['segment']!r}")
    if spec.get("valid_until"):
        lines.append(f"  valid until: {spec['valid_until']}"
                     + (" — that day is over, the rule does nothing" if expired(cfg, spec) else ", that day included"))
    lim = spec.get("limits") or {}
    ar = cfg.get("autoresponder", {})
    timing = f"delay {spec.get('delay_s') or ar.get('delay_s')} s; quiet hours {ar.get('quiet_hours')}"
    if ac["type"] == "dm":
        lines.append(f"  limits: rule {lim.get('per_day', '—')}/day, {lim.get('total', '—')} total; account "
                     f"{ar.get('caps', {}).get(spec['scope'])}/day for scope {spec['scope']}, "
                     f"{ar.get('caps', {}).get('per_hour')}/hour; {timing}")
    elif ac["type"] == "notify":
        lines.append(f"  limits: none, works with the autoresponder off; {timing}")
    else:
        lines.append("  limits: none, works with the autoresponder off; no delay, no quiet hours")
    counts = dict(con.execute("SELECT status, COUNT(*) FROM deliveries WHERE rule_id=? GROUP BY status",
                              (rule["id"],)).fetchall())
    if counts:
        kinds = dict(con.execute("SELECT reply_kind, COUNT(*) FROM deliveries WHERE rule_id=? AND replied_at IS NOT "
                                 "NULL GROUP BY reply_kind", (rule["id"],)).fetchall())
        lines.append("  deliveries: " + ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
                     + (f"; replied to it {kinds.get('direct', 0)}, wrote within 7 days after it "
                        f"{kinds.get('after', 0)}" if counts.get("sent") else ""))
    if rule["paused_reason"]:
        lines.append(f"  paused: {rule['paused_reason']}")
    return "\n".join(lines)


def collected_events(con, spec: dict, peer_id: int, story_id: int) -> list[dict]:
    """The already collected events this rule's trigger reacts to, in the shape the live engine gets them:
    replies for `reply` (a reply counts even when its view was never listed), views with a reaction for
    `reaction`, views for `view`."""
    if spec["trigger"] == "reply":
        return [dict(r) for r in con.execute(
            "SELECT peer_id, story_id, user_id, MIN(at) AS viewed_at FROM story_replies WHERE peer_id=? AND "
            "story_id=? GROUP BY user_id ORDER BY viewed_at", (peer_id, story_id))]
    rows = [dict(v) for v in con.execute("SELECT * FROM views WHERE peer_id=? AND story_id=? "
                                         "ORDER BY first_viewed_at", (peer_id, story_id))]
    return [v for v in rows if v.get("reaction")] if spec["trigger"] == "reaction" else rows


EVENT_WORD = {"view": "views", "reaction": "reactions", "reply": "replies"}


def simulate(con, cfg, rule) -> dict:
    """Who would match among the already collected events of the targeted stories (no sending): replies for a
    reply rule, reactions for a reaction rule, views for a view rule. People the rule is final for (FINAL) are
    left out as `already_handled`, exactly as at the activation. `would_send` passes the offline checks;
    limits, quiet hours and the checks made right before a message (a fresh profile, chat membership) can still
    hold some back."""
    spec = json.loads(rule["spec"])
    owner = db.owner_id(con)
    st = spec["stories"]
    if st["mode"] == "ids":
        ids = st["ids"]
    elif st["mode"] == "next":
        ids = [rule["bound_story_id"]] if rule["bound_story_id"] else []
    else:
        ids = [r[0] for r in con.execute("SELECT story_id FROM stories WHERE peer_id=? ORDER BY posted_at DESC "
                                         "LIMIT 5", (owner,))]
    match, targets, reasons = [], [], {}
    handled = {r[0] for r in con.execute(f"SELECT user_id FROM deliveries WHERE rule_id=? AND status IN {FINAL}",
                                         (rule["id"],))}
    seen, outside, events = set(), set(), 0
    for sid in ids:
        if not _story_matches(con, rule, spec, owner, sid):
            continue
        for v in collected_events(con, spec, owner, sid):
            events += 1
            if v["user_id"] in seen:
                continue
            if not _audience_matches(con, spec, v["user_id"], v):
                outside.add(v["user_id"])
                continue
            seen.add(v["user_id"])
            r = "already_handled" if v["user_id"] in handled else precheck(con, cfg, spec, v["user_id"])
            if r:
                reasons[r] = reasons.get(r, 0) + 1
            else:
                match.append(v["user_id"])
                targets.append((v["user_id"], sid))
    outside -= seen
    if outside:
        reasons["not_in_audience"] = len(outside)
    return {"stories": ids, "events": events, "event": EVENT_WORD.get(spec["trigger"], "views"),
            "would_send": match, "targets": targets, "excluded": reasons}


def queue_seen(con, cfg, rule) -> int:
    """include_seen: at the activation, the people who already viewed (reacted, replied to) the stories named
    by id are queued as if their event came now. Every guard of the sender still holds: limits, quiet hours,
    the kill switch, a fresh profile right before the message. Returns how many were queued (for a segment
    rule: added)."""
    spec = json.loads(rule["spec"])
    if not spec.get("include_seen"):
        return 0
    owner = db.owner_id(con)
    return sum(add_delivery(con, cfg, rule, spec, uid, owner, sid, "queued")
               for uid, sid in simulate(con, cfg, rule)["targets"])


def _drop_queue(con, rule_id: int, reason: str, also_shadow: bool = False) -> int:
    """Queued messages never outlive a change of the rule; shadow records are reset on a new spec."""
    n = con.execute("UPDATE deliveries SET status='skipped', reason=? WHERE rule_id=? AND status='queued'",
                    (reason, rule_id)).rowcount
    if also_shadow:
        con.execute("DELETE FROM deliveries WHERE rule_id=? AND status='shadow'", (rule_id,))
    return n


def _preview(con, cfg, rule) -> None:
    from .sender import render
    spec = json.loads(rule["spec"])
    kind, ar = spec["action"]["type"], cfg.get("autoresponder", {})
    sim = simulate(con, cfg, rule)
    n = len(sim["would_send"])
    if sim["stories"]:
        would = {"dm": f"would send to {n}", "notify": f"would notify you about {n}", "segment": f"would add {n}"}
        print(f"  on {sim['events']} already collected {sim['event']} of {sim['stories']}: {would[kind]}"
              + (", excluded: " + ", ".join(f"{k} {v}" for k, v in sim["excluded"].items())
                 if sim["excluded"] else ""))
    if spec.get("include_seen") and n:
        now = {"dm": f"{n} message(s) to the people", "notify": f"{n} notification(s) to you about the people",
               "segment": f"{n} added to the segment: the people"}
        print(f"  on activation: {now[kind]} who already did it")
    if kind != "dm":
        return
    if n and not spec.get("include_seen") and spec["stories"]["mode"] == "ids":
        print("  NOTE: people who already did it get nothing — add \"include_seen\": true to write to them too")
    variants = spec["action"]["variants"]
    if any("{first_name}" in v or "{name}" in v for v in variants):
        print("  NOTE: the name is what Telegram gives this account: for a contact, as saved in your address book."
              + (" The text as they would get it:" if n else ""))
        for uid in sim["would_send"][:3]:
            p = con.execute("SELECT * FROM people WHERE user_id=?", (uid,)).fetchone()
            print(f"    {'@' + p['username'] if p['username'] else uid}: {render(variants[uid % len(variants)], p)}")
    unmatched = unmatched_entries(cfg, con)
    if unmatched:
        print("  NOTE: these protection entries match nobody the service knows, check the spelling: "
              + ", ".join(unmatched))
    for error in cfg.get("config_errors") or []:
        print(f"  NOTE: nothing is sent until the config is fixed — {error}")
    if not ar.get("enabled"):
        print("  NOTE: autoresponder.enabled is false in the config — even an active rule sends nothing.")
    if str(db.get_state(con, "kill_switch", "0")) == "1":
        print("  NOTE: everything is stopped (`stories.py stop`) — run `stories.py start` before the activation.")


def cli(cfg, args) -> int:
    con = db.connect(create=False)
    a = args.action
    if a == "template":
        print(json.dumps(TEMPLATE, ensure_ascii=False, indent=2))
        return 0
    if a == "list":
        for r in con.execute("SELECT * FROM rules ORDER BY id"):
            print(_summary(con, cfg, r))
        return 0
    if a == "create":
        spec = normalize(load_spec(args), cfg)
        now = db.now()
        cur = con.execute("INSERT INTO rules(name,status,spec,digest,created_at,updated_at) VALUES(?,?,?,?,?,?)",
                          (spec["name"], "shadow", db.dumps(spec), digest(spec), now, now))
        rule = con.execute("SELECT * FROM rules WHERE id=?", (cur.lastrowid,)).fetchone()
        print(_summary(con, cfg, rule))
        print("Created in SHADOW mode: it records who would get the message and sends nothing. "
              f"Next: `rule preview {rule['id']}`.")
        return 0
    if args.id is None:
        raise SystemExit("rule id is required")
    rule = con.execute("SELECT * FROM rules WHERE id=?", (args.id,)).fetchone()
    if rule is None:
        raise SystemExit(f"no rule {args.id}")
    if rule["status"] == "done" and a not in ("show", "delete"):
        raise SystemExit(f"rule {args.id} was deleted — create a new one")
    if a in ("preview", "activate"):
        try:
            normalize(json.loads(rule["spec"]), cfg)     # it may be saved by a version that checked less
        except SystemExit as exc:
            raise SystemExit(f"rule {args.id} cannot work as it is: {exc}. Fix it with `rule update {args.id}`") from exc
    if a == "show":
        print(_summary(con, cfg, rule))
        for d in con.execute("SELECT d.*, p.first_name, p.last_name, p.username FROM deliveries d LEFT JOIN people p "
                             "ON p.user_id=d.user_id WHERE rule_id=? ORDER BY created_at DESC LIMIT 30", (args.id,)):
            name = " ".join(x for x in (d["first_name"], d["last_name"]) if x)
            print(f"  {d['status']:8} {name} {('@' + d['username']) if d['username'] else ''} "
                  f"story {d['story_id']} {d['reason'] or ''}".rstrip())
        return 0
    if a == "update":
        spec = normalize(load_spec(args), cfg)
        con.execute("UPDATE rules SET name=?, spec=?, digest=?, status='shadow', updated_at=?, activated_at=NULL, "
                    "bound_story_id=NULL WHERE id=?", (spec["name"], db.dumps(spec), digest(spec), db.now(), args.id))
        _drop_queue(con, args.id, "rule changed", also_shadow=True)
        rule = con.execute("SELECT * FROM rules WHERE id=?", (args.id,)).fetchone()
        print(_summary(con, cfg, rule))
        print("Updated — back in SHADOW mode; preview and confirm again to activate.")
        return 0
    if a == "preview":
        print(_summary(con, cfg, rule))
        _preview(con, cfg, rule)
        print(f"To activate exactly this: `rule activate {rule['id']} --confirm {rule['digest']}`")
        return 0
    if a == "activate":
        if args.confirm != rule["digest"]:
            raise SystemExit("confirmation does not match the current rule — run `rule preview` again and show "
                             "the owner what will be sent")
        spec = json.loads(rule["spec"])
        if expired(cfg, spec):
            raise SystemExit(f"the rule was valid until {spec['valid_until']} and that day is over — set a new date with "
                             f"`rule update {args.id}`")
        kind = spec["action"]["type"]
        if kind == "dm":
            if cfg.get("config_errors"):
                raise SystemExit("nothing can be sent until the config is fixed — " + "; ".join(cfg["config_errors"]))
            if not cfg.get("autoresponder", {}).get("enabled"):
                raise SystemExit("autoresponder.enabled is false in the config — the owner switches it on there first")
            if str(db.get_state(con, "kill_switch", "0")) == "1":
                raise SystemExit("everything is stopped (`stories.py stop` or Telegram's anti-spam limit) — when the "
                                 "owner says so, run `stories.py start`, then activate again")
        # One transaction: a crash halfway must not leave an active rule with half of its queue. The digest is
        # checked again inside the write: an update between preview and activation loses
        con.execute("BEGIN IMMEDIATE")
        try:
            cur = con.execute("UPDATE rules SET status='active', activated_at=?, paused_reason=NULL, "
                              "bound_story_id=NULL WHERE id=? AND digest=? AND status IN ('shadow','paused')",
                              (db.now(), args.id, args.confirm))
            if cur.rowcount != 1:
                raise SystemExit("the rule changed or is not in shadow/paused — run `rule preview` again")
            # the owner has just confirmed the rule anew: whoever it skipped or cancelled before is open again
            con.execute(f"DELETE FROM deliveries WHERE rule_id=? AND status NOT IN {FINAL}", (args.id,))
            seen = queue_seen(con, cfg, rule)
            con.execute("COMMIT")
        except BaseException:
            con.execute("ROLLBACK")
            raise
        done = {"dm": f" {seen} message(s) queued for the people who already did it.",
                "notify": f" {seen} notification(s) queued about the people who already did it.",
                "segment": f" {seen} people who already did it added to the segment."}
        print(f"Rule {args.id} is ACTIVE." + (done[kind] if seen else "")
              + " Stop everything at once: `stories.py stop`.")
        return 0
    if a == "shadow":
        con.execute("UPDATE rules SET status='shadow', activated_at=NULL, bound_story_id=NULL WHERE id=?", (args.id,))
        _drop_queue(con, args.id, "rule back in shadow")
        print("shadow")
        return 0
    if a == "pause":
        con.execute("UPDATE rules SET status='paused', paused_reason='by owner' WHERE id=?", (args.id,))
        _drop_queue(con, args.id, "rule paused")
        print("paused")
        return 0
    if a == "delete":
        con.execute("DELETE FROM deliveries WHERE rule_id=? AND status IN ('queued','shadow')", (args.id,))
        con.execute("UPDATE rules SET status='done' WHERE id=?", (args.id,))
        print("done (history of sent messages is kept)")
        return 0
    return 1

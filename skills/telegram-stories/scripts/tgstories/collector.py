"""Collection: live polling of active stories, profile stories, channels, and history import.

Telegram sends no event when someone views a story, so the collector polls:
  every minute     counters of active stories, one request for all of them
  on growth        the viewer list, newest first, until the first row already stored
  every 5 minutes  newly posted stories
  every 30 minutes profile (pinned) stories younger than N days — they keep collecting views
  every 15 minutes channel stories (counts, reactions/reposts; Telegram hides channel viewers)
  after expiry     one last full read of each expired story (finalize_expired)
  every day        the newest page of the archive: stories posted and expired while the service was down
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from pathlib import Path

from . import config, db, pace, tg

log = logging.getLogger("telegram-stories")

SELF = "me"


class Collector:
    def __init__(self, api, con, cfg: dict, owner_id: int, *, on_view=None, sleep=asyncio.sleep):
        self.api = api
        self.con = con
        self.cfg = cfg
        self.owner_id = owner_id
        self.on_view = on_view          # callback(kind, row) for the rules engine
        self.sleep = sleep
        self.poll = cfg.get("poll", {})
        self._last_reaction_refresh: dict = {}
        self._last_full: dict = {}
        self._last_snapshot: dict = {}
        self._channels: dict = {}       # peer_id -> input entity
        self._thumbs_due: list = []      # (story, peer_id) found by the live poll: one thumbnail try each
        self._final_retry_at: dict = {}  # story_id -> when a failed final read may be tried again
        self.live_thumbs = bool(cfg.get("backfill", {}).get("thumbs", True))

    # ── stories ────────────────────────────────────────────────────────────
    def _ingest_users(self, users) -> None:
        for u in users or []:
            row = tg.user_row(u)
            if row:
                db.upsert_person(self.con, row)

    def _ingest_stories(self, items, peer_id: int) -> list[int]:
        ids = []
        # oldest first: the archive comes newest first, and a rule on "the next story" takes the first one it is told of
        for s in sorted(items or [], key=lambda s: int(s.id)):
            row = tg.story_row(s, peer_id)
            if row is None:
                continue
            new = db.upsert_story(self.con, row)
            if new and not row.get("deleted"):
                log.info("new story %s/%s", peer_id, row["story_id"])
                if self.live_thumbs:
                    self._thumbs_due.append((s, peer_id))
                if self.on_view:
                    self.on_view("story", row)
            ids.append(row["story_id"])
        return ids

    async def refresh_active(self, peer=SELF, peer_id: int | None = None) -> list[int]:
        """Currently active (not expired) stories of a peer; an active one Telegram no longer lists is checked
        for deletion."""
        peer_id = peer_id or self.owner_id
        res = await self.api.peer_stories(peer)
        self._ingest_users(getattr(res, "users", None))
        ps = getattr(res, "stories", None)
        items = getattr(ps, "stories", None) or []
        ids = self._ingest_stories(items, peer_id)
        await self.mark_deleted(peer, peer_id, {int(s.id) for s in items})
        await self.fetch_due_thumbs()
        return ids

    async def mark_deleted(self, peer, peer_id: int, listed: set) -> list[int]:
        """Active stories in the database that the list of active stories no longer has. Telegram gives no
        sign of a deletion: the counters of a deleted story come back as 0 and getStoriesByID skips it without
        a word. So the id lookup decides: found — kept; not found — deleted=1, out of the polls and the
        statistics. No answer — nothing is marked."""
        gone = [sid for sid in self.active_ids(peer_id) if sid not in listed]
        if not gone:
            return []
        try:
            res = await self.api.by_id(peer, gone)
        except Exception as exc:  # noqa: BLE001
            if type(exc).__name__ == "FloodWaitError":
                raise
            log.info("deleted-story check skipped: %s", type(exc).__name__)
            return []
        found = {int(s.id) for s in getattr(res, "stories", None) or [] if type(s).__name__ != "StoryItemDeleted"}
        dead = [sid for sid in gone if sid not in found]
        for sid in dead:
            self.con.execute("UPDATE stories SET deleted=1 WHERE peer_id=? AND story_id=?", (peer_id, sid))
            log.info("story %s/%s was deleted", peer_id, sid)
        return dead

    async def catch_up_archive(self, peer=SELF, peer_id: int | None = None) -> list[int]:
        """Stories the live poll never saw: posted and expired while the service was down. The newest page of
        the archive, only the stories not in the database yet (a stored story keeps its own counters). Their
        viewer lists come with the final read (finalize_expired) while Telegram still gives them; their views
        are too old to wake a rule (rules.Engine)."""
        peer_id = peer_id or self.owner_id
        res = await self.api.archive(peer, offset_id=0, limit=100)
        self._ingest_users(getattr(res, "users", None))
        known = {r[0] for r in self.con.execute("SELECT story_id FROM stories WHERE peer_id=?", (peer_id,))}
        ids = self._ingest_stories([s for s in getattr(res, "stories", None) or [] if int(s.id) not in known],
                                   peer_id)
        if ids:
            log.info("found %d story(ies) the live poll missed: %s", len(ids), ids)
        await self.fetch_due_thumbs()
        return ids

    async def refresh_pinned(self, peer=SELF, peer_id: int | None = None) -> list[int]:
        """All profile (pinned) stories, every page — new ones join the 30-minute profile poll."""
        peer_id = peer_id or self.owner_id
        items, offset_id = [], 0
        for _ in range(50):
            res = await self.api.pinned(peer, offset_id=offset_id, limit=100)
            self._ingest_users(getattr(res, "users", None))
            batch = getattr(res, "stories", None) or []
            if not batch:
                break
            items.extend(batch)
            offset_id = min(int(s.id) for s in batch)
            if len(batch) < 100:
                break
            await self.sleep(self.poll.get("page_pause_s", 0.7))
        self._ingest_stories(items, peer_id)
        await self.fetch_due_thumbs()
        return [int(s.id) for s in items]

    def active_ids(self, peer_id: int | None = None) -> list[int]:
        peer_id = peer_id or self.owner_id
        now = db.now()
        rows = self.con.execute("SELECT story_id FROM stories WHERE peer_id=? AND deleted=0 AND expire_at>?",
                                (peer_id, now)).fetchall()
        return [r[0] for r in rows]

    def pinned_recent_ids(self, peer_id: int | None = None) -> list[int]:
        peer_id = peer_id or self.owner_id
        now = db.now()
        age = int(self.poll.get("pinned_max_age_days", 30)) * 86400
        rows = self.con.execute(
            "SELECT story_id FROM stories WHERE peer_id=? AND deleted=0 AND pinned=1 AND expire_at<=? "
            "AND posted_at>?", (peer_id, now, now - age)).fetchall()
        return [r[0] for r in rows]

    def finalize_due(self, peer_id: int | None = None, limit: int = 10) -> list[int]:
        """Expired stories whose final read is still due, the ones closest to losing their list first.
        Telegram keeps the viewer list of an expired story for 24 hours without Premium, for good with it."""
        peer_id = peer_id or self.owner_id
        now = db.now()
        window = pace.final_window(self.con, self.cfg, peer_id)
        rows = self.con.execute(
            "SELECT story_id FROM stories WHERE peer_id=? AND deleted=0 AND finalized_at IS NULL AND expire_at<=? "
            "AND expire_at>? ORDER BY expire_at", (peer_id, now, now - window)).fetchall()
        return [r[0] for r in rows if self._final_retry_at.get(r[0], 0) <= now][:limit]

    async def finalize_expired(self, peer=SELF, peer_id: int | None = None) -> int:
        """One last read of each story that expired: its counters and, for your own stories, the full viewer
        list. Views that came between the last poll and the expiry (up to an hour at the idle pace) are caught
        here; they go through the rules like any other. A story is marked only after its read went through;
        a failed one is tried again in 30 minutes, without holding up the others."""
        peer_id = peer_id or self.owner_id
        ids = self.finalize_due(peer_id)
        if not ids:
            return 0
        now, found = db.now(), 0
        for sid in ids:
            self._last_full[sid] = now       # the full read below replaces the periodic one
        try:
            found += await self.poll_counters(ids, peer=peer, peer_id=peer_id)
        except Exception as exc:  # noqa: BLE001 — the lists matter more than the final counters
            if type(exc).__name__ == "FloodWaitError":
                raise
            log.info("final counters skipped: %s", type(exc).__name__)
        for sid in ids:
            try:
                if peer_id == self.owner_id:
                    found += await self.fetch_views(sid, peer=peer, peer_id=peer_id, full=True)
            except Exception as exc:  # noqa: BLE001
                if type(exc).__name__ == "FloodWaitError":
                    raise
                self._final_retry_at[sid] = db.now() + 1800
                log.warning("final read of story %s failed (%s) — trying again in 30 min", sid, type(exc).__name__)
                continue
            self.con.execute("UPDATE stories SET finalized_at=? WHERE peer_id=? AND story_id=?",
                             (db.now(), peer_id, sid))
        return found

    # ── counters and viewer lists ──────────────────────────────────────────
    async def poll_counters(self, ids: list[int], peer=SELF, peer_id: int | None = None,
                            force_lists: bool = False) -> int:
        """Refresh counters; read viewer lists where they changed. Returns new viewers found."""
        peer_id = peer_id or self.owner_id
        if not ids:
            return 0
        res = await self.api.stories_views(peer, ids)
        self._ingest_users(getattr(res, "users", None))
        found = 0
        now = db.now()
        for sid, sv in zip(ids, getattr(res, "views", None) or []):
            old = self.con.execute("SELECT views, reactions, forwards, viewers_listed, posted_at, list_available, "
                                   "list_synced, listed_views, listed_reactions FROM stories "
                                   "WHERE peer_id=? AND story_id=?", (peer_id, sid)).fetchone()
            views = getattr(sv, "views_count", None)
            if not views and old is not None and (old["views"] or 0) > 0:
                views = None     # a deleted story answers 0: never let that overwrite a real counter
            reactions = getattr(sv, "reactions_count", None)
            forwards = getattr(sv, "forwards_count", None)
            rc_json = None
            if getattr(sv, "reactions", None):
                rc = {}
                for r in sv.reactions:
                    key = tg.reaction_str(getattr(r, "reaction", None)) or "?"
                    rc[key] = rc.get(key, 0) + int(getattr(r, "count", 0) or 0)
                rc_json = json.dumps(rc, ensure_ascii=False, sort_keys=True)
            self.con.execute("UPDATE stories SET views=COALESCE(?, views), reactions=COALESCE(?, reactions), "
                             "forwards=COALESCE(?, forwards), reactions_json=COALESCE(?, reactions_json), "
                             "last_synced=? WHERE peer_id=? AND story_id=?",
                             (views, reactions, forwards, rc_json, now, peer_id, sid))
            if views is not None:
                self._maybe_snapshot(peer_id, sid, old, views, reactions, forwards, now)
            if peer_id != self.owner_id:
                continue  # channels: Telegram does not list viewers
            # Compare with the counters as they were when the list was last read (listed_*), not with the
            # live counters: the 5-minute story refresh overwrites those too, and a growth it absorbed
            # would never trigger a list read. Not with the listed rows either — incognito or deleted
            # viewers keep those apart from the counter forever and would cost a request every minute.
            never_listed = old is None or old["list_synced"] is None
            views_grew = never_listed or (views or 0) > (old["listed_views"] or 0)
            reactions_changed = not never_listed and (reactions or 0) != (old["listed_reactions"] or 0)
            did_full = False
            if force_lists or views_grew:
                first_time = old is None or old["list_synced"] is None
                found += await self.fetch_views(sid, peer=peer, peer_id=peer_id, full=first_time)
                did_full = first_time
            if did_full:
                self._last_full[sid] = now
            # Full re-read when the reaction count moved (throttled; listed_reactions keeps the change pending
            # until it is done) and anyway every `full_refresh_s`: ❤ replaced by 🔥 keeps the count the same.
            due_full = now - self._last_full.get(sid, 0) >= int(self.poll.get("full_refresh_s", 1800))
            if (reactions_changed or force_lists or due_full) and not did_full:
                last = self._last_reaction_refresh.get(sid, 0)
                if force_lists or due_full or now - last >= int(self.poll.get("reactions_refresh_s", 600)):
                    self._last_reaction_refresh[sid] = now
                    self._last_full[sid] = now
                    found += await self.fetch_views(sid, peer=peer, peer_id=peer_id, full=True)
        return found

    def _maybe_snapshot(self, peer_id, sid, old, views, reactions, forwards, now) -> None:
        posted = old["posted_at"] if old is not None else None
        if posted is None or now - posted > 48 * 3600:
            return
        last = self._last_snapshot.get((peer_id, sid), 0)
        if now - last < int(self.poll.get("snapshot_s", 600)):
            return
        self._last_snapshot[(peer_id, sid)] = now
        self.con.execute("INSERT OR IGNORE INTO story_snapshots(peer_id,story_id,ts,views,reactions,forwards) "
                         "VALUES(?,?,?,?,?,?)", (peer_id, sid, now, views, reactions, forwards))

    async def fetch_views(self, story_id: int, *, peer=SELF, peer_id: int | None = None,
                          full: bool = False, pause: float | None = None) -> int:
        """Read the viewer list newest-first. Incremental mode stops at the first row already stored."""
        peer_id = peer_id or self.owner_id
        pause = self.poll.get("page_pause_s", 0.7) if pause is None else pause
        offset, new_rows, pages = "", 0, 0
        total = views_count = reactions_count = None
        while True:
            res = await self.api.views_list(peer, story_id, offset=offset, limit=100)
            pages += 1
            total = getattr(res, "count", None)
            if views_count is None:   # counters of the first page = the moment the read started
                views_count = getattr(res, "views_count", None)
                reactions_count = getattr(res, "reactions_count", None)
            self._ingest_users(getattr(res, "users", None))
            hit_known = False
            for item in getattr(res, "views", None) or []:
                parsed = tg.view_item(item, peer_id, story_id)
                if parsed is None:
                    continue
                kind, row = parsed
                if kind == "public":
                    if row.get("actor_id"):
                        self.con.execute(
                            "INSERT OR REPLACE INTO public_interactions(peer_id,story_id,actor_id,kind,value,at) "
                            "VALUES(?,?,?,?,?,?)",
                            (row["peer_id"], row["story_id"], row["actor_id"], row["kind"], row["value"], row["at"]))
                    continue
                old = self.con.execute("SELECT reaction FROM views WHERE peer_id=? AND story_id=? AND user_id=?",
                                       (peer_id, story_id, row["user_id"])).fetchone()
                outcome = db.upsert_view(self.con, row)
                if outcome == "new":
                    new_rows += 1
                    if self.on_view:
                        self.on_view("view", row)
                elif outcome == "changed" and self.on_view:
                    self.on_view("view_changed", {**row, "reaction_changed": row["reaction"] != old["reaction"]})
                elif outcome == "same" and not full:
                    hit_known = True
                    break
            offset = getattr(res, "next_offset", None)
            if hit_known or not offset:
                break
            await self.sleep(pause)
        listed = db.refresh_story_listing(self.con, peer_id, story_id)
        available = None
        if total is not None:
            available = 1 if (total or 0) > 0 or (views_count or 0) == 0 else 0
        # a list that was read once stays "available": an empty answer later means Telegram stopped giving it
        # (24 h after the expiry without Premium), and the viewers already stored are still a real list
        self.con.execute("UPDATE stories SET list_available=CASE WHEN ?=0 AND list_available=1 THEN 1 "
                         "ELSE COALESCE(?, list_available) END, list_synced=?, "
                         "views=COALESCE(views, ?), listed_views=COALESCE(?, listed_views) "
                         "WHERE peer_id=? AND story_id=?",
                         (available, available, db.now(), views_count, views_count, peer_id, story_id))
        if full:   # only a full read has seen every viewer's current reaction
            self.con.execute("UPDATE stories SET listed_reactions=COALESCE(?, listed_reactions), full_synced=? "
                             "WHERE peer_id=? AND story_id=?", (reactions_count, db.now(), peer_id, story_id))
        if new_rows:
            log.info("story %s: +%d viewer(s), %d listed", story_id, new_rows, listed)
        return new_rows

    # ── channels ───────────────────────────────────────────────────────────
    async def channel_peer(self, ref: str):
        ent = await self.api.entity(ref)
        peer_id = -int(ent.id)
        self._channels[peer_id] = ent
        db.upsert_peer(self.con, peer_id, "channel", getattr(ent, "title", None), tg.username_of(ent))
        return ent, peer_id

    async def poll_channel(self, ref: str, *, with_stats: bool = False) -> None:
        ent, peer_id = await self.channel_peer(ref)
        await self.refresh_active(ent, peer_id)
        ids = self.active_ids(peer_id)
        if ids:
            await self.poll_counters(ids, peer=ent, peer_id=peer_id)
            for sid in ids:
                await self.channel_interactions(ent, peer_id, sid)
                if with_stats:
                    await self.channel_stats(ent, peer_id, sid)
        await self.finalize_expired(ent, peer_id)       # final counters of the ones that expired
        db.set_state(self.con, f"channel_polled_at:{peer_id}", db.now())

    async def channel_interactions(self, ent, peer_id: int, story_id: int) -> int:
        n, offset = 0, None
        for _ in range(20):
            try:
                res = await self.api.reactions_list(ent, story_id, offset=offset, limit=100)
            except Exception as exc:  # noqa: BLE001 — no rights / feature unavailable
                log.info("channel reactions list unavailable for %s: %s", story_id, type(exc).__name__)
                return n
            self._ingest_users(getattr(res, "users", None))
            for r in getattr(res, "reactions", None) or []:
                row = tg.reaction_item(r, peer_id, story_id)
                if row and row.get("actor_id"):
                    self.con.execute(
                        "INSERT OR REPLACE INTO public_interactions(peer_id,story_id,actor_id,kind,value,at) "
                        "VALUES(?,?,?,?,?,?)",
                        (row["peer_id"], row["story_id"], row["actor_id"], row["kind"], row["value"], row["at"]))
                    n += 1
            offset = getattr(res, "next_offset", None)
            if not offset:
                break
        return n

    async def channel_stats(self, ent, peer_id: int, story_id: int) -> None:
        try:
            graphs = await self.api.story_stats(ent, story_id)
        except Exception as exc:  # noqa: BLE001 — stats need enough subscribers
            log.info("story stats unavailable for %s: %s", story_id, type(exc).__name__)
            return
        for kind, data in graphs.items():
            self.con.execute("INSERT OR REPLACE INTO channel_story_graphs(peer_id,story_id,kind,fetched_at,json) "
                             "VALUES(?,?,?,?,?)", (peer_id, story_id, kind, db.now(), data))

    # ── history import ─────────────────────────────────────────────────────
    async def archive_items(self, peer=SELF):
        items, offset_id = [], 0
        for _ in range(200):
            res = await self.api.archive(peer, offset_id=offset_id, limit=100)
            self._ingest_users(getattr(res, "users", None))
            batch = getattr(res, "stories", None) or []
            if not batch:
                break
            items.extend(batch)
            offset_id = min(int(s.id) for s in batch)
            if len(batch) < 100:
                break
            await self.sleep(self.cfg.get("backfill", {}).get("pause_s", 2.0))
        return items

    async def backfill(self, *, peer=SELF, peer_id: int | None = None, limit: int | None = None,
                       thumbs: bool = True, refetch: bool = False, progress=print) -> dict:
        peer_id = peer_id or self.owner_id
        pause = float(self.cfg.get("backfill", {}).get("pause_s", 2.0))
        self.live_thumbs = self.live_thumbs and thumbs     # --no-thumbs covers the pinned merge below too
        items = await self.archive_items(peer)
        self._ingest_stories(items, peer_id)
        if peer_id == self.owner_id:
            # active stories are in the archive too; pinned ones are not always — merge every page of both
            try:
                pinned_ids = set(await self.refresh_pinned(peer, peer_id))
                known = {int(s.id) for s in items}
                missing = sorted(pinned_ids - known)
                for i in range(0, len(missing), 100):
                    res = await self.api.by_id(peer, missing[i:i + 100])
                    items.extend(getattr(res, "stories", None) or [])
            except Exception as exc:  # noqa: BLE001
                log.warning("pinned stories not merged: %s", type(exc).__name__)
        self._ingest_stories(items, peer_id)
        items.sort(key=lambda s: int(s.id))
        done = skipped = viewers = 0
        for s in items:
            sid = int(s.id)
            row = self.con.execute("SELECT backfilled_at FROM stories WHERE peer_id=? AND story_id=?",
                                   (peer_id, sid)).fetchone()
            if row is None:
                continue
            if row["backfilled_at"] and not refetch:
                skipped += 1
                continue
            if limit is not None and done >= limit:
                break
            if peer_id == self.owner_id:
                viewers += await self.fetch_views(sid, peer=peer, peer_id=peer_id, full=True, pause=pause)
            else:
                await self.channel_interactions(peer, peer_id, sid)
                await self.channel_stats(peer, peer_id, sid)
            if thumbs:
                await self.save_thumb(s, peer_id)
            self.con.execute("UPDATE stories SET backfilled_at=? WHERE peer_id=? AND story_id=?",
                             (db.now(), peer_id, sid))
            done += 1
            if progress and (done % 10 == 0 or done == 1):
                progress(f"  {done} stories imported…")
            await self.sleep(pause)
        db.refresh_first_seen(self.con)
        return {"stories": len(items), "imported": done, "already": skipped, "viewer_rows": viewers}

    async def fetch_due_thumbs(self, limit: int = 5) -> None:
        """Thumbnails of stories the live poll found (the history import fetches its own). One try each."""
        while self._thumbs_due and limit > 0:
            story, peer_id = self._thumbs_due.pop(0)
            limit -= 1
            await self.save_thumb(story, peer_id)

    async def save_thumb(self, story, peer_id: int) -> None:
        client = getattr(self.api, "client", None)
        media = getattr(story, "media", None)
        if client is None or media is None:
            return
        target = config.data_dir() / "thumbs" / f"{peer_id}_{int(story.id)}.jpg"
        if target.exists():
            return
        target.parent.mkdir(parents=True, exist_ok=True)
        sizes = []
        photo = getattr(media, "photo", None)
        doc = getattr(media, "document", None)
        for sz in (getattr(photo, "sizes", None) or getattr(doc, "thumbs", None) or []):
            w, h = getattr(sz, "w", 0) or 0, getattr(sz, "h", 0) or 0
            if w and h and max(w, h) <= 480:
                sizes.append((max(w, h), sz))
        thumb = max(sizes, key=lambda x: x[0])[1] if sizes else 0
        try:
            await client.download_media(media, file=str(target), thumb=thumb)
            self.con.execute("UPDATE stories SET thumb=? WHERE peer_id=? AND story_id=?",
                             (target.name, peer_id, int(story.id)))
        except Exception as exc:  # noqa: BLE001 — thumbnails are optional
            log.info("thumbnail for %s skipped: %s", story.id, type(exc).__name__)


# ── incoming private messages ──────────────────────────────────────────────

def ingest_private_message(con, owner_id: int, sender, *, user_id: int, msg_id: int, at: int, text_len: int,
                           story_id: int | None) -> dict | None:
    """Someone wrote to the owner. Their profile is stored first: a first-time viewer can reply to a story
    before the next viewer-list read, and a rule must not skip them as unknown. Their dialog is marked as
    existing, so a day-old "no dialog" answer cached by the sender does not hold against someone who has
    just written. Returns the reply event for the rules engine when the message answers a story."""
    row = tg.user_row(sender) if sender is not None else None
    if row:
        db.upsert_person(con, row)
    con.execute("UPDATE people SET has_dialog=1, dialog_checked_at=? WHERE user_id=?", (db.now(), user_id))
    if not story_id:
        return None
    con.execute("INSERT OR IGNORE INTO story_replies(peer_id,story_id,user_id,msg_id,at,length) VALUES(?,?,?,?,?,?)",
                (owner_id, story_id, user_id, msg_id, at, text_len))
    return {"peer_id": owner_id, "story_id": story_id, "user_id": user_id, "viewed_at": at}


# ── entry points used by the CLI ───────────────────────────────────────────

async def _open(cfg):
    client = await tg.connect(cfg)
    con = db.connect()
    me = await client.get_me()
    known = db.owner_id(con)
    if known and known != me.id:
        # the same refusal as in the service and at login: the rules, the queue and the people of one account
        # must never pass to another
        await client.disconnect()
        raise SystemExit(f"this data folder belongs to account {known}, but the session is account {me.id} — nothing "
                         "was read. Use a separate STORIES_HOME (and config) for the second account.")
    db.set_meta(con, "owner_id", me.id)
    db.set_meta(con, "owner_premium", int(bool(getattr(me, "premium", False))))
    db.upsert_peer(con, me.id, "self", " ".join(x for x in (me.first_name, me.last_name) if x), tg.username_of(me))
    return client, con, me


def rules_hook(con, cfg: dict, *, reread: bool = False):
    """Views found outside the service go through the rules engine exactly as in the service: the service
    sees no growth afterwards, so a pass that skipped the engine would swallow the events an active rule is
    waiting for. reread: the long-running service takes the current config file for every event."""
    from .rules import Engine
    engine = Engine(con, cfg)

    def on_event(kind, row):
        if reread:
            try:
                engine.cfg = config.load_config()
            except SystemExit as exc:
                log.warning("config not readable, the rules go on with the last good one: %s", exc)
        try:
            engine.on_event(kind, row)
        except Exception:  # noqa: BLE001
            log.exception("rules engine")
    return on_event


async def sync(api, con, cfg: dict, owner_id: int) -> tuple[int, int]:
    """One pass outside the service: new stories, counters, viewer lists, final reads of the stories that
    expired → (active stories, new viewers)."""
    col = Collector(api, con, cfg, owner_id, on_view=rules_hook(con, cfg))
    await col.refresh_active()
    ids = col.active_ids()
    found = await col.poll_counters(ids)
    found += await col.finalize_expired()
    db.set_state(con, "last_poll_at", db.now())
    return len(ids), found


async def refresh_story(api, con, cfg: dict, owner_id: int, story_id: int) -> int:
    """Re-read one story of your own that is no longer active (a table asked for it): its counters, and its
    viewer list when the counter grew or the list was never read. A story missing from the database is fetched
    by id first. Returns new viewers."""
    col = Collector(api, con, cfg, owner_id, on_view=rules_hook(con, cfg))
    known = con.execute("SELECT 1 FROM stories WHERE peer_id=? AND story_id=?", (owner_id, story_id)).fetchone()
    if known is None:
        res = await api.by_id(SELF, [story_id])
        col._ingest_users(getattr(res, "users", None))
        if not col._ingest_stories(getattr(res, "stories", None) or [], owner_id):
            return 0
    return await col.poll_counters([story_id])


async def run_refresh(cfg: dict, *, general: bool = True, story: int | None = None, channel: str | None = None,
                      verbose: bool = False) -> int:
    """Re-read what a command is about to show: the general pass (active stories, final reads), one older
    story, or one channel."""
    client, con, me = await _open(cfg)
    try:
        api = tg.Api(client)
        if general:
            n, found = await sync(api, con, cfg, me.id)
            if verbose:
                print(f"{n} active stories, {found} new viewer(s)")
        if story is not None:
            await refresh_story(api, con, cfg, me.id, story)
        if channel:
            await Collector(api, con, cfg, me.id).poll_channel(channel)
        return 0
    finally:
        await client.disconnect()


async def run_once(cfg: dict, verbose: bool = False) -> int:
    return await run_refresh(cfg, verbose=verbose)


async def run_backfill(cfg: dict, channel: str | None = None, limit: int | None = None,
                       thumbs: bool = True, refetch: bool = False) -> int:
    client, con, me = await _open(cfg)
    started = time.time()
    try:
        col = Collector(tg.Api(client), con, cfg, me.id, on_view=rules_hook(con, cfg))
        if channel:
            ent, peer_id = await col.channel_peer(channel)
            print(f"Importing stories of {getattr(ent, 'title', channel)}…")
            res = await col.backfill(peer=ent, peer_id=peer_id, limit=limit, thumbs=thumbs, refetch=refetch)
        else:
            if not getattr(me, "premium", False):
                print("Note: without Premium, Telegram keeps viewer lists only 24 h after a story expires.")
            print("Importing your stories (resumable — safe to stop and re-run)…")
            res = await col.backfill(limit=limit, thumbs=thumbs, refetch=refetch)
        print(f"Done in {int(time.time() - started)} s: {res['stories']} stories found, "
              f"{res['imported']} imported now, {res['already']} were already imported, "
              f"{res['viewer_rows']} new viewer rows.")
        return 0
    finally:
        await client.disconnect()

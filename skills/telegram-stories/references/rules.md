# Automatic messages — rule spec and guards

## Spec (JSON for `rule create --json` / `rule update N --json`)

```json
{
  "name": "Thanks for watching the launch",
  "stories":  {"mode": "next"},
  "audience": {"mode": "all"},
  "scope":    "contacts",
  "trigger":  "view",
  "action":   {"type": "dm", "text": "Hi {first_name}! Thanks for watching 🙌"},
  "limits":   {"per_day": 20, "total": 100},
  "delay_s":  [120, 360],
  "valid_until": "2026-12-31",
  "include_seen": false
}
```

| Field | Values |
|---|---|
| `stories.mode` | `ids` (+ `"ids": [221, 222]`) · `next` (the next story posted after activation) · `tag` (+ `"tag": "#launch"`, matched in the caption) · `all` |
| `audience.mode` | `all` · `users` (+ `"users": ["@ann", 12345]`) · `segment` (+ `"segment": "vip"`; a chat segment = members of a group) · `reacted` (+ optional `"reactions": ["❤"]`; only with `trigger: reaction`) · `new` (first-ever viewers) · `status` (+ `"status": ["core"]`) |
| `scope` | `contacts` (default — in the owner's contacts) · `dialog` (the person has written to the owner before) · `all` (strangers too) |
| `trigger` | `view` · `reaction` · `reply` (a private reply to the story) |
| `action.type` | `dm` (+ `text` or `variants: [...]` for an A/B split by user id) · `notify` (tell the owner, write to nobody) · `segment` (+ `segment`: add the person to a static segment) |
| `limits` | `per_day`, `total` for this rule |
| `delay_s` | exactly two numbers, the random delay range before sending (minimum 30 s); default from the config |
| `valid_until` | `YYYY-MM-DD`, only this form, that day included. After it the rule cannot be activated, and a message still waiting in the queue (quiet hours, a limit) is dropped as `expired`; a notification to the owner about that day still comes. The preview names the day |
| `include_seen` | `true` (needs `stories.mode: ids`): on activation, also the people who already viewed / reacted / replied get the message — queued right away and sent through every guard below. Without it only events after the activation count |

The spec is checked strictly: an unknown key, a key the chosen mode does not use, a number in quotes or a
wrong date is refused with the name of the field.

`{first_name}` in a text is replaced with the recipient's first name **as Telegram gives it to this account: for
a contact, as saved in the owner's address book** ("Ann plumber" gets "Hi Ann plumber!"). The preview shows up to
three ready texts. Messages go out as plain text: a link
is pasted as is (`https://…`), Markdown is not parsed, files and buttons cannot be attached.

`audience.users` may name an @username nobody in the database has yet: the rule then matches that person
by username the first time they view (the preview says so). A numeric Telegram id works too.

## Recipes

| Request | Spec |
|---|---|
| Lead magnet for whoever reaches the last story of a series | owner puts a marker such as `#guide` into the **last** story's caption; `stories: {mode: tag, tag: "#guide"}`, `trigger: view`, `action: dm` with the link. Activate **before** posting: people who viewed earlier are not messaged. Viewers who are not contacts need `scope: all` (10/day by default) |
| "Reply to this story and I'll send the guide" | same `tag`, `trigger: reply`, `scope: dialog` — the person has just written to the owner, so this is not a cold message; 40/day by default. Any reply counts: the reply text is not read |
| Write to @someone who has already viewed story 224 | `stories: {mode: ids, ids: [224]}`, `audience: {mode: users, users: ["@someone"]}`, `action: dm`, `"include_seen": true` |
| Tell me when @someone opens a story | `audience: {mode: users, users: ["@someone"]}`, `action: {type: notify}`, `delay_s: [30, 60]`. Works with the autoresponder switched off: it writes to nobody but the owner. The notification names the moment of the view |
| Confirm to @someone in private that they saw a public notice | as above with `action: dm`, `scope: all` (or `contacts` if they are) — pair it with the notify rule to know as well |
| Thank people who reacted | `trigger: reaction`, `audience: {mode: all}` (or `reacted` + `reactions: ["❤"]`), `scope: contacts` |
| Warm-up: mark who watched story A, write to them after story B | rule 1: story A, `action: {type: segment, segment: "warm"}` (writes to nobody); rule 2: story B, `audience: {mode: segment, segment: "warm"}`, `action: dm` |
| Greet first-time viewers yourself | `audience: {mode: new}`, `action: notify` — the owner decides whom to write to. Not with `trigger: reply`: a reply more than a minute after the first view no longer counts as `new` |
| Only the members of a group | `segment create vibe --kind chat --source @group` (a t.me link or the numeric id -100… also work; the account must be in the group), then `audience: {mode: segment, segment: "vibe"}`. The service reads the member list every 15 min (`poll.chat_segments_s`); right before each message it asks Telegram whether this person is a member **now** — left, or no clear answer → skipped (`not_in_chat` / `chat_unverified`). Combine with `scope: dialog` for "members who have written to me" |

Timing: active stories are checked every minute and new stories every 5 minutes; then the rule's delay
(default 2–6 min, at least 30 s) and quiet hours apply — to owner notifications as well. Adding to a segment
happens at once, at any hour, so a rule on the next story sees the person seconds later. Profile (pinned)
stories younger than 30 days are checked every 30 minutes, so a rule on a pinned story keeps working.

## Life cycle

`create` → **shadow** (deliveries are recorded with status `shadow`, nothing is sent) → `preview` prints a
summary, a dry run over the events already collected and a digest → `activate N --confirm <digest>` →
**active**. The dry run takes the events of the rule's trigger — replies for `reply` (a reply counts even if
its view was never listed), views with a reaction for `reaction`, views for `view` — and names how many
people were left out and why (`not_in_audience`, `scope_contacts`, `cooldown`…). "Would send to" passes the
offline checks; limits, quiet hours and the checks right before a message can still hold some back. The digest
covers stories, audience, scope, trigger, action and limits; any change resets the rule to shadow. `pause` cancels
queued messages; `delete` marks the rule done for good and keeps history.

**The digest does not cover who is in a segment.** `segment add` / `remove`, a rule that fills a segment and the
member list of a group change who gets the message without a new confirmation. Deleting a segment pauses the
active rules on it: a new one under the same name may be other people.

**One message per person per rule, and a new confirmation opens the rest.** A person whose message was cancelled
(update, pause, `stop`) or skipped (cooldown, scope, "the owner wrote today"…) stays closed for the rule while it
runs as it is, and is open again after the next `activate`: with `include_seen` they are queued at once, without
it their next event counts. People who were written to, or may have been (`sent`, `sending`, `failed`), stay
closed for good — the preview counts them as `already_handled`. After `stop` and `start` an active rule goes on
with new people; whoever viewed while everything was stopped is skipped (`stopped`). To reach them and the
cancelled ones, `pause` it, preview and activate again.

`next` binds to the first story posted **after activation** (a story posted while the rule was in shadow
is never the target). Any update, pause or return to shadow cancels the rule's queued messages, and every
queued message carries the rule's digest — it is sent only if the rule still has exactly that digest.
Changes to `telegram-stories.json` (switching the autoresponder off, `never_message`, limits) reach the
running service without a restart: it re-reads the file for every event and before every round of sending. The
section is checked strictly (`true`, not `"true"`; numbers without quotes; no unknown keys). While something in
it, or the `timezone`, is wrong, **no direct message goes out**: the queue waits, the owner is told once, `doctor`
and `status` name the setting.

## Guards no rule can switch off

1. `autoresponder.enabled` must be true in the config for any direct message.
2. Kill switch: `stories.py stop` cancels the queued messages and blocks sending until `stories.py start`; a message
   rule cannot be activated meanwhile. Notifications to the owner and segments go on.
3. Never messaged: the owner, `never_message` entries, bots, deleted accounts, people the owner has blocked or
   closed his stories to, **people who charge Stars for messages** (Telegram reports this in
   their profile — skipped before any attempt; the service never pays). People in `only_when_named` (family
   and the like) get a message only from a rule that names them in `audience.users`. Both lists take ids,
   @usernames and t.me links, and still hold after the person changed the username (if the service knew them
   before). An entry that matches nobody is named by `doctor` and the preview — check the spelling, or use the id.
4. Scope filter (contacts by default). `dialog` is checked against the real chat before sending. A segment is
   checked again too: taken out of it, or the segment is gone — no message (`not_in_segment`).
5. Only fresh events: a view or reply found more than `max_event_age_h` (default 24) hours after it happened
   wakes no rule (after a downtime the final read brings up views of yesterday — a message a day later reads
   as surveillance), and an active rule ignores views from before its activation. A message that waited longer
   than that after the moment it was meant to go (the end of its delay, or of quiet hours) is dropped as `too_old`.
   `0` switches both off. A reaction has no date of its own in Telegram: it counts from the moment the service
   found it. Replies that arrive while the service is off are lost for the rules — Telegram's list of viewers can
   be read later, the stream of messages is not.
6. One message per person per rule, ever; no automatic message to a person more often than
   `cooldown_days` (default 7) across all rules; nothing if the owner wrote to them in the last 24 h. The
   last two do not apply to a rule that names the person (`audience.users`): the owner chose them himself. A
   message whose outcome is unknown counts as sent for the cooldown and all limits: every error after the message
   was handed to Telegram, except a clear refusal.
7. Caps per account: 40/day for `contacts` and `dialog`, 10/day for `all`, 15/hour overall.
8. Quiet hours (default 22:00–09:00): sending waits until the morning. Checked again right before the message.
9. Telegram anti-spam: `PEER_FLOOD` stops everything and alerts the owner; a flood wait over 5 minutes
   pauses sending for that long; three failures in a row pause the rule and the owner is told.
10. If Telegram refuses a message because the recipient has blocked the owner, the rule pauses and the owner is
    told; that person stays closed for it. Nobody can see that a viewer hid the owner's stories.
11. Right before each message the service fetches the recipient's current profile (contact status, Stars
    price) — no profile, no message (`profile_unverified`) — and claims the message in one database transaction that re-checks the kill switch, the rule's
    status and its digest. `stories.py stop` therefore stops everything except, at most, the one message
    already handed to Telegram.
12. A send whose outcome is unknown (timeout, dropped connection, crash) is recorded as failed and **never
    repeated** — a second copy to a real person is worse than a missing one.
13. A data folder belongs to one account: logging in with another account, or running the service, `sync`,
    `backfill` or the refresh of a table with a session of another account, is refused — rules and queued messages never move between accounts.

## Replies to automatic messages

`rule show` counts two kinds. **Replied to it**: the person answered that very message (a Telegram reply to
it). **Wrote within 7 days after it**: any other private message from the person, linked only to the latest
automatic message they got in the last 7 days — it may be about something else, so do not report it as the
rule's result. Rows from before 1.5.0 were all counted the loose way and show as "after".

## Why these limits

Telegram judges a personal account by how people react to its first messages. Unsolicited messages to
strangers that get reported can restrict the account to writing only to mutual contacts. Keep `all`
for small, explicit cases, write like a person, and prefer `notify` (the owner writes personally) when
in doubt.

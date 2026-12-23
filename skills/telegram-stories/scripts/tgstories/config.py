"""Paths, configuration and secrets.

Layout (all overridable with environment variables):
  $HERMES_HOME                  ~/.hermes by default
  $STORIES_CONFIG               $HERMES_HOME/telegram-stories.json
  $STORIES_HOME                 $HERMES_HOME/data/telegram-stories   (database, thumbnails, exports)
  secrets                       process environment first, then $HERMES_HOME/.env

The session string is a full-access credential for the Telegram account. It is
read from the environment / .env only and is never written to the config, the
database or the logs.
"""
from __future__ import annotations

import copy
import json
import os
import re
import tempfile
from datetime import timezone, tzinfo
from pathlib import Path

DEFAULTS: dict = {
    "timezone": "",            # IANA name; empty = the machine's local zone
    "locale": "en",            # en | ru — table headers and report phrases
    "channels": [],            # ["@channel"] — channel stories (counts only: Telegram hides channel viewers)
    "poll": {
        "idle_s": 3600,             # no active rule: check this often instead (0 = always at full speed)
        "counters_s": 60,           # view counters of active stories
        "new_stories_s": 300,       # look for newly posted stories
        "pinned_s": 1800,           # profile (pinned) stories keep collecting views after 48 h
        "pinned_max_age_days": 30,
        "channels_s": 900,
        "channel_stats_s": 3600,
        "snapshot_s": 600,          # counter snapshots during the first 48 h (growth curve)
        "reactions_refresh_s": 600, # full re-read of a list when only reactions changed
        "full_refresh_s": 1800,     # full re-read of an active story's list anyway (❤ → 🔥 keeps the count)
        "chat_segments_s": 900,     # member lists of chat segments ("only the members of this group")
        "finalize_window_s": 604800,  # read an expired story once more within this time (24 h without Premium)
        "archive_s": 86400,         # look in the archive for stories posted and expired while the service was down
        "page_pause_s": 0.7,
    },
    "backfill": {"pause_s": 2.0, "thumbs": True},
    "notify": {
        "via": "auto",              # auto | bot | saved | none
        "chat_id": "",              # bot target; empty = TELEGRAM_HOME_CHANNEL
        "thread_id": "",            # forum topic; empty = TELEGRAM_HOME_CHANNEL_THREAD_ID
        "rich": True,               # Bot API 10.1 sendRichMessage (native tables)
    },
    "pulse": {"enabled": True, "after_hours": 2, "baseline_stories": 20},
    "digest": {"enabled": True, "weekday": 6, "time": "20:00", "monthly_day": 1},
    "tables": {"max_rows": 150, "name_links": "never", "nick_links": "link", "csv_delimiter": ","},
    "autoresponder": {
        "enabled": False,           # global switch; rules stay in shadow while false
        "default_scope": "contacts",  # contacts | dialog | all
        "caps": {"contacts": 40, "dialog": 40, "all": 10, "per_hour": 15},
        "delay_s": [120, 360],
        "min_delay_s": 30,
        "quiet_hours": ["22:00", "09:00"],
        "cooldown_days": 7,
        "skip_if_owner_wrote_hours": 24,
        "max_event_age_h": 24,      # a view or reply found later than this (after a downtime) wakes no rule; 0 = off
        "never_message": [],        # user ids or @usernames that never get an automatic message
        "only_when_named": [],      # ids or @usernames written to only by a rule that names them (family…)
    },
    "session_env": "STORIES_SESSION_STRING",
}


def hermes_home() -> Path:
    return Path(os.environ.get("HERMES_HOME") or (Path.home() / ".hermes"))


def config_path() -> Path:
    return Path(os.environ.get("STORIES_CONFIG") or (hermes_home() / "telegram-stories.json"))


def data_dir() -> Path:
    return Path(os.environ.get("STORIES_HOME") or (hermes_home() / "data" / "telegram-stories"))


def env_file() -> Path:
    return Path(os.environ.get("STORIES_ENV_FILE") or (hermes_home() / ".env"))


def db_path() -> Path:
    return data_dir() / "stories.db"


# ── secrets ────────────────────────────────────────────────────────────────

_ENV_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*)$")


def read_env_file(path: Path | None = None) -> dict:
    path = path or env_file()
    out: dict = {}
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return out
    for line in text.splitlines():
        m = _ENV_LINE.match(line)
        if not m or line.lstrip().startswith("#"):
            continue
        val = m.group(2).strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out.setdefault(m.group(1), val)
    return out


def secret(name: str, default: str = "") -> str:
    val = os.environ.get(name)
    if val:
        return val.strip()
    return (read_env_file().get(name) or default).strip()


def write_env_value(key: str, value: str, path: Path | None = None) -> None:
    """Set KEY=value in the env file, keeping every other line and the file mode.

    Written through a temp file in the same directory and swapped in atomically,
    then restricted to the owner (0600).
    """
    path = path or env_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    lines: list[str] = []
    newline = "\n"
    if path.exists():
        raw = path.read_text(encoding="utf-8")
        if "\r\n" in raw:
            newline = "\r\n"
        lines = raw.splitlines()
    replaced = False
    for i, line in enumerate(lines):
        m = _ENV_LINE.match(line)
        if m and m.group(1) == key and not line.lstrip().startswith("#"):
            lines[i] = f"{key}={value}"
            replaced = True
    if not replaced:
        lines.append(f"{key}={value}")
    fd, tmp = tempfile.mkstemp(prefix=".env.", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(newline.join(lines) + newline)
        os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


# ── config ─────────────────────────────────────────────────────────────────

def _merge(base: dict, over: dict) -> dict:
    out = copy.deepcopy(base)
    for k, v in (over or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merge(out[k], v)
        else:
            out[k] = v
    return out


def _number(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0


def _id_list(v) -> bool:
    return v is None or (isinstance(v, list) and all(isinstance(x, (str, int)) and not isinstance(x, bool) for x in v))


def is_delay(v) -> bool:
    return isinstance(v, list) and len(v) == 2 and all(_number(x) for x in v)


def _is_quiet_hours(v) -> bool:
    return not v or (isinstance(v, list) and len(v) == 2 and all(
        isinstance(x, str) and re.fullmatch(r"([01]?\d|2[0-3]):[0-5]\d", x) for x in v))


def _is_caps(v) -> bool:
    known = DEFAULTS["autoresponder"]["caps"]
    return isinstance(v, dict) and all(k.startswith("_") or (k in known and _number(n)) for k, n in v.items())


SCOPES = ("contacts", "dialog", "all")
_A_NUMBER = (_number, "must be a number, 0 or more, without quotes")
_ID_LIST = (_id_list, 'must be a list of @usernames and numeric ids, e.g. ["@ann", 12345]')
AUTORESPONDER_CHECKS = {
    "enabled": (lambda v: isinstance(v, bool), "must be true or false, without quotes"),
    "default_scope": (lambda v: v in SCOPES, f"must be one of {', '.join(SCOPES)}"),
    "caps": (_is_caps, "must hold only contacts, dialog, all and per_hour, each a number"),
    "delay_s": (is_delay, "must be exactly two numbers, e.g. [120, 360]"),
    "min_delay_s": _A_NUMBER,
    "quiet_hours": (_is_quiet_hours, 'must be two times, e.g. ["22:00", "09:00"], or [] for none'),
    "cooldown_days": _A_NUMBER,
    "skip_if_owner_wrote_hours": _A_NUMBER,
    "max_event_age_h": _A_NUMBER,
    "never_message": _ID_LIST,
    "only_when_named": _ID_LIST,
}


def _check(cfg: dict) -> list[str]:
    """What keeps the autoresponder from sending, each with the path of the setting. A wrong value is replaced
    by its default, so everything else (tables, collection, notifications) goes on working; while the list is
    not empty, no direct message goes out (Sender.halted)."""
    errors = []
    if not isinstance(cfg["autoresponder"], dict):
        errors.append("autoresponder: must be an object {…}")
        cfg["autoresponder"] = {}
    given, defaults = cfg["autoresponder"], copy.deepcopy(DEFAULTS["autoresponder"])
    clean = cfg["autoresponder"] = defaults
    for key, value in given.items():
        if key.startswith("_"):
            continue            # a comment
        if key not in AUTORESPONDER_CHECKS:
            errors.append(f"autoresponder.{key}: unknown setting (known: {', '.join(AUTORESPONDER_CHECKS)})")
            continue
        ok, must = AUTORESPONDER_CHECKS[key]
        if ok(value):
            clean[key] = value
        else:
            errors.append(f"autoresponder.{key}: {must} (now: {json.dumps(value, ensure_ascii=False)})")
    name = str(cfg.get("timezone") or "").strip()
    if name and _zone(name) is None:
        errors.append(f"timezone: {name!r} is not known here, so quiet hours would be wrong — use an IANA name such "
                      "as Europe/Berlin (or install the tzdata package if this system has no time zones)")
    return errors


def load_config(path: Path | None = None) -> dict:
    """The config over the defaults, plus `config_errors`: the settings that stop the autoresponder (_check)."""
    path = path or config_path()
    user: dict = {}
    if path.exists():
        text = path.read_text(encoding="utf-8")
        try:
            user = json.loads(text) if text.strip() else {}
        except json.JSONDecodeError as exc:
            raise SystemExit(f"config {path} is not valid JSON: {exc}") from exc
    user = {k: v for k, v in user.items() if not k.startswith("_")}
    cfg = _merge(DEFAULTS, user)
    cfg["config_errors"] = _check(cfg)
    return cfg


def _zone(name: str) -> tzinfo | None:
    if name.upper() in ("UTC", "ETC/UTC", "Z"):
        return timezone.utc
    try:
        from zoneinfo import ZoneInfo
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001 — no tzdata (Windows without the tzdata package) or a bad name
        return None


def get_tz(cfg: dict) -> tzinfo:
    name = (cfg.get("timezone") or "").strip()
    if name:
        zone = _zone(name)
        if zone is not None:
            return zone
        import logging
        logging.getLogger("telegram-stories").warning(
            "timezone %r is not available here — using the machine's local zone", name)
    from datetime import datetime
    local = datetime.now().astimezone().tzinfo
    return local or timezone.utc


def api_credentials() -> tuple[int, str]:
    api_id = secret("STORIES_API_ID") or secret("TG_API_ID")
    api_hash = secret("STORIES_API_HASH") or secret("TG_API_HASH")
    if not api_id or not api_hash:
        return 0, ""
    try:
        return int(api_id), api_hash
    except ValueError:
        return 0, ""

#!/usr/bin/env python3
"""Install, check or remove telegram-stories.

  install.py                    everything in one go: Telethon + qrcode if missing, data folder, database,
                                config, then — in a terminal — the QR login, the service, the history import
  install.py --python PATH      interpreter for the service (default: this one, or the one of the last
                                install when Telethon lives there and not here)
  install.py --backfill         import story history without asking
  install.py --no-deps          do not pip-install anything
  install.py --no-login         do not start the QR login even in a terminal
  install.py --no-service       only files and database (no systemd unit)
  install.py --check            health check (same as `stories.py doctor`)
  install.py --uninstall [--purge]   stop and remove the service; --purge also deletes the collected data

Everything is idempotent: re-running never overwrites an existing config or database.
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent
SKILL = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

from tgstories import __version__, config, db, notify  # noqa: E402

UNIT_NAME = "telegram-stories.service"


def say(ok, text):
    print({True: "ok  ", False: "FAIL", None: "--  "}[ok] + " " + text)


def unit_path() -> Path:
    return Path.home() / ".config" / "systemd" / "user" / UNIT_NAME


TELETHON_PROBE = (
    "import inspect, telethon\n"
    "from telethon.tl import types\n"
    "from telethon.tl.alltlobjects import LAYER\n"
    "from telethon.tl.functions import stories\n"
    "ok = hasattr(stories, 'GetStoryViewsListRequest') and 'send_paid_messages_stars' in "
    "inspect.signature(types.User.__init__).parameters and LAYER >= 229\n"
    "print(telethon.__version__, 'ok' if ok else 'old')\n")


def telethon_version(python: str) -> str | None:
    """Version string if Telethon is importable AND new enough: it must know story viewer lists and the
    paid-messages field of a user, or the paid-message guard would silently see nothing; and it must read the
    objects Telegram sends now (layer 229: an older one lost the connection on them — tg.MIN_LAYER)."""
    try:
        out = subprocess.run([python, "-c", TELETHON_PROBE], capture_output=True, text=True, timeout=60)
        if out.returncode != 0:
            return None
        ver, state = (out.stdout.split() + ["", ""])[:2]
        return ver if state == "ok" else None
    except Exception:  # noqa: BLE001
        return None


def systemd_quote(value: str) -> str:
    """A single systemd command-line word / Environment= value, safe with spaces and quotes."""
    return '"' + str(value).replace("\\", "\\\\").replace('"', '\\"') + '"'


DEP_TELETHON = "telethon>=1.45,<2"
DEP_QRCODE = "qrcode>=7,<9"


def module_present(python: str, module: str) -> bool:
    try:
        return subprocess.run([python, "-c", f"import {module}"], capture_output=True, timeout=60).returncode == 0
    except Exception:  # noqa: BLE001
        return False


def detect_timezone() -> str:
    tz = os.environ.get("TZ", "")
    if "/" in tz:
        return tz.lstrip(":")
    try:
        name = Path("/etc/timezone").read_text(encoding="utf-8").strip()
        if name:
            return name
    except OSError:
        pass
    try:
        link = os.readlink("/etc/localtime")
        if "zoneinfo/" in link:
            return link.split("zoneinfo/", 1)[1]
    except OSError:
        pass
    return ""


def ensure_config() -> None:
    path = config.config_path()
    if path.exists():
        try:
            json.loads(path.read_text(encoding="utf-8") or "{}")
            say(True, f"config kept: {path}")
        except json.JSONDecodeError as exc:
            say(False, f"config {path} is not valid JSON ({exc}) — fix it, nothing was overwritten")
        return
    example = json.loads((SKILL / "examples" / "config.example.json").read_text(encoding="utf-8"))
    example["timezone"] = detect_timezone()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(example, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    say(True, f"config created: {path} (timezone: {example['timezone'] or 'machine local'})")


def install_unit(python: str, start: bool) -> bool:
    """False when the service was to be started and did not start."""
    if not shutil.which("systemctl"):
        say(None, "no systemd here — run the service yourself: "
                  f"{python} {SCRIPTS / 'daemon.py'} (e.g. in tmux or with nohup)")
        return True
    text = (SKILL / "templates" / UNIT_NAME).read_text(encoding="utf-8")
    env_lines = [f"Environment={systemd_quote('HERMES_HOME=' + str(config.hermes_home()))}"]
    for key in ("STORIES_HOME", "STORIES_CONFIG", "STORIES_ENV_FILE"):
        if os.environ.get(key):   # overrides used at install time must reach the service too
            env_lines.append(f"Environment={systemd_quote(key + '=' + os.environ.get(key))}")
    text = (text.replace("@PYTHON@", systemd_quote(python))
            .replace("@DAEMON@", systemd_quote(str(SCRIPTS / "daemon.py")))
            .replace("@ENVIRONMENT@", chr(10).join(env_lines)))
    path = unit_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    changed = not path.exists() or path.read_text(encoding="utf-8") != text
    path.write_text(text, encoding="utf-8")
    subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
    say(True, f"service unit {'written' if changed else 'unchanged'}: {path}")
    linger = subprocess.run(["loginctl", "show-user", os.environ.get("USER", ""), "-p", "Linger", "--value"],
                            capture_output=True, text=True).stdout.strip()
    if linger != "yes":
        say(None, "user lingering is off — the service stops when you log out. "
                  "An administrator enables it once with: loginctl enable-linger <your user> (as root)")
    if start:
        subprocess.run(["systemctl", "--user", "enable", UNIT_NAME], check=False, capture_output=True)
        subprocess.run(["systemctl", "--user", "restart", UNIT_NAME], check=False)
        state = subprocess.run(["systemctl", "--user", "is-active", UNIT_NAME], capture_output=True,
                               text=True).stdout.strip()
        say(state == "active", f"service {state}" + (
            "" if state == "active" else f" — see: journalctl --user -u {UNIT_NAME} -n 30"))
        return state == "active"
    say(None, "service not started yet — it starts after `stories.py login` and `install.py` again")
    return True


def uninstall(purge: bool) -> int:
    if shutil.which("systemctl"):
        subprocess.run(["systemctl", "--user", "disable", "--now", UNIT_NAME], check=False, capture_output=True)
        if unit_path().exists():
            unit_path().unlink()
        subprocess.run(["systemctl", "--user", "daemon-reload"], check=False)
        say(True, "service stopped and removed")
    if purge:
        d = config.data_dir()
        removed = 0
        for sub in ("thumbs", "exports", "dashboard"):
            for f in (d / sub).glob("*") if (d / sub).exists() else []:
                if f.is_file():
                    f.unlink()
                    removed += 1
            if (d / sub).exists() and not any((d / sub).iterdir()):
                (d / sub).rmdir()
        for name in ("stories.db", "stories.db-wal", "stories.db-shm", "daemon.lock", "login-pending.json"):
            if (d / name).exists():
                (d / name).unlink()
                removed += 1
        left = sorted(p.name for p in d.iterdir()) if d.exists() else []
        if d.exists() and not left:
            d.rmdir()
        say(True, f"data removed from {d} ({removed} files)")
        if left:
            say(None, f"left in {d}, not made by this skill: {', '.join(left)}")
        say(None, "dashboards saved elsewhere with --out, and files you sent to somebody, are not touched: they "
                  "hold the names of your viewers")
    session_env = config.load_config().get("session_env", "STORIES_SESSION_STRING")
    print(f"Also terminate the \"Hermes Stories\" session in Telegram (Settings → Devices) and delete "
          f"{session_env} from {config.env_file()}.")
    return 0


def main() -> int:
    p = argparse.ArgumentParser(description=f"telegram-stories {__version__} installer")
    p.add_argument("--check", action="store_true")
    p.add_argument("--uninstall", action="store_true")
    p.add_argument("--purge", action="store_true")
    p.add_argument("--install-deps", action="store_true", help="kept for old instructions; deps are the default")
    p.add_argument("--no-deps", action="store_true")
    p.add_argument("--no-login", action="store_true")
    p.add_argument("--python")
    p.add_argument("--no-service", action="store_true")
    p.add_argument("--backfill", action="store_true")
    args = p.parse_args()
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")  # a legacy console code page must not crash on "→"
        except (AttributeError, ValueError):
            pass

    if args.uninstall:
        return uninstall(args.purge)
    if args.check:
        from tgstories import doctor
        return doctor.run(config.load_config(), online=True)

    if sys.version_info < (3, 10):
        say(False, "Python 3.10+ is required")
        return 1
    python = str(Path(args.python or sys.executable))
    ver = telethon_version(python)
    if not ver and not args.python and config.db_path().exists():
        # run again to update: a service with its own environment stays in it
        last = db.get_meta(db.connect(), "python")
        if last and Path(last).exists() and module_present(last, "telethon"):
            python, ver = last, telethon_version(last)
    has_qr = module_present(python, "qrcode")
    missing = ([DEP_TELETHON] if not ver else []) + ([DEP_QRCODE] if not has_qr else [])
    if missing and not args.no_deps:
        print("installing " + ", ".join(missing) + " …")
        subprocess.run([python, "-m", "pip", "install", "--quiet", "--upgrade", *missing], check=False)
        ver = telethon_version(python)
        has_qr = module_present(python, "qrcode")
    problems = []
    if ver:
        say(True, f"telethon {ver} for {python}")
    elif args.no_deps:
        say(None, f"telethon missing or too old for {python} — run without --no-deps (or install {DEP_TELETHON} "
                  "yourself)")
    else:
        # Debian 12+, Ubuntu 23.04+ and others close the system Python to pip (PEP 668); some Pythons have no pip
        problems.append("Telethon is not installed")
        venv = config.hermes_home() / "telegram-stories-venv"
        vpy = venv / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
        say(False, f"telethon could not be installed for {python} (pip's own message is above). Give the service its "
                   "own environment — run these three lines:\n"
                   f'       "{python}" -m venv "{venv}"\n'
                   f'       "{vpy}" -m pip install "{DEP_TELETHON}" "{DEP_QRCODE}"\n'
                   f'       "{python}" "{SCRIPTS / "install.py"}" --python "{vpy}"\n'
                   "     (Debian/Ubuntu: if the first line fails, install the package python3-venv)")
    say(has_qr or None, "qrcode for the QR login" if has_qr else
        "qrcode missing — login falls back to phone + code")

    d = config.data_dir()
    d.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(d, 0o700)
    except OSError:
        pass
    for sub in ("thumbs", "exports"):
        (d / sub).mkdir(exist_ok=True)
    con = db.connect()
    db.set_meta(con, "python", python)
    db.set_meta(con, "installed_version", __version__)
    say(True, f"database ready: {config.db_path()} (schema v{con.execute('PRAGMA user_version').fetchone()[0]})")
    ensure_config()
    cfg = config.load_config()
    where, shared = notify.destination(cfg)
    say(None if shared else True, f"reports with the names of your viewers go to: {where}" + (
        "\n     Everybody there will see them. To keep them to yourself set notify.via: \"saved\" or your own "
        f"notify.chat_id in {config.config_path()}" if shared else ""))

    session_env = cfg.get("session_env") or "STORIES_SESSION_STRING"
    session = config.secret(session_env)
    just_logged_in = False
    if not session and ver and sys.stdin.isatty() and not args.no_login:
        print("\nNow log the service in with its own Telegram session (\"Hermes Stories\").")
        print("A QR code follows: on your phone open Telegram → Settings → Devices → Link Desktop Device.\n")
        subprocess.run([python, str(SCRIPTS / "stories.py"), "login"], check=False)
        session = config.secret(session_env)
        just_logged_in = bool(session)
    if not session:
        say(None, "no Telegram session yet. In a terminal run:\n"
                  f"       {python} {SCRIPTS / 'stories.py'} login\n"
                  "     (it shows a QR to scan), then run install.py again to start the service.")
    if not args.no_service:
        if not install_unit(python, start=bool(session and ver)):
            problems.append("the service did not start")

    from tgstories import doctor
    rich = doctor.rich_messages_enabled()
    if rich is False:
        say(None, "Hermes sends tables as bullet lists until you enable native tables: "
                  "platforms.telegram.extra.rich_messages: true in config.yaml")

    want_backfill = args.backfill
    if just_logged_in and not want_backfill and sys.stdin.isatty():
        answer = input("Import all your past stories now (about 4 s per story, resumable)? [Y/n] ").strip().lower()
        want_backfill = answer in ("", "y", "yes", "д", "да")
    if want_backfill:
        if not session:
            say(False, "backfill needs the session — log in first")
            problems.append("the history was not imported")
        elif subprocess.run([python, str(SCRIPTS / "stories.py"), "backfill"], check=False).returncode != 0:
            say(False, "the history import stopped — run `stories.py backfill`, it goes on from where it stopped")
            problems.append("the history import did not finish")
    if problems:
        print("NOT finished: " + "; ".join(problems) + ". Fix it as said above and run install.py again.")
        return 1
    print("Done. Health check any time: install.py --check" if session else
          "Installed; the service waits for the login (see above). Health check any time: install.py --check")
    return 0


if __name__ == "__main__":
    sys.exit(main())

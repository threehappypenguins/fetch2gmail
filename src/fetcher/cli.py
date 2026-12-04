"""
Interactive CLI for Fetch2Gmail: config wizard and one-shot / dry-run.
"""

import argparse
import json
import os
import shutil
import sys
from pathlib import Path

from . import __version__
from .config import get_config_path, get_imap_accounts, load_config
from .run import run_all_accounts, setup_logging


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="fetch2gmail",
        description="Fetch mail from IMAP and import into Gmail (users.messages.import).",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument(
        "--config",
        "-c",
        default=None,
        help="Path to config.json (default: FETCH2GMAIL_CONFIG or ./config.json)",
    )
    sub = parser.add_subparsers(dest="command", help="Commands")

    # Run once (used by timer / UI trigger)
    p_run = sub.add_parser("run", help="Run one fetch cycle")
    p_run.add_argument("--dry-run", action="store_true", help="Fetch from ISP only; simulate import, do not delete")
    p_run.set_defaults(func=_cmd_run)

    # Config wizard (non-interactive: create example; interactive: prompt for values)
    p_config = sub.add_parser("config", help="Create or validate config")
    p_config.add_argument("--init", action="store_true", help="Create config.json from template")
    p_config.add_argument("--validate", action="store_true", help="Validate existing config.json")
    p_config.set_defaults(func=_cmd_config)

    p_wizard = sub.add_parser("wizard", help="Interactive config wizard (prompt for IMAP, Gmail paths, etc.)")
    p_wizard.set_defaults(func=lambda a: config_wizard_interactive())

    p_serve = sub.add_parser("serve", help="Run web UI")
    p_serve.add_argument("--host", default="127.0.0.1", help="Bind host (use 0.0.0.0 to allow LAN access, e.g. from phone)")
    p_serve.add_argument("--port", type=int, default=8765, help="Bind port")
    p_serve.set_defaults(func=_cmd_serve)

    p_auth = sub.add_parser(
        "auth",
        help="Get Gmail token (for headless setup). Run on a machine with a browser, then copy token.json to Odroid.",
    )
    p_auth.add_argument(
        "--credentials",
        default="credentials.json",
        help="Path to credentials.json from GCP (default: credentials.json in current directory)",
    )
    p_auth.add_argument(
        "--token",
        default="token.json",
        help="Where to save token.json (default: token.json in current directory)",
    )
    p_auth.add_argument("--port", type=int, default=8765, help="Port for local OAuth callback (default: 8765)")
    p_auth.set_defaults(func=_cmd_auth)

    p_set_ui_password = sub.add_parser(
        "set-ui-password",
        help="Set a username and password for the web UI (stored as a hash in .ui_auth; use when exposing UI with --host 0.0.0.0)",
    )
    p_set_ui_password.set_defaults(func=_cmd_set_ui_password)

    p_install_service = sub.add_parser(
        "install-service",
        help="Generate a systemd unit file for Fetch2Gmail (one service: web UI + background fetch). Write to --output or stdout.",
    )
    p_install_service.add_argument("--user", required=True, help="User and group to run the service (e.g. odroid)")
    p_install_service.add_argument("--dir", required=True, help="Data directory (config, credentials, token; e.g. /opt/fetch2gmail)")
    p_install_service.add_argument("--output", "-o", default=None, help="Write unit file here (default: print to stdout)")
    p_install_service.add_argument(
        "--exec",
        default=None,
        help="Path to fetch2gmail binary (default: detect from PATH)",
    )
    p_install_service.set_defaults(func=_cmd_install_service)

    # Persisted Gmail permanent rejections (left on the ISP, skipped on later runs)
    p_rej = sub.add_parser(
        "rejections",
        help="List or clear messages Gmail permanently rejected (they stay on the ISP)",
    )
    rej_sub = p_rej.add_subparsers(dest="rejections_command", required=True)
    p_rej_list = rej_sub.add_parser("list", help="Show persisted rejections")
    p_rej_list.add_argument("--account-id", default=None, help="Only this IMAP account id")
    p_rej_list.add_argument("--mailbox", default=None, help="Only this ISP mailbox name")
    p_rej_clear = rej_sub.add_parser(
        "clear",
        help="Forget rejections so the next run retries them (rewinds the watermark)",
    )
    p_rej_clear.add_argument("--account-id", default=None, help="Only this IMAP account id")
    p_rej_clear.add_argument("--mailbox", default=None, help="Only this ISP mailbox name")
    p_rej_clear.add_argument("--uid", type=int, default=None, help="Only this ISP UID")
    p_rej_clear.add_argument(
        "--all",
        action="store_true",
        help="Clear every persisted rejection (cannot be combined with --account-id, --mailbox, or --uid)",
    )
    p_rej_clear.add_argument(
        "--no-rewind",
        action="store_true",
        help="Do not move the watermark back (the next run only retries UIDs above it)",
    )
    p_rej.set_defaults(func=_cmd_rejections)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(0)
    args.func(args)


def _print_run_totals(result: dict) -> None:
    print(
        f"Imported: {result.get('imported', 0)}, "
        f"Skipped (duplicate): {result.get('skipped_duplicate', 0)}, "
        f"Deleted from ISP: {result.get('deleted', 0)}"
    )


def _print_rejection_summary(result: dict) -> None:
    """Rejected count (stdout) and warning (stderr) when a run skipped messages."""
    if result.get("rejected"):
        print(f"Rejected by Gmail (left on ISP): {result['rejected']}")
    if result.get("rejection_warning"):
        print(f"Warning: {result['rejection_warning']}", file=sys.stderr)


def _cmd_run(args: argparse.Namespace) -> None:
    setup_logging()
    config_path = args.config or str(get_config_path())
    try:
        # Run all IMAP accounts in one CLI invocation.
        result = run_all_accounts(config_path=config_path, dry_run=args.dry_run)
    except FileNotFoundError as e:
        print(f"Config not found: {e}", file=sys.stderr)
        sys.exit(1)
    except ValueError as e:
        print(f"Config error: {e}", file=sys.stderr)
        sys.exit(1)
    if result.get("error"):
        # Work done before the failure (imports, deletes, skips recorded earlier in this
        # run, in this mailbox or another account) already happened, so report it too.
        if any(result.get(k) for k in ("imported", "skipped_duplicate", "deleted")):
            _print_run_totals(result)
        _print_rejection_summary(result)
        print(f"Run error: {result['error']}", file=sys.stderr)
        sys.exit(1)
    _print_run_totals(result)
    _print_rejection_summary(result)
    if result.get("last_fetch_time"):
        print(f"Last fetch: {result['last_fetch_time']}")
    accounts = result.get("accounts") or []
    if len(accounts) > 1:
        for acct in accounts:
            aid = acct.get("account_id", "?")
            err = acct.get("error")
            if err:
                print(f"  [{aid}] error: {err}", file=sys.stderr)
            else:
                print(
                    f"  [{aid}] imported={acct.get('imported', 0)} "
                    f"skipped={acct.get('skipped_duplicate', 0)} deleted={acct.get('deleted', 0)}"
                )


def _state_db_path(config_path: str) -> Path:
    """State DB path from config.json (relative paths resolve next to the config)."""
    cfg = load_config(config_path, resolve_password=False)
    raw = (cfg.get("state") or {}).get("db_path", "state.db")
    db_path = Path(raw)
    if not db_path.is_absolute():
        db_path = Path(config_path).resolve().parent / db_path
    return db_path


def _cmd_rejections(args: argparse.Namespace) -> None:
    """List or clear persisted Gmail permanent rejections."""
    from .state import StateStore

    config_path = args.config or str(get_config_path())
    try:
        db_path = _state_db_path(config_path)
    except FileNotFoundError as e:
        print(f"Config not found: {e}", file=sys.stderr)
        sys.exit(1)
    except ValueError as e:
        print(f"Config error: {e}", file=sys.stderr)
        sys.exit(1)

    store = StateStore(str(db_path))
    store.connect()
    try:
        if args.rejections_command == "list":
            rows = store.list_rejections(account_id=args.account_id, mailbox=args.mailbox)
            if not rows:
                print("No persisted Gmail rejections.")
                return
            for row in rows:
                reason = row.get("reason") or "-"
                print(
                    f"[{row['account_id']}] mailbox={row['mailbox']!r} "
                    f"uidvalidity={row['uid_validity']} uid={row['uid']} "
                    f"at={row.get('created_at') or '-'} reason={reason}"
                )
            print(f"{len(rows)} rejection(s). Clear with: fetch2gmail rejections clear --all")
            return

        scoped = [
            flag
            for flag, given in (
                ("--account-id", args.account_id is not None),
                ("--mailbox", args.mailbox is not None),
                ("--uid", args.uid is not None),
            )
            if given
        ]
        if args.all and scoped:
            # --all promises "every rejection"; honoring a narrower filter would
            # silently clear only a subset, and ignoring it could clear far more
            # than intended. Make the caller choose.
            print(
                f"--all clears every rejection and cannot be combined with "
                f"{', '.join(scoped)}. Use --all alone, or drop --all and keep the filter(s).",
                file=sys.stderr,
            )
            sys.exit(1)
        has_filter = args.all or bool(scoped)
        if not has_filter:
            print(
                "Refusing to clear without a filter. Use --account-id, --mailbox, --uid, or --all.",
                file=sys.stderr,
            )
            sys.exit(1)
        removed = store.clear_rejections(
            account_id=args.account_id,
            mailbox=args.mailbox,
            uid=args.uid,
            rewind_watermark=not args.no_rewind,
        )
        print(f"Cleared {removed} rejection(s). They will be retried on the next run.")
    finally:
        store.close()


def _cmd_config(args: argparse.Namespace) -> None:
    if args.init:
        dest = Path.cwd() / "config.json"
        if dest.exists():
            print(f"{dest} already exists; not overwriting.", file=sys.stderr)
            sys.exit(1)
        # Prefer repo/config.example.json, then cwd
        example = Path(__file__).resolve().parents[2] / "config.example.json"
        if not example.exists():
            example = Path.cwd() / "config.example.json"
        if example.exists():
            import shutil
            shutil.copy(example, dest)
            print(f"Created {dest}. Edit and set IMAP password via environment (e.g. IMAP_PASSWORD).")
        else:
            # Embedded fallback
            _write_default_config(dest)
            print(f"Created {dest}. Edit and set IMAP password via environment (e.g. IMAP_PASSWORD).")
        return
    if args.validate:
        config_path = args.config or str(get_config_path())
        try:
            from .config import get_gmail_destinations_for_imap

            cfg = load_config(config_path, resolve_password=False)
            for acct in get_imap_accounts(cfg):
                get_gmail_destinations_for_imap(cfg, acct)
            print("Config OK.")
        except Exception as e:
            print(f"Invalid config: {e}", file=sys.stderr)
            sys.exit(1)
        return
    # No --init or --validate: show path and hint
    print(f"Config path: {get_config_path()}")
    print("Use --init to create config.json, --validate to check existing config.")


def _cmd_serve(args: argparse.Namespace) -> None:
    from .web_ui import serve
    serve(host=args.host, port=args.port, config_path=args.config)


# Single systemd service: web UI + built-in poller (no separate timer/oneshot)
_SYSTEMD_UNIT_TEMPLATE = """[Unit]
Description=Fetch2Gmail - web UI and background fetch
Documentation=https://github.com/yourusername/fetch2gmail
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
User={user}
Group={group}
Environment=FETCH2GMAIL_CONFIG={config_path}
WorkingDirectory={working_dir}
StandardOutput=journal
StandardError=journal
SyslogIdentifier=fetch2gmail
ExecStart={exec_start}
Restart=on-failure
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def _cmd_install_service(args: argparse.Namespace) -> None:
    """Generate systemd unit file and write to --output or stdout."""
    user = args.user
    data_dir = Path(args.dir).resolve()
    config_path = data_dir / "config.json"
    exec_path = args.exec or shutil.which("fetch2gmail")
    if not exec_path:
        print("Could not find fetch2gmail on PATH. Use --exec /path/to/fetch2gmail", file=sys.stderr)
        sys.exit(1)
    exec_path = str(Path(exec_path).resolve())
    content = _SYSTEMD_UNIT_TEMPLATE.format(
        user=user,
        group=user,
        config_path=config_path,
        working_dir=data_dir,
        exec_start=f"{exec_path} serve --host 0.0.0.0",
    )
    if args.output:
        out = Path(args.output)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(content, encoding="utf-8")
        print(f"Wrote {out}. Then: sudo systemctl daemon-reload && sudo systemctl enable fetch2gmail && sudo systemctl start fetch2gmail", file=sys.stderr)
    else:
        print(content)


def _cmd_set_ui_password(args: argparse.Namespace) -> None:
    """Prompt for username and password; store bcrypt hash in .ui_auth in config directory."""
    import getpass

    from .ui_auth import create_ui_auth

    config_path = Path(args.config or get_config_path()).resolve()
    config_dir = config_path.parent
    print(f"Storing UI auth in {config_dir / '.ui_auth'} (password is hashed, not stored in plain text).")
    username = input("Username: ").strip()
    if not username:
        print("Username cannot be empty.", file=sys.stderr)
        sys.exit(1)
    password = getpass.getpass("Password: ")
    if not password:
        print("Password cannot be empty.", file=sys.stderr)
        sys.exit(1)
    password_confirm = getpass.getpass("Confirm password: ")
    if password != password_confirm:
        print("Passwords do not match.", file=sys.stderr)
        sys.exit(1)
    create_ui_auth(config_dir, username, password)
    print("Done. The web UI will now require this username and password when you run it")


def _cmd_auth(args: argparse.Namespace) -> None:
    """Run minimal OAuth server to get token.json; then user copies it to headless device."""
    import threading
    import webbrowser

    from .auth_server import app

    cred_path = Path(args.credentials).resolve()
    # If the user did not override --token (still default "token.json"), automatically pick
    # token.json, token2.json, token3.json, ... in the current directory, so additional
    # accounts are easy to add without manually specifying --token.
    if args.token == "token.json":
        base_dir = Path.cwd()
        idx = 0
        while True:
            name = "token.json" if idx == 0 else f"token{idx + 1}.json"
            candidate = base_dir / name
            if not candidate.exists():
                token_path = candidate
                break
            idx += 1
    else:
        token_path = Path(args.token).resolve()
    if not cred_path.exists():
        print(f"Credentials file not found: {cred_path}", file=sys.stderr)
        print("Download credentials.json from Google Cloud (OAuth client, Web application).", file=sys.stderr)
        sys.exit(1)

    os.environ["FETCH2GMAIL_AUTH_CREDENTIALS"] = str(cred_path)
    os.environ["FETCH2GMAIL_AUTH_TOKEN"] = str(token_path)

    url = f"http://127.0.0.1:{args.port}/"

    def open_browser() -> None:
        import time
        time.sleep(1.5)
        webbrowser.open(url)

    threading.Thread(target=open_browser, daemon=True).start()
    token_name = token_path.name
    print(f"Opening {url} in your browser. Sign in with Google; {token_name} will be saved to {token_path}")
    print(f"Then copy credentials.json and {token_name} to your Odroid. Press Ctrl+C when done.")
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


def _write_default_config(dest: Path) -> None:
    """Write a default config.json to dest."""
    cfg = {
        "imap_accounts": [
            {
                "id": "default",
                "host": "imap.example.com",
                "port": 993,
                "username": "your-isp-email@example.com",
                "password_env": "IMAP_PASSWORD",
                "mailbox": "INBOX",
                "use_ssl": True,
                "delete_after_import": True,
                "never_mark_spam": True,
                "check_spam_folder": True,
                "spam_mailbox": None,
                "labels": None,
                "on_permanent_rejection": None,
                "folder_defaults": {
                    "never_mark_spam": None,
                    "process_for_calendar": None,
                    "failed_mailbox": None,
                    "archive_mailbox": None,
                },
                "spam_policy": {
                    "never_mark_spam": True,
                    "process_for_calendar": False,
                    "failed_mailbox": None,
                    "archive_mailbox": None,
                    "labels": None,
                },
                "extra_folders": [],
                "use_idle": True,
                "idle_refresh_minutes": 25,
                "since_date": None,
                "gmail_token_paths": [],
            }
        ],
        # Canonical: gmail_accounts (multi-account). Single-account setups will have one entry.
        "gmail_accounts": [
            {
                "use_label": False,
                "label": "ISP Mail",
                "credentials_path": "credentials.json",
                "token_path": "token.json",
            }
        ],
        "state": {"db_path": "state.db"},
        "ui": {"host": "127.0.0.1", "port": 8765},
        "poll_interval_minutes": 5,
    }
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def config_wizard_interactive() -> None:
    """Interactive wizard: prompt for IMAP host, user, etc., and write config.json."""
    print("Fetch2Gmail config wizard")
    host = input("IMAP host (e.g. imap.example.com): ").strip() or "imap.example.com"
    port = input("IMAP port [993]: ").strip() or "993"
    user = input("IMAP username (email): ").strip()
    mailbox = input("Mailbox [INBOX]: ").strip() or "INBOX"
    label = input("Gmail label for imported messages [ISP Mail]: ").strip() or "ISP Mail"
    db_path = input("State DB path [state.db]: ").strip() or "state.db"
    print("IMAP password: set via environment variable IMAP_PASSWORD (recommended) or password_env in config.")
    password_env = input("Environment variable for password [IMAP_PASSWORD]: ").strip() or "IMAP_PASSWORD"
    cred_path = input("Gmail OAuth credentials.json path [credentials.json]: ").strip() or "credentials.json"
    token_path = input("Gmail OAuth token path [token.json]: ").strip() or "token.json"
    cfg = {
        "imap_accounts": [
            {
                "id": "default",
                "host": host,
                "port": int(port),
                "username": user,
                "password_env": password_env,
                "mailbox": mailbox,
                "use_ssl": True,
                "delete_after_import": True,
                "never_mark_spam": True,
                "check_spam_folder": True,
                "spam_mailbox": None,
                "labels": None,
                "on_permanent_rejection": None,
                "folder_defaults": {
                    "never_mark_spam": None,
                    "process_for_calendar": None,
                    "failed_mailbox": None,
                    "archive_mailbox": None,
                },
                "spam_policy": {
                    "never_mark_spam": True,
                    "process_for_calendar": False,
                    "failed_mailbox": None,
                    "archive_mailbox": None,
                    "labels": None,
                },
                "extra_folders": [],
                "use_idle": True,
                "idle_refresh_minutes": 25,
                "since_date": None,
                "gmail_token_paths": [],
            }
        ],
        "gmail_accounts": [
            {
                "use_label": bool(label),
                "label": label or "ISP Mail",
                "credentials_path": cred_path,
                "token_path": token_path,
            }
        ],
        "state": {"db_path": db_path},
        "ui": {"host": "127.0.0.1", "port": 8765},
        "poll_interval_minutes": 5,
    }
    path = Path.cwd() / "config.json"
    with open(path, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    print(f"Wrote {path}. Set {password_env} and run 'fetch2gmail run' or start the UI.")


if __name__ == "__main__":
    main()

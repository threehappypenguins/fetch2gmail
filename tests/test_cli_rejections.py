"""CLI: rejections list/clear, run output, and default config keys."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from fetcher import cli
from fetcher.config import load_config
from fetcher.folder_policy import on_permanent_rejection_mode
from fetcher.state import StateStore


def _cfg(tmp_path: Path) -> Path:
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "imap_accounts": [
                    {"id": "isp1", "host": "imap.example.com", "username": "u", "password": "p"}
                ],
                "gmail_accounts": [{"token_path": "token.json"}],
                "state": {"db_path": "state.db"},
            }
        ),
        encoding="utf-8",
    )
    return path


def _seed(tmp_path: Path) -> None:
    store = StateStore(tmp_path / "state.db")
    store.connect()
    store.record_rejection("INBOX", 4, 9, account_id="isp1", reason="bad From")
    store.record_rejection("Work", 4, 12, account_id="isp1", reason="label")
    store.set_last_processed_uid("INBOX", 4, 10, account_id="isp1")
    store.close()


def _run(monkeypatch, cfg: Path, *argv: str) -> None:
    monkeypatch.setattr(sys, "argv", ["fetch2gmail", "--config", str(cfg), *argv])
    cli.main()


def _watermark(tmp_path: Path, mailbox: str = "INBOX") -> int | None:
    store = StateStore(tmp_path / "state.db")
    store.connect()
    try:
        return store.get_last_processed_uid(mailbox, 4, account_id="isp1")
    finally:
        store.close()


def test_rejections_list_shows_each_rejection(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _seed(tmp_path)
    _run(monkeypatch, cfg, "rejections", "list")
    out = capsys.readouterr().out
    assert "uid=9" in out and "uid=12" in out
    assert "bad From" in out
    assert "2 rejection(s)" in out


def test_rejections_list_filters_by_mailbox(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _seed(tmp_path)
    _run(monkeypatch, cfg, "rejections", "list", "--mailbox", "Work")
    out = capsys.readouterr().out
    assert "uid=12" in out and "uid=9" not in out


def test_rejections_list_empty(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _run(monkeypatch, cfg, "rejections", "list")
    assert "No persisted Gmail rejections" in capsys.readouterr().out


def test_rejections_clear_without_filter_refuses(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _seed(tmp_path)
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, cfg, "rejections", "clear")
    assert exc.value.code == 1
    assert "Refusing to clear" in capsys.readouterr().err
    store = StateStore(tmp_path / "state.db")
    store.connect()
    assert store.count_rejections() == 2
    store.close()


@pytest.mark.parametrize(
    "extra,named",
    [
        (["--account-id", "isp1"], "--account-id"),
        (["--mailbox", "INBOX"], "--mailbox"),
        (["--uid", "9"], "--uid"),
        (["--account-id", "isp1", "--uid", "9"], "--account-id, --uid"),
    ],
)
def test_rejections_clear_all_rejects_conflicting_filters_and_clears_nothing(
    tmp_path, monkeypatch, capsys, extra, named
):
    cfg = _cfg(tmp_path)
    _seed(tmp_path)
    with pytest.raises(SystemExit) as exc:
        _run(monkeypatch, cfg, "rejections", "clear", "--all", *extra)
    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "cannot be combined with" in err and named in err
    # Nothing was removed and the watermark did not move.
    store = StateStore(tmp_path / "state.db")
    store.connect()
    assert store.count_rejections() == 2
    store.close()
    assert _watermark(tmp_path) == 10


def test_rejections_clear_all_alone_still_clears_everything(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _seed(tmp_path)
    _run(monkeypatch, cfg, "rejections", "clear", "--all")
    assert "Cleared 2" in capsys.readouterr().out


def test_rejections_clear_one_uid_rewinds_watermark(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _seed(tmp_path)
    _run(monkeypatch, cfg, "rejections", "clear", "--account-id", "isp1", "--mailbox", "INBOX", "--uid", "9")
    assert "Cleared 1" in capsys.readouterr().out
    # Watermark was 10 (past uid 9): rewound to just below the cleared UID.
    assert _watermark(tmp_path) == 8


def test_rejections_clear_all_without_rewind_keeps_watermark(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _seed(tmp_path)
    _run(monkeypatch, cfg, "rejections", "clear", "--all", "--no-rewind")
    assert "Cleared 2" in capsys.readouterr().out
    assert _watermark(tmp_path) == 10
    store = StateStore(tmp_path / "state.db")
    store.connect()
    assert store.count_rejections() == 0
    store.close()


def test_rejections_clear_by_account_only_touches_that_account(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    _seed(tmp_path)
    store = StateStore(tmp_path / "state.db")
    store.connect()
    store.record_rejection("INBOX", 4, 5, account_id="other", reason="x")
    store.close()
    _run(monkeypatch, cfg, "rejections", "clear", "--account-id", "other")
    store = StateStore(tmp_path / "state.db")
    store.connect()
    assert store.count_rejections(account_id="isp1") == 2
    assert store.count_rejections(account_id="other") == 0
    store.close()


def test_run_output_reports_rejected_count_and_warning(tmp_path, monkeypatch, capsys):
    cfg = _cfg(tmp_path)
    fake = {
        "error": None,
        "imported": 3,
        "skipped_duplicate": 0,
        "deleted": 3,
        "rejected": 2,
        "rejection_warning": "isp1: Gmail permanently rejected 2 message(s)",
        "last_fetch_time": None,
        "accounts": [],
    }
    with patch("fetcher.cli.run_all_accounts", return_value=fake):
        cli._cmd_run(argparse.Namespace(config=str(cfg), dry_run=False))
    captured = capsys.readouterr()
    assert "Rejected by Gmail (left on ISP): 2" in captured.out
    assert "Gmail permanently rejected 2" in captured.err


def test_failed_run_still_reports_earlier_rejections(tmp_path, capsys):
    """Skips recorded before the failure were already advanced past; show them."""
    cfg = _cfg(tmp_path)
    fake = {
        "error": "isp2: Incomplete Gmail delivery for uid=5",
        "imported": 1,
        "skipped_duplicate": 0,
        "deleted": 1,
        "rejected": 2,
        "rejection_warning": "isp1: Gmail permanently rejected 2 message(s)",
        "last_fetch_time": None,
        "accounts": [],
    }
    with patch("fetcher.cli.run_all_accounts", return_value=fake):
        with pytest.raises(SystemExit) as exc:
            cli._cmd_run(argparse.Namespace(config=str(cfg), dry_run=False))
    assert exc.value.code == 1
    captured = capsys.readouterr()
    assert "Imported: 1, Skipped (duplicate): 0, Deleted from ISP: 1" in captured.out
    assert "Rejected by Gmail (left on ISP): 2" in captured.out
    assert "Gmail permanently rejected 2" in captured.err
    assert "Run error: isp2: Incomplete Gmail delivery" in captured.err


def test_failed_run_reports_totals_even_without_rejections(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    fake = {"error": "isp2: boom", "imported": 3, "skipped_duplicate": 1, "deleted": 3,
            "rejected": 0, "rejection_warning": None}
    with patch("fetcher.cli.run_all_accounts", return_value=fake):
        with pytest.raises(SystemExit):
            cli._cmd_run(argparse.Namespace(config=str(cfg), dry_run=False))
    captured = capsys.readouterr()
    assert "Imported: 3, Skipped (duplicate): 1, Deleted from ISP: 3" in captured.out
    assert "Rejected by Gmail" not in captured.out
    assert "Run error: isp2: boom" in captured.err


def test_failed_run_without_rejections_prints_only_the_error(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    fake = {"error": "boom", "imported": 0, "skipped_duplicate": 0, "deleted": 0,
            "rejected": 0, "rejection_warning": None}
    with patch("fetcher.cli.run_all_accounts", return_value=fake):
        with pytest.raises(SystemExit):
            cli._cmd_run(argparse.Namespace(config=str(cfg), dry_run=False))
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Run error: boom" in captured.err


def test_run_output_without_rejections_is_unchanged(tmp_path, capsys):
    cfg = _cfg(tmp_path)
    fake = {
        "error": None,
        "imported": 1,
        "skipped_duplicate": 0,
        "deleted": 1,
        "rejected": 0,
        "rejection_warning": None,
        "last_fetch_time": None,
        "accounts": [],
    }
    with patch("fetcher.cli.run_all_accounts", return_value=fake):
        cli._cmd_run(argparse.Namespace(config=str(cfg), dry_run=False))
    out = capsys.readouterr().out
    assert "Rejected by Gmail" not in out
    assert out.startswith("Imported: 1")


def test_default_config_writer_adds_keys_that_keep_1_4_2_behavior(tmp_path):
    dest = tmp_path / "config.json"
    cli._write_default_config(dest)
    raw = json.loads(dest.read_text(encoding="utf-8"))
    acct = raw["imap_accounts"][0]
    assert acct["labels"] is None
    assert acct["on_permanent_rejection"] is None
    assert acct["spam_policy"]["labels"] is None
    # Unset values resolve to the defaults used before 1.5.0.
    assert on_permanent_rejection_mode(acct) == "skip"
    load_config(str(dest), resolve_password=False)


def test_example_config_documents_new_keys():
    example = Path(__file__).resolve().parents[1] / "config.example.json"
    raw = json.loads(example.read_text(encoding="utf-8"))
    acct = raw["imap_accounts"][0]
    assert acct["labels"] is None
    assert acct["on_permanent_rejection"] == "skip"
    assert acct["spam_policy"]["labels"] is None

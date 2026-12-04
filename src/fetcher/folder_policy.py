"""
Per-folder import policy: spam/calendar flags, failed/archive mailboxes, extra folders.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_PRIMARY_MAILBOX = "INBOX"
ON_PERMANENT_REJECTION_SKIP = "skip"
ON_PERMANENT_REJECTION_STOP = "stop"


@dataclass(frozen=True)
class FolderPolicy:
    never_mark_spam: bool
    process_for_calendar: bool
    failed_mailbox: str | None
    archive_mailbox: str | None
    # None = unset (today's labels/INBOX/SPAM behavior). [] = archive with no labels.
    labels: list[str] | None = None


@dataclass(frozen=True)
class ExtraFolder:
    mailbox: str
    labels: list[str]
    never_mark_spam: bool | None = None
    process_for_calendar: bool | None = None
    failed_mailbox: str | None = None
    archive_mailbox: str | None = None


def _optional_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        s = value.strip().lower()
        if s in ("", "null", "none", "default"):
            return None
        if s in ("1", "true", "yes", "on"):
            return True
        if s in ("0", "false", "no", "off"):
            return False
    return bool(value)


def _optional_mailbox(value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    return s or None


def _policy_dict(raw: Any) -> dict[str, Any]:
    return dict(raw) if isinstance(raw, dict) else {}


def parse_labels(value: Any) -> list[str] | None:
    """
    Optional custom Gmail labels for the primary mailbox or junk folder.

    None (or a blank string) means unset, so today's default labels apply.
    A list (including an empty list) is explicit: [] means "no labels".
    """
    if value is None:
        return None
    if isinstance(value, list):
        return [str(x).strip() for x in value if str(x).strip()]
    if isinstance(value, str):
        if not value.strip():
            return None
        return [p.strip() for p in value.split(",") if p.strip()]
    return None


def primary_mailbox_name(imap_cfg: dict[str, Any]) -> str:
    """
    Configured primary mailbox, falling back to INBOX only when unset or empty.

    Non-empty values are returned exactly as configured (no strip or case change)
    so existing state.db watermark keys stay valid.

    Surrounding whitespace is deliberately kept here only as the state key. On the
    wire and in every comparison (``quote_mailbox``, ``mailbox_identity``, LIST
    matching, save-time checks, drain de-duplication) it is stripped, exactly as in
    1.4.2, so a stray space in the config box (``"INBOX "``) still selects INBOX.
    Sending it unstripped would break such configs after upgrading.
    """
    raw = imap_cfg.get("mailbox")
    if raw is None:
        return DEFAULT_PRIMARY_MAILBOX
    text = str(raw)
    if not text.strip():
        return DEFAULT_PRIMARY_MAILBOX
    return text


def on_permanent_rejection_mode(imap_cfg: dict[str, Any], *, warn: bool = False) -> str:
    """
    What to do when Gmail permanently rejects a message and no failed folder is usable.

    "skip" (default): record the rejection, leave the message on the ISP, continue.
    "stop": 1.4.2 behavior: set an error, do not advance the watermark, stop the mailbox.
    Unknown values fall back to "skip".
    """
    raw = imap_cfg.get("on_permanent_rejection")
    if raw is None:
        return ON_PERMANENT_REJECTION_SKIP
    text = str(raw).strip().lower()
    if text in ("", ON_PERMANENT_REJECTION_SKIP):
        return ON_PERMANENT_REJECTION_SKIP
    if text == ON_PERMANENT_REJECTION_STOP:
        return ON_PERMANENT_REJECTION_STOP
    if warn:
        logger.warning(
            "Unknown on_permanent_rejection %r; using %r",
            raw,
            ON_PERMANENT_REJECTION_SKIP,
        )
    return ON_PERMANENT_REJECTION_SKIP


def parse_extra_folders(imap_cfg: dict[str, Any]) -> list[ExtraFolder]:
    """Parse extra_folders from an IMAP account config."""
    raw = imap_cfg.get("extra_folders")
    if not isinstance(raw, list):
        return []
    out: list[ExtraFolder] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        mailbox = _optional_mailbox(item.get("mailbox"))
        if not mailbox:
            continue
        labels_raw = item.get("labels") or []
        if isinstance(labels_raw, str):
            labels = [p.strip() for p in labels_raw.split(",") if p.strip()]
        elif isinstance(labels_raw, list):
            labels = [str(x).strip() for x in labels_raw if str(x).strip()]
        else:
            labels = []
        out.append(
            ExtraFolder(
                mailbox=mailbox,
                labels=labels,
                never_mark_spam=_optional_bool(item.get("never_mark_spam")),
                process_for_calendar=_optional_bool(item.get("process_for_calendar")),
                failed_mailbox=_optional_mailbox(item.get("failed_mailbox")),
                archive_mailbox=_optional_mailbox(item.get("archive_mailbox")),
            )
        )
    return out


def has_extra_folders(imap_cfg: dict[str, Any]) -> bool:
    """True when at least one extra folder is configured."""
    return bool(parse_extra_folders(imap_cfg))


def _first_bool(*values: bool | None, default: bool) -> bool:
    for v in values:
        if v is not None:
            return v
    return default


def _first_mailbox(*values: str | None) -> str | None:
    for v in values:
        if v:
            return v
    return None


def resolve_primary_policy(imap_cfg: dict[str, Any]) -> FolderPolicy:
    """Policy for the primary mailbox."""
    defaults = _policy_dict(imap_cfg.get("folder_defaults"))
    account_nms = bool(imap_cfg.get("never_mark_spam", True))
    return FolderPolicy(
        never_mark_spam=account_nms,
        process_for_calendar=_first_bool(
            _optional_bool(imap_cfg.get("process_for_calendar")),
            _optional_bool(defaults.get("process_for_calendar")),
            default=False,
        ),
        failed_mailbox=_first_mailbox(
            _optional_mailbox(imap_cfg.get("failed_mailbox")),
            _optional_mailbox(defaults.get("failed_mailbox")),
        ),
        archive_mailbox=_first_mailbox(
            _optional_mailbox(imap_cfg.get("archive_mailbox")),
            _optional_mailbox(defaults.get("archive_mailbox")),
        ),
        labels=parse_labels(imap_cfg.get("labels")),
    )


def resolve_extra_folder_policy(
    imap_cfg: dict[str, Any],
    folder: ExtraFolder,
) -> FolderPolicy:
    """Policy for one extra_folders row."""
    defaults = _policy_dict(imap_cfg.get("folder_defaults"))
    account_nms = bool(imap_cfg.get("never_mark_spam", True))
    return FolderPolicy(
        never_mark_spam=_first_bool(
            folder.never_mark_spam,
            _optional_bool(defaults.get("never_mark_spam")),
            default=account_nms,
        ),
        process_for_calendar=_first_bool(
            folder.process_for_calendar,
            _optional_bool(defaults.get("process_for_calendar")),
            default=False,
        ),
        failed_mailbox=_first_mailbox(
            folder.failed_mailbox,
            _optional_mailbox(defaults.get("failed_mailbox")),
        ),
        archive_mailbox=_first_mailbox(
            folder.archive_mailbox,
            _optional_mailbox(defaults.get("archive_mailbox")),
        ),
    )


def _junk_never_mark_spam(spam: dict[str, Any], labels: list[str] | None) -> bool:
    configured = _first_bool(_optional_bool(spam.get("never_mark_spam")), default=True)
    if labels_force_never_mark_spam(labels):
        return True
    return configured


def labels_force_never_mark_spam(labels: list[str] | None) -> bool:
    """
    True when custom junk labels exclude SPAM.

    Gmail's spam classifier must not re-mark mail the user routed to other labels,
    so never_mark_spam is forced on in that case (see junk_never_mark_spam_forced).
    """
    return labels is not None and not labels_include_spam(labels)


def junk_never_mark_spam_forced(imap_cfg: dict[str, Any]) -> bool:
    """True when spam_policy.never_mark_spam=false is overridden by custom labels."""
    spam = _policy_dict(imap_cfg.get("spam_policy"))
    labels = parse_labels(spam.get("labels"))
    configured = _first_bool(_optional_bool(spam.get("never_mark_spam")), default=True)
    return labels_force_never_mark_spam(labels) and configured is False


def resolve_junk_policy(imap_cfg: dict[str, Any]) -> FolderPolicy:
    """
    Policy for the auto-detected junk/spam folder.

    Boolean fallbacks are fixed (never_mark_spam on, process_for_calendar off).
    failed/archive fall through spam_policy → folder_defaults → none.

    spam_policy.labels (when set) replaces the SPAM-only default. If those labels
    do not include SPAM, never_mark_spam is forced on.
    """
    spam = _policy_dict(imap_cfg.get("spam_policy"))
    defaults = _policy_dict(imap_cfg.get("folder_defaults"))
    labels = parse_labels(spam.get("labels"))
    return FolderPolicy(
        never_mark_spam=_junk_never_mark_spam(spam, labels),
        process_for_calendar=_first_bool(
            _optional_bool(spam.get("process_for_calendar")),
            default=False,
        ),
        failed_mailbox=_first_mailbox(
            _optional_mailbox(spam.get("failed_mailbox")),
            _optional_mailbox(defaults.get("failed_mailbox")),
        ),
        archive_mailbox=_first_mailbox(
            _optional_mailbox(spam.get("archive_mailbox")),
            _optional_mailbox(defaults.get("archive_mailbox")),
        ),
        labels=labels,
    )


def mailbox_identity(name: str) -> str:
    """
    Canonical identity for comparing IMAP mailbox names.

    Strips surrounding whitespace and quotes. Only INBOX is case-insensitive
    (IMAP); all other names preserve exact server case (Work ≠ work).
    """
    cleaned = str(name or "").strip().strip('"').strip()
    if cleaned.upper() == "INBOX":
        return "INBOX"
    return cleaned


def same_mailbox(a: str, b: str) -> bool:
    """True when a and b name the same mailbox under IMAP identity rules."""
    return mailbox_identity(a) == mailbox_identity(b)


def normalize_dest_mailbox(source: str, dest: str | None) -> str | None:
    """Return dest if usable; None when unset or equal to source (INBOX-only CI)."""
    if not dest:
        return None
    if same_mailbox(dest, source):
        return None
    return dest


def configured_move_destinations(imap_cfg: dict[str, Any]) -> list[str]:
    """
    Failed/archive destination mailbox names from primary, extras, and junk policy.

    Used so a same-fetch drain does not reprocess messages that were just moved
    into these folders.
    """
    names: list[str] = []
    seen: set[str] = set()

    def _add(raw: str | None) -> None:
        name = _optional_mailbox(raw)
        if not name:
            return
        key = mailbox_identity(name)
        if not key or key in seen:
            return
        seen.add(key)
        names.append(name)

    primary = resolve_primary_policy(imap_cfg)
    _add(primary.failed_mailbox)
    _add(primary.archive_mailbox)
    for folder in parse_extra_folders(imap_cfg):
        policy = resolve_extra_folder_policy(imap_cfg, folder)
        _add(policy.failed_mailbox)
        _add(policy.archive_mailbox)
    junk = resolve_junk_policy(imap_cfg)
    _add(junk.failed_mailbox)
    _add(junk.archive_mailbox)
    return names


def labels_include_spam(labels: list[str] | None) -> bool:
    """True if any label name is SPAM (case-insensitive)."""
    if not labels:
        return False
    return any(str(x).strip().upper() == "SPAM" for x in labels)


def mailboxes_to_verify(
    imap_cfg: dict[str, Any],
    *,
    include_primary: bool = True,
) -> list[str]:
    """
    Mailbox names that must exist on the ISP when saving config.

    Failed folders are not listed: they are created on first use. Archive folders
    are listed only when delete_after_import is on (copy-only mode never archives,
    so a stale archive name must not block saving). The junk override, extra
    folders and (when include_primary) a non-INBOX primary mailbox are always
    verified.
    """
    verify_archives = bool(imap_cfg.get("delete_after_import", True))
    names: list[str] = []
    seen: set[str] = set()

    def _add(raw: Any) -> None:
        name = _optional_mailbox(raw)
        if not name:
            return
        key = mailbox_identity(name)
        if not key or key in seen:
            return
        seen.add(key)
        names.append(name)

    if include_primary:
        primary = primary_mailbox_name(imap_cfg)
        if mailbox_identity(primary) != DEFAULT_PRIMARY_MAILBOX:
            _add(primary)
    defaults = _policy_dict(imap_cfg.get("folder_defaults"))
    spam = _policy_dict(imap_cfg.get("spam_policy"))
    if verify_archives:
        _add(imap_cfg.get("archive_mailbox"))
        _add(defaults.get("archive_mailbox"))
        _add(spam.get("archive_mailbox"))
    if bool(imap_cfg.get("check_spam_folder", True)):
        _add(imap_cfg.get("spam_mailbox"))
    for folder in parse_extra_folders(imap_cfg):
        _add(folder.mailbox)
        if verify_archives:
            _add(folder.archive_mailbox)
    return names

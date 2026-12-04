"""
Main fetch run: IMAP -> Gmail import -> state update -> delete from ISP.

Idempotency: UID + per-destination checks via RFC822 Message-ID and/or persisted
(source hash, destination) delivery records. A source hash alone never proves
delivery to every current route — newly added destinations still receive mail.
Dry-run skips Gmail and delete. Supports multiple Gmail accounts (per-IMAP routing
via gmail_token_paths).
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .config import (
    DEFAULT_IMAP_ACCOUNT_ID,
    _token_path_identity,
    get_gmail_destinations_for_imap,
    get_imap_account,
    get_imap_accounts,
    load_config,
)
from .folder_policy import (
    configured_move_destinations,
    junk_never_mark_spam_forced,
    mailbox_identity,
    normalize_dest_mailbox,
    on_permanent_rejection_mode,
    parse_extra_folders,
    primary_mailbox_name,
    resolve_extra_folder_policy,
    resolve_junk_policy,
    resolve_primary_policy,
    same_mailbox,
)
from .gmail_client import (
    SkipMessageError,
    _parse_message_id_from_raw,
    add_labels_to_message,
    find_gmail_message_id_by_rfc822,
    get_gmail_service,
    get_inbox_label_id,
    get_spam_label_id,
    get_unread_label_id,
    import_message,
    is_gmail_system_label_name,
    is_permanent_gmail_rejection,
)
from .imap_client import ImapImportSession
from .state import StateStore

logger = logging.getLogger(__name__)

# Gmail API user id
USER_ID = "me"

# Consecutive permanent rejections (skip mode, no usable failed folder) in one mailbox
# before the run is treated as a systematic failure: undo the streak and stop.
REJECTION_STREAK_LIMIT = 5

SPAM_FOLDER_MISSING_MSG = (
    "No ISP junk/spam folder found. Enter the folder name in "
    "Spam mailbox override, then Save."
)


def spam_folder_override_missing_msg(override: str) -> str:
    """UI/warning text when a configured spam_mailbox does not exist on the ISP."""
    return (
        f"ISP junk/spam folder {override!r} not found. "
        "Fix Spam mailbox override, then Save."
    )

# (service, label_id, inbox_label_id, unread_label_id, spam_label_id, destination_keys)
# destination_keys lists aliases for one mailbox (e.g. gmail:email + oauth:fingerprint).
GmailContext = tuple[Any, str | None, str, str, str, list[str]]


@dataclass
class _GmailLabelCache:
    """Per-fetch-run cache of labels.list results and name→id resolutions."""

    listed: dict[int, list[dict[str, Any]]] = field(default_factory=dict)
    resolved: dict[tuple[int, str], str] = field(default_factory=dict)


def _labels_for_service(
    service: Any, cache: _GmailLabelCache | None
) -> list[dict[str, Any]]:
    """Return Gmail labels for service; cache the list for the fetch run when given."""
    if cache is None:
        resp = service.users().labels().list(userId=USER_ID).execute()
        return list(resp.get("labels") or [])
    key = id(service)
    if key not in cache.listed:
        resp = service.users().labels().list(userId=USER_ID).execute()
        cache.listed[key] = list(resp.get("labels") or [])
    return cache.listed[key]


def _ensure_label(
    service: Any,
    label_name: str,
    *,
    cache: _GmailLabelCache | None = None,
) -> str:
    """
    Return label ID for given name; create if missing.

    Matches existing labels case-insensitively (so \"Sent\" finds system SENT).
    Never creates a label whose name is a reserved Gmail system label.
    When cache is provided, reuses labels.list and prior name→id lookups.
    """
    want = label_name.casefold()
    rkey = (id(service), want)
    if cache is not None and rkey in cache.resolved:
        return cache.resolved[rkey]
    labels = _labels_for_service(service, cache)
    for lab in labels:
        if str(lab.get("name") or "").casefold() == want:
            lid = str(lab["id"])
            if cache is not None:
                cache.resolved[rkey] = lid
            return lid
    if is_gmail_system_label_name(label_name):
        # System label IDs match their canonical names when the list call failed
        # to surface them; never call labels.create for reserved names.
        lid = label_name.strip().upper()
        if cache is not None:
            cache.resolved[rkey] = lid
        return lid
    body = {
        "name": label_name,
        "labelListVisibility": "labelShow",
        "messageListVisibility": "show",
    }
    created = service.users().labels().create(userId=USER_ID, body=body).execute()
    lid = str(created["id"])
    if cache is not None:
        cache.resolved[rkey] = lid
        cache.listed.setdefault(id(service), []).append(
            {"id": lid, "name": label_name, "type": "user"}
        )
    return lid


def _oauth_token_fingerprint(token_path: Path) -> str | None:
    """Stable id for one OAuth grant; changes when a different account reuses the file."""
    try:
        data = json.loads(token_path.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(data, dict):
        return None
    secret = str(data.get("refresh_token") or data.get("token") or "").strip()
    if not secret:
        return None
    digest = hashlib.sha256(secret.encode("utf-8")).hexdigest()[:32]
    return f"oauth:{digest}"


def gmail_destination_identities(service: Any, token_path: Path) -> list[str]:
    """
    All delivery-history identities for one Gmail mailbox.

    Always includes the OAuth-token fingerprint when available, and the mailbox
    email when getProfile succeeds. Check/record against every alias so a
    transient profile failure (gmail:... ↔ oauth:...) cannot miss a prior
    successful delivery and re-import mail without a Message-ID.
    """
    keys: list[str] = []
    seen: set[str] = set()

    def _add(key: str | None) -> None:
        if not key or key in seen:
            return
        seen.add(key)
        keys.append(key)

    try:
        profile = service.users().getProfile(userId=USER_ID).execute()
        email = str(profile.get("emailAddress") or "").strip().lower()
        if email:
            _add(f"gmail:{email}")
    except Exception:  # noqa: BLE001
        logger.debug("Could not resolve Gmail email for %s", token_path, exc_info=True)

    _add(_oauth_token_fingerprint(token_path))
    if not keys:
        _add(f"path:{_token_path_identity(token_path) or token_path.name}")
    return keys


def gmail_destination_identity(service: Any, token_path: Path) -> str:
    """Preferred (first) identity for logging / invalidation helpers."""
    return gmail_destination_identities(service, token_path)[0]


def destination_keys_for_token_invalidation(
    token_path: str | Path,
    config_dir: Path,
    *,
    credentials_path: str | Path | None = None,
) -> set[str]:
    """
    Keys whose delivery history should be cleared when a token is removed/replaced.

    Includes path-based legacy keys plus best-effort email/oauth identities.
    """
    raw = _token_path_identity(token_path) or "token.json"
    tp = Path(str(token_path))
    if not tp.is_absolute():
        tp = config_dir / tp
    keys: set[str] = {raw, tp.name, f"path:{raw}", f"path:{tp.name}"}
    fingerprint = _oauth_token_fingerprint(tp)
    if fingerprint:
        keys.add(fingerprint)
    try:
        cred = Path(credentials_path or "credentials.json")
        if not cred.is_absolute():
            cred = config_dir / cred
        if tp.exists() and cred.exists():
            service = get_gmail_service(cred, tp)
            keys.update(gmail_destination_identities(service, tp))
    except Exception:  # noqa: BLE001
        logger.debug("Could not resolve Gmail identity to invalidate for %s", tp, exc_info=True)
    return {k for k in keys if k}


def _build_gmail_contexts(
    gmail_accounts: list[dict[str, Any]],
    config_dir: Path,
    label_cache: _GmailLabelCache | None = None,
) -> list[GmailContext]:
    """
    Build list of (service, label_id, inbox, unread, spam, destination_keys).
    Paths in account dicts are resolved relative to config_dir.
    destination_keys are stable Gmail-account identities (email + oauth aliases).
    """
    contexts: list[GmailContext] = []
    for acct in gmail_accounts:
        cred_path = Path(acct.get("credentials_path", "credentials.json"))
        token_path_raw = acct.get("token_path", "token.json")
        token_path = Path(token_path_raw)
        if not cred_path.is_absolute():
            cred_path = config_dir / cred_path
        if not token_path.is_absolute():
            token_path = config_dir / token_path
        use_label = acct.get("use_label") if "use_label" in acct else bool((acct.get("label") or "").strip())
        label_name = (acct.get("label") or "ISP Mail").strip() if use_label else None
        service = get_gmail_service(cred_path, token_path)
        destination_keys = gmail_destination_identities(service, token_path)
        inbox_label_id = get_inbox_label_id(service, USER_ID)
        unread_label_id = get_unread_label_id(service, USER_ID)
        spam_label_id = get_spam_label_id(service, USER_ID)
        label_id = (
            _ensure_label(service, label_name, cache=label_cache) if label_name else None
        )
        contexts.append(
            (service, label_id, inbox_label_id, unread_label_id, spam_label_id, destination_keys)
        )
    return contexts


def _empty_result(
    *,
    error: str | None = None,
    account_id: str | None = None,
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "error": error,
        "imported": 0,
        "skipped_duplicate": 0,
        "deleted": 0,
        "spam_folder_warning": None,
        "rejected": 0,
        "rejection_warning": None,
    }
    if account_id is not None:
        out["account_id"] = account_id
    return out


@dataclass
class _DeliverResult:
    first_gmail_id: str | None
    all_succeeded: bool
    any_imported: bool
    all_already_had: bool
    skip_entire_message: bool
    message_id_header: str | None
    permanent_rejection: bool = False
    rejection_reason: str | None = None
    # Destinations that hold the message after this call: imported now OR already
    # there (Message-ID / state history). Lets callers tell a partial delivery from
    # a message no destination accepted.
    destinations_ok: int = 0

    @property
    def partial_delivery(self) -> bool:
        """
        A Gmail destination permanently rejected the message after another one
        already has it. Skipping or quarantining it would strand the remaining
        destinations, so callers must leave it retryable.

        ``skip_entire_message`` (no From/Sender/Reply-To) is deliberately excluded even
        when another destination already has the message. That defect is in the message
        itself, so every destination fails the same way and a retry can never succeed;
        treating it as partial would stall the mailbox forever on a message nobody can
        fix. It is skipped (or quarantined) like any unimportable message instead.
        """
        return (
            not self.all_succeeded
            and self.permanent_rejection
            and not self.skip_entire_message
            and self.destinations_ok > 0
        )


def _label_ids_for_names(
    service: Any,
    names: list[str],
    inbox_id: str,
    spam_id: str,
    *,
    cache: _GmailLabelCache | None = None,
) -> list[str]:
    """
    Resolve label names to Gmail label IDs.

    INBOX / SPAM use the pre-resolved IDs. Other reserved system names
    (SENT, TRASH, …) resolve via the API / canonical ID — never labels.create.
    UNREAD is skipped (import sets it from the ISP read flag).
    """
    out: list[str] = []
    seen: set[str] = set()
    for raw in names:
        name = str(raw).strip()
        if not name or name.upper() == "UNREAD":
            continue
        upper = name.upper()
        if upper == "INBOX":
            lid = inbox_id
        elif upper == "SPAM":
            lid = spam_id
        elif is_gmail_system_label_name(name):
            lid = _ensure_label(service, upper, cache=cache)
        else:
            lid = _ensure_label(service, name, cache=cache)
        if lid and lid not in seen:
            seen.add(lid)
            out.append(lid)
    return out


def _resolve_explicit_label_ids_by_dest(
    gmail_contexts: list[GmailContext],
    names: list[str],
    *,
    cache: _GmailLabelCache | None = None,
) -> list[list[str]]:
    """Resolve folder label names once per Gmail destination for this mailbox."""
    return [
        _label_ids_for_names(
            service,
            names,
            inbox_id,
            spam_id,
            cache=cache,
        )
        for service, _label_id, inbox_id, _unread, spam_id, _dest in gmail_contexts
    ]


def _deliver_to_gmail_destinations(
    *,
    gmail_contexts: list[GmailContext],
    raw: bytes,
    uid: int,
    account_id: str,
    message_hash: str,
    never_mark_spam: bool,
    mark_unread: bool,
    state: StateStore | None = None,
    log_prefix: str = "",
    deliver_as_spam: bool = False,
    explicit_label_names: list[str] | None = None,
    explicit_label_ids_by_dest: list[list[str]] | None = None,
    label_cache: _GmailLabelCache | None = None,
    process_for_calendar: bool = False,
) -> _DeliverResult:
    """
    Ensure every current Gmail destination has this message.

    A destination is skipped when Gmail already has the RFC822 Message-ID, or when
    state records a prior successful delivery of this source hash under any of
    that destination's identity aliases (gmail:email and/or oauth:fingerprint).
    Aggregate hash history alone never skips a destination that has not yet
    received the message (so new routes still get mail).

    When deliver_as_spam is True, imports use the SPAM system label (no INBOX,
    no user ISP label). never_mark_spam is the resolved per-folder value
    (policy defaults keep it True unless the folder sets No).

    When explicit_label_names is set and the message is already in Gmail,
    resolve the existing message and add those labels instead of skipping.
    Prefer explicit_label_ids_by_dest (resolved once per folder×destination)
    over resolving names on every message.
    """
    prefix = f"{log_prefix} " if log_prefix else ""
    message_id_header = _parse_message_id_from_raw(raw)
    first_gmail_id: str | None = None
    all_succeeded = True
    any_imported = False
    all_already_had = True
    skip_entire_message = False
    permanent_rejection = False
    rejection_reason: str | None = None
    destinations_ok = 0
    use_explicit = (
        explicit_label_ids_by_dest is not None or explicit_label_names is not None
    )

    def _explicit_ids_for(
        dest_idx: int,
        service: Any,
        inbox_label_id: str,
        spam_label_id: str,
    ) -> list[str]:
        if explicit_label_ids_by_dest is not None:
            if dest_idx < len(explicit_label_ids_by_dest):
                return list(explicit_label_ids_by_dest[dest_idx])
            return []
        return _label_ids_for_names(
            service,
            explicit_label_names or [],
            inbox_label_id,
            spam_label_id,
            cache=label_cache,
        )

    for idx, (
        service,
        label_id,
        inbox_label_id,
        unread_label_id,
        spam_label_id,
        destination_keys,
    ) in enumerate(gmail_contexts):
        try:
            # Label resolve/create is setup, not a message rejection. Only mark
            # permanent_rejection after import_message has been attempted.
            import_attempted = False
            dest_keys = list(destination_keys) if destination_keys else []
            dest_label = dest_keys[0] if dest_keys else f"account-{idx + 1}"
            existing_gmail_id: str | None = None
            already_here = False
            if message_id_header:
                existing_gmail_id = find_gmail_message_id_by_rfc822(
                    service, USER_ID, message_id_header
                )
                already_here = existing_gmail_id is not None
            if (
                not already_here
                and state is not None
                and message_hash
            ):
                stored_id = state.get_delivered_gmail_id(
                    message_hash, dest_keys, account_id=account_id
                )
                if stored_id is not None:
                    already_here = True
                    if stored_id and stored_id != "already-present":
                        existing_gmail_id = stored_id
                    logger.debug(
                        "%suid=%s already delivered to %s (hash+dest) [%s]",
                        prefix,
                        uid,
                        dest_label,
                        account_id,
                    )
            if already_here:
                if use_explicit:
                    if not existing_gmail_id and message_id_header:
                        existing_gmail_id = find_gmail_message_id_by_rfc822(
                            service, USER_ID, message_id_header
                        )
                    if existing_gmail_id:
                        label_ids = _explicit_ids_for(
                            idx, service, inbox_label_id, spam_label_id
                        )
                        # Already in Gmail: label apply is best-effort. Do not set
                        # import_attempted — a modify 400 must not quarantine mail
                        # that was never (re)imported. Permanent modify failures
                        # soft-skip like the unknown-ID path; 5xx stays incomplete.
                        labels_applied = False
                        try:
                            add_labels_to_message(
                                service, USER_ID, existing_gmail_id, label_ids
                            )
                            labels_applied = True
                        except Exception as e:
                            if not is_permanent_gmail_rejection(e):
                                raise
                            logger.warning(
                                "%suid=%s already in Gmail account %s [%s] but "
                                "label apply failed permanently; skipping: %s",
                                prefix,
                                uid,
                                idx + 1,
                                account_id,
                                e,
                            )
                        if first_gmail_id is None:
                            first_gmail_id = existing_gmail_id
                        if state is not None and message_hash:
                            state.record_hash_delivery_aliases(
                                message_hash,
                                dest_keys,
                                existing_gmail_id,
                                account_id=account_id,
                            )
                        if labels_applied:
                            logger.info(
                                "%sApplied labels to existing uid=%s -> Gmail "
                                "account %s id=%s [%s]",
                                prefix,
                                uid,
                                idx + 1,
                                existing_gmail_id,
                                account_id,
                            )
                    else:
                        # Already delivered but no resolvable Gmail ID (e.g. state
                        # only has "already-present" and no Message-ID). Skip label
                        # apply rather than failing the whole folder drain.
                        if state is not None and message_hash:
                            state.record_hash_delivery_aliases(
                                message_hash,
                                dest_keys,
                                "already-present",
                                account_id=account_id,
                            )
                        logger.warning(
                            "%suid=%s already in Gmail account %s [%s] but message "
                            "ID unknown; skipping explicit label apply",
                            prefix,
                            uid,
                            idx + 1,
                            account_id,
                        )
                else:
                    if state is not None and message_hash:
                        # Backfill every current alias so profile recovery stays linked.
                        state.record_hash_delivery_aliases(
                            message_hash,
                            dest_keys,
                            existing_gmail_id or "already-present",
                            account_id=account_id,
                        )
                    logger.debug(
                        "%suid=%s already in Gmail account %s [%s]",
                        prefix,
                        uid,
                        idx + 1,
                        account_id,
                    )
                destinations_ok += 1
                continue

            all_already_had = False
            if use_explicit:
                label_ids = _explicit_ids_for(
                    idx, service, inbox_label_id, spam_label_id
                )
            else:
                # Spam path: SPAM only (no user "ISP Mail" label).
                label_ids = [] if deliver_as_spam else ([label_id] if label_id else [])
            import_attempted = True
            gmail_id = import_message(
                service,
                USER_ID,
                raw,
                label_ids=label_ids,
                inbox_label_id=inbox_label_id,
                unread_label_id=unread_label_id,
                mark_unread=mark_unread,
                never_mark_spam=never_mark_spam,
                deliver_as_spam=deliver_as_spam and not use_explicit,
                spam_label_id=spam_label_id,
                explicit_labels=use_explicit,
                process_for_calendar=process_for_calendar,
            )
            any_imported = True
            destinations_ok += 1
            if first_gmail_id is None:
                first_gmail_id = gmail_id
            if state is not None and message_hash:
                state.record_hash_delivery_aliases(
                    message_hash,
                    dest_keys,
                    gmail_id,
                    account_id=account_id,
                )
            logger.info(
                "%sImported uid=%s -> Gmail account %s id=%s [%s]%s",
                prefix,
                uid,
                idx + 1,
                gmail_id,
                account_id,
                " (spam)" if deliver_as_spam else "",
            )
        except SkipMessageError as e:
            logger.warning(
                "Skipping uid=%s (no From/Sender/Reply-To) [%s]: %s",
                uid,
                account_id,
                e,
            )
            skip_entire_message = True
            permanent_rejection = True
            rejection_reason = f"no usable From/Sender/Reply-To: {e}"
            all_succeeded = False
            break
        except Exception as e:
            # HTTP 400 from label list/create must not quarantine mail.
            permanent_rejection = import_attempted and is_permanent_gmail_rejection(e)
            if permanent_rejection:
                rejection_reason = f"Gmail rejected the message: {e}"
            logger.exception(
                "Gmail import failed for uid=%s account %s [%s]: %s",
                uid,
                idx + 1,
                account_id,
                e,
            )
            all_succeeded = False
            break

    return _DeliverResult(
        first_gmail_id=first_gmail_id,
        all_succeeded=all_succeeded,
        any_imported=any_imported,
        all_already_had=all_already_had and all_succeeded,
        skip_entire_message=skip_entire_message,
        message_id_header=message_id_header,
        permanent_rejection=permanent_rejection,
        rejection_reason=rejection_reason,
        destinations_ok=destinations_ok,
    )


@dataclass
class _MailboxProcessResult:
    imported: int = 0
    skipped_duplicate: int = 0
    deleted: int = 0
    uid_validity: int = 0
    error: str | None = None
    fatal: bool = False  # True → stop the whole run (IMAP/Gmail hard failure)
    rejected: int = 0  # permanently rejected this run and left on the ISP
    rejection_warnings: list[str] = field(default_factory=list)


@dataclass
class _RejectionTally:
    """Run-level rejection count and warning text across primary, extras and junk."""

    count: int = 0
    items: list[str] = field(default_factory=list)

    def add(self, res: _MailboxProcessResult) -> None:
        self.count += res.rejected
        self.items.extend(res.rejection_warnings)

    def warning_text(self) -> str | None:
        if not self.items:
            return None
        shown = "; ".join(self.items[:10])
        more = f" (+{len(self.items) - 10} more)" if len(self.items) > 10 else ""
        return (
            f"Gmail permanently rejected {self.count} message(s); they were left on "
            f"the ISP and skipped: {shown}{more}. Fix the cause, then run "
            "'fetch2gmail rejections clear' to retry."
        )


def _state_processing_lock(state: Any, account_id: str, *, dry_run: bool) -> Any:
    """Acquire state.processing_lock(account_id) when state provides it (no-op for dry_run)."""
    if dry_run:
        return nullcontext()
    lock_fn = getattr(state, "processing_lock", None)
    if callable(lock_fn):
        return lock_fn(account_id)
    return nullcontext()


def _process_mailbox(
    *,
    imap: ImapImportSession,
    mailbox: str,
    state: StateStore,
    account_id: str,
    gmail_accounts: list[dict[str, Any]],
    config_dir: Path,
    gmail_contexts: list[GmailContext],
    delete_after_import: bool,
    never_mark_spam: bool,
    since_date: Any,
    dry_run: bool,
    only_new: bool,
    deliver_as_spam: bool = False,
    log_prefix: str = "",
    process_for_calendar: bool = False,
    failed_mailbox: str | None = None,
    archive_mailbox: str | None = None,
    explicit_label_names: list[str] | None = None,
    label_cache: _GmailLabelCache | None = None,
    on_permanent_rejection: str = "skip",
) -> tuple[_MailboxProcessResult, list[GmailContext]]:
    """
    Drain one IMAP mailbox into Gmail.

    only_new: UID > last_processed (run_once). False: all UIDs (copy-all).
    mark_unread for only_new is always True; for copy-all, preserves \\Seen.
    Explicit folder labels are resolved once per Gmail destination for this mailbox.
    """
    result = _MailboxProcessResult()
    imap.select_mailbox(mailbox)
    try:
        result.uid_validity = imap.get_uid_validity()
    except Exception as e:
        logger.exception("IMAP connect (UIDVALIDITY) failed [%s] mailbox=%s: %s", account_id, mailbox, e)
        result.error = str(e)
        result.fatal = True
        return result, gmail_contexts

    # Hold the shared/per-account processing lock across reading the watermark,
    # searching UIDs, and updating state so concurrent ``clear_rejections`` calls
    # (including from the CLI in another process) cannot rewind a watermark and
    # have an in-flight fetch overwrite that rewind.
    with _state_processing_lock(state, account_id, dry_run=dry_run):
        return _process_mailbox_locked(
            result=result,
            imap=imap,
            mailbox=mailbox,
            state=state,
            account_id=account_id,
            gmail_accounts=gmail_accounts,
            config_dir=config_dir,
            gmail_contexts=gmail_contexts,
            delete_after_import=delete_after_import,
            never_mark_spam=never_mark_spam,
            since_date=since_date,
            dry_run=dry_run,
            only_new=only_new,
            deliver_as_spam=deliver_as_spam,
            log_prefix=log_prefix,
            process_for_calendar=process_for_calendar,
            failed_mailbox=failed_mailbox,
            archive_mailbox=archive_mailbox,
            explicit_label_names=explicit_label_names,
            label_cache=label_cache,
            on_permanent_rejection=on_permanent_rejection,
        )


def _process_mailbox_locked(
    *,
    result: _MailboxProcessResult,
    imap: ImapImportSession,
    mailbox: str,
    state: StateStore,
    account_id: str,
    gmail_accounts: list[dict[str, Any]],
    config_dir: Path,
    gmail_contexts: list[GmailContext],
    delete_after_import: bool,
    never_mark_spam: bool,
    since_date: Any,
    dry_run: bool,
    only_new: bool,
    deliver_as_spam: bool,
    log_prefix: str,
    process_for_calendar: bool,
    failed_mailbox: str | None,
    archive_mailbox: str | None,
    explicit_label_names: list[str] | None,
    label_cache: _GmailLabelCache | None,
    on_permanent_rejection: str,
) -> tuple[_MailboxProcessResult, list[GmailContext]]:
    prefix = log_prefix or ("Copy-all" if not only_new else "")
    if label_cache is None:
        label_cache = _GmailLabelCache()
    explicit_label_ids_by_dest: list[list[str]] | None = None
    label_pre_resolve_done = False

    last_uid = None
    if only_new:
        last_uid = state.get_last_processed_uid(
            mailbox, result.uid_validity, account_id=account_id
        )
    try:
        uids = imap.search_uids(last_processed_uid=last_uid, since=since_date)
    except Exception as e:
        logger.exception("IMAP fetch failed [%s] mailbox=%s: %s", account_id, mailbox, e)
        result.error = str(e)
        result.fatal = True
        return result, gmail_contexts

    if not uids:
        logger.info(
            "%smailbox=%s: no UIDs to process (last_uid=%s uidvalidity=%s) [%s]",
            (prefix + " ") if prefix else "",
            mailbox,
            last_uid,
            result.uid_validity,
            account_id,
        )

    # UIDs Gmail permanently rejected on an earlier run (left on the ISP). Skipped
    # without re-fetching, including after restarts, and never counted as imported.
    rejected_uids = set(
        state.rejected_uids(mailbox, result.uid_validity, account_id=account_id)
    )
    # Consecutive skip-mode rejections in this run, and the watermark to restore if
    # that streak trips the systematic-failure guard.
    streak_uids: list[int] = []
    streak_base: int | None = last_uid

    for uid in uids:
        if uid in rejected_uids:
            logger.info(
                "Skipping uid=%s mailbox=%s: previously rejected by Gmail and left on "
                "the ISP (run 'fetch2gmail rejections clear' to retry) [%s]",
                uid,
                mailbox,
                account_id,
            )
            if only_new and not dry_run:
                state.set_last_processed_uid(
                    mailbox, result.uid_validity, uid, account_id=account_id
                )
            continue
        try:
            msg = imap.fetch_uid(uid, result.uid_validity)
        except Exception as e:
            logger.exception(
                "IMAP FETCH failed for uid=%s [%s] mailbox=%s: %s",
                uid,
                account_id,
                mailbox,
                e,
            )
            result.error = str(e)
            result.fatal = True
            return result, gmail_contexts
        if msg is None:
            logger.warning(
                "IMAP FETCH returned no body for uid=%s [%s] mailbox=%s; stopping to retry later",
                uid,
                account_id,
                mailbox,
            )
            break

        if dry_run:
            logger.info(
                "[DRY-RUN] Would import uid=%s mailbox=%s (hash=%s) [%s]%s",
                msg.uid,
                mailbox,
                msg.message_hash[:16],
                account_id,
                " (spam)" if deliver_as_spam else "",
            )
            result.imported += 1
            continue

        if not gmail_contexts:
            try:
                gmail_contexts = _build_gmail_contexts(
                    gmail_accounts, config_dir, label_cache=label_cache
                )
            except Exception as e:
                logger.exception("Gmail API init failed [%s]: %s", account_id, e)
                result.error = str(e)
                result.fatal = True
                return result, gmail_contexts

        if explicit_label_names is not None and not label_pre_resolve_done:
            label_pre_resolve_done = True
            try:
                explicit_label_ids_by_dest = _resolve_explicit_label_ids_by_dest(
                    gmail_contexts,
                    explicit_label_names,
                    cache=label_cache,
                )
            except Exception as e:
                # Permanent label setup errors still abort the mailbox. Transient
                # API failures fall through with per-message resolve so one blip
                # does not skip every UID for this run.
                if is_permanent_gmail_rejection(e):
                    logger.exception(
                        "Gmail label setup failed [%s] mailbox=%s: %s",
                        account_id,
                        mailbox,
                        e,
                    )
                    result.error = (
                        f"Gmail label setup failed for mailbox={mailbox}: {e}"
                    )
                    return result, gmail_contexts
                logger.warning(
                    "Gmail label pre-resolve failed [%s] mailbox=%s; "
                    "resolving labels per message: %s",
                    account_id,
                    mailbox,
                    e,
                )

        mark_unread = True if only_new else (not msg.is_seen)
        deliver = _deliver_to_gmail_destinations(
            gmail_contexts=gmail_contexts,
            raw=msg.raw,
            uid=msg.uid,
            account_id=account_id,
            message_hash=msg.message_hash,
            never_mark_spam=never_mark_spam,
            mark_unread=mark_unread,
            state=state,
            log_prefix=prefix,
            deliver_as_spam=deliver_as_spam,
            explicit_label_names=explicit_label_names,
            explicit_label_ids_by_dest=explicit_label_ids_by_dest,
            label_cache=label_cache,
            process_for_calendar=process_for_calendar,
        )

        # Copy-only mode leaves the ISP mailbox untouched: no failed/archive moves.
        failed_dest = (
            normalize_dest_mailbox(mailbox, failed_mailbox)
            if delete_after_import
            else None
        )
        # A partial delivery (one destination has the message, a later one rejected it)
        # is neither skipped nor quarantined: either would strand the remaining
        # destinations. It falls through to the incomplete-delivery stop below, so the
        # UID is retried; destinations that already have it are recognized and skipped.
        if deliver.skip_entire_message or (
            not deliver.all_succeeded
            and deliver.permanent_rejection
            and not deliver.partial_delivery
        ):
            failed_ready = False
            if failed_dest:
                try:
                    # Lazy: the failed folder is created only on the first rejection.
                    imap.ensure_mailbox_exists(failed_dest)
                    failed_ready = True
                except Exception as e:  # noqa: BLE001
                    if on_permanent_rejection == "stop":
                        result.error = (
                            f"Could not create failed folder {failed_dest!r} "
                            f"for uid={msg.uid}: {e}"
                        )
                        logger.warning(
                            "Stopping mailbox=%s; could not create failed folder %r [%s]: %s",
                            mailbox,
                            failed_dest,
                            account_id,
                            e,
                        )
                        break
                    logger.warning(
                        "Could not create failed folder %r for uid=%s [%s]; leaving the "
                        "message on the ISP and recording the rejection: %s",
                        failed_dest,
                        msg.uid,
                        account_id,
                        e,
                    )
            if failed_ready:
                try:
                    imap.move_uid(msg.uid, failed_dest)
                    logger.info(
                        "Moved uid=%s mailbox=%s to failed folder %r [%s]",
                        msg.uid,
                        mailbox,
                        failed_dest,
                        account_id,
                    )
                except Exception as e:
                    result.error = (
                        f"Move to failed folder {failed_dest!r} failed for uid={msg.uid}: {e}"
                    )
                    logger.warning(
                        "Stopping mailbox=%s; could not move uid=%s to %r [%s]: %s",
                        mailbox,
                        msg.uid,
                        failed_dest,
                        account_id,
                        e,
                    )
                    break
                streak_uids.clear()
                streak_base = msg.uid
                state.set_last_processed_uid(
                    mailbox, result.uid_validity, msg.uid, account_id=account_id
                )
                continue

            if on_permanent_rejection == "stop":
                # 1.4.2 behavior: leave the watermark alone so the same UID retries
                # next cycle (SkipMessageError and HTTP 400 share this path).
                result.error = (
                    f"Gmail rejected uid={msg.uid} "
                    f"(permanent; no failed folder configured)"
                )
                logger.warning(
                    "Stopping mailbox=%s after permanent rejection for uid=%s [%s]",
                    mailbox,
                    msg.uid,
                    account_id,
                )
                break

            reason = deliver.rejection_reason or "permanent Gmail rejection"
            if len(streak_uids) + 1 >= REJECTION_STREAK_LIMIT:
                # Systematic failure (bad label, account problem, or Gmail returning 400
                # for everything): undo this streak and stop rather than skipping mail.
                restore_to = (
                    streak_base
                    if streak_base is not None
                    else max(0, streak_uids[0] - 1)
                )
                # One transaction: drop the streak's records and restore the watermark
                # together, so an interruption cannot strand messages below the
                # watermark with no rejection record.
                state.undo_rejection_streak(
                    mailbox,
                    result.uid_validity,
                    streak_uids,
                    restore_to,
                    account_id=account_id,
                )
                # Each streak UID appended exactly one warning, and this branch only runs
                # with at least REJECTION_STREAK_LIMIT - 1 streak entries, so the streak's
                # warnings are always the last len(streak_uids) items.
                del result.rejection_warnings[-len(streak_uids):]
                result.rejected -= len(streak_uids)
                streak_list = ", ".join(str(u) for u in [*streak_uids, msg.uid])
                result.error = (
                    f"Stopped after {REJECTION_STREAK_LIMIT} consecutive permanent Gmail "
                    f"rejections in mailbox={mailbox!r} (uids {streak_list}). These were "
                    "not skipped and were left on the ISP. This usually means a Gmail "
                    "label or account problem; fix it and run again, or set "
                    "on_permanent_rejection to \"stop\" for the old blocking behavior."
                )
                logger.error(
                    "Stopping mailbox=%s after %s consecutive permanent rejections "
                    "(uids %s) [%s]; watermark restored to %s",
                    mailbox,
                    REJECTION_STREAK_LIMIT,
                    streak_list,
                    account_id,
                    restore_to,
                )
                break

            # Skip mode: remember the rejection so it is not retried (including after a
            # restart), advance past it, leave the message on the ISP, and continue.
            state.record_rejection(
                mailbox,
                result.uid_validity,
                msg.uid,
                message_hash=msg.message_hash,
                reason=reason,
                account_id=account_id,
            )
            state.set_last_processed_uid(
                mailbox, result.uid_validity, msg.uid, account_id=account_id
            )
            streak_uids.append(msg.uid)
            result.rejected += 1
            result.rejection_warnings.append(
                f"uid={msg.uid} in {mailbox!r} ({reason})"
            )
            logger.warning(
                "Gmail permanently rejected uid=%s mailbox=%s [%s] and no failed folder is "
                "usable; message left on the ISP and skipped: %s",
                msg.uid,
                mailbox,
                account_id,
                reason,
            )
            continue

        # Any message that is not a skip-mode rejection ends the streak.
        streak_uids.clear()
        streak_base = msg.uid

        if not deliver.all_succeeded:
            if deliver.partial_delivery:
                result.error = (
                    f"Incomplete Gmail delivery for uid={msg.uid}: "
                    f"{deliver.destinations_ok} destination(s) have it, but another "
                    f"permanently rejected it ({deliver.rejection_reason}). Left on the "
                    "ISP and not skipped so the remaining destination can be retried; "
                    "fix that destination and run again."
                )
            else:
                result.error = (
                    f"Incomplete Gmail delivery for uid={msg.uid} "
                    f"(one or more destinations failed)"
                )
            logger.warning(
                "Stopping mailbox=%s after incomplete delivery for uid=%s [%s]",
                mailbox,
                msg.uid,
                account_id,
            )
            break

        if deliver.all_already_had:
            result.skipped_duplicate += 1
            state.record_import(
                msg.message_hash,
                "already-present",
                mailbox,
                result.uid_validity,
                msg.uid,
                account_id=account_id,
            )
            try:
                _remove_from_source(
                    imap,
                    mailbox=mailbox,
                    uid=msg.uid,
                    account_id=account_id,
                    archive_mailbox=archive_mailbox,
                    delete_after_import=delete_after_import,
                    result=result,
                    already=True,
                )
            except Exception as e:
                result.error = f"Archive move failed for uid={msg.uid}: {e}"
                logger.warning(
                    "Stopping mailbox=%s after archive failure for uid=%s [%s]: %s",
                    mailbox,
                    msg.uid,
                    account_id,
                    e,
                )
                break
            state.set_last_processed_uid(
                mailbox, result.uid_validity, msg.uid, account_id=account_id
            )
            continue

        # Stop when nothing was imported or no Gmail ID came back (same for
        # only_new and copy-all).
        if not deliver.any_imported or deliver.first_gmail_id is None:
            result.error = f"Empty Gmail import result for uid={msg.uid}"
            logger.warning(
                "Stopping mailbox=%s after empty import result for uid=%s [%s]",
                mailbox,
                msg.uid,
                account_id,
            )
            break

        gmail_id_for_record = deliver.first_gmail_id or "already-present"
        state.record_import(
            msg.message_hash,
            gmail_id_for_record,
            mailbox,
            result.uid_validity,
            msg.uid,
            account_id=account_id,
        )
        result.imported += 1
        try:
            _remove_from_source(
                imap,
                mailbox=mailbox,
                uid=msg.uid,
                account_id=account_id,
                archive_mailbox=archive_mailbox,
                delete_after_import=delete_after_import,
                result=result,
                already=False,
            )
        except Exception as e:
            result.error = f"Archive move failed for uid={msg.uid}: {e}"
            logger.warning(
                "Stopping mailbox=%s after archive failure for uid=%s [%s]: %s",
                mailbox,
                msg.uid,
                account_id,
                e,
            )
            break
        state.set_last_processed_uid(
            mailbox, result.uid_validity, msg.uid, account_id=account_id
        )

    return result, gmail_contexts


def _remove_from_source(
    imap: ImapImportSession,
    *,
    mailbox: str,
    uid: int,
    account_id: str,
    archive_mailbox: str | None,
    delete_after_import: bool,
    result: _MailboxProcessResult,
    already: bool,
) -> None:
    """Archive (move) after success, otherwise delete when configured.

    When delete_after_import is False (copy-only), leave the source folder alone.
    When archive is set but equals the source mailbox, leave the message in place
    (do not fall through to delete).

    Raises on archive move failure so the caller can stop without advancing the UID.
    Delete failures are logged only (message is already in Gmail).
    """
    if not delete_after_import:
        return
    if archive_mailbox and str(archive_mailbox).strip():
        archive = normalize_dest_mailbox(mailbox, archive_mailbox)
        if archive:
            try:
                imap.move_uid(uid, archive)
                result.deleted += 1
                logger.info(
                    "Moved uid=%s mailbox=%s to archive %r [%s]",
                    uid,
                    mailbox,
                    archive,
                    account_id,
                )
            except Exception as e:
                logger.warning(
                    "Archive move failed for uid=%s [%s] mailbox=%s -> %s: %s",
                    uid,
                    account_id,
                    mailbox,
                    archive,
                    e,
                )
                raise
            return
        # Explicit self-archive: message is already where it should stay.
        return
    try:
        imap.delete_uid(uid)
        result.deleted += 1
    except Exception as e:
        if already:
            logger.warning(
                "Delete (already in Gmail) failed for uid=%s [%s] mailbox=%s: %s",
                uid,
                account_id,
                mailbox,
                e,
            )
        else:
            logger.exception(
                "Delete failed for uid=%s (already in Gmail) [%s] mailbox=%s: %s",
                uid,
                account_id,
                mailbox,
                e,
            )


def _join_warning(current: str | None, message: str) -> str:
    if not current:
        return message
    if message in current:
        return current
    return f"{current} {message}"


def _drain_extra_and_junk(
    *,
    imap: ImapImportSession,
    imap_cfg: dict[str, Any],
    primary_mailbox: str,
    state: StateStore,
    account_id: str,
    gmail_accounts: list[dict[str, Any]],
    config_dir: Path,
    gmail_contexts: list[GmailContext],
    delete_after_import: bool,
    since_date: Any,
    dry_run: bool,
    only_new: bool,
    check_spam_folder: bool,
    spam_mailbox_override: str | None,
    run_error: str | None,
    label_cache: _GmailLabelCache | None = None,
    on_permanent_rejection: str = "skip",
    rejection_tally: _RejectionTally | None = None,
) -> tuple[int, int, int, str | None, str | None, list[GmailContext]]:
    """Drain extra folders, then auto-detected junk if it was not already drained."""
    imported = 0
    skipped = 0
    deleted = 0
    warning: str | None = None
    primary_key = mailbox_identity(primary_mailbox)
    drained = {primary_key}
    move_dest_keys: set[str] = set()
    # When moves are enabled, never drain configured archive/failed destinations
    # in the same fetch (messages just moved there must stay put).
    if delete_after_import:
        for dest in configured_move_destinations(imap_cfg):
            move_dest_keys.add(mailbox_identity(dest))
            drained.add(mailbox_identity(dest))
    if label_cache is None:
        label_cache = _GmailLabelCache()

    if not run_error:
        for extra in parse_extra_folders(imap_cfg):
            if same_mailbox(extra.mailbox, primary_mailbox):
                logger.info(
                    "Extra folder %r is the primary mailbox [%s]; skipping",
                    extra.mailbox,
                    account_id,
                )
                continue
            extra_key = mailbox_identity(extra.mailbox)
            if extra_key in drained:
                if extra_key in move_dest_keys:
                    reason = "a failed/archive move destination (messages moved there stay put)"
                else:
                    reason = "already drained in this run"
                logger.info(
                    "Extra folder %r skipped: %s [%s]",
                    extra.mailbox,
                    reason,
                    account_id,
                )
                continue
            try:
                exists = imap.mailbox_exists(extra.mailbox)
            except Exception as e:  # noqa: BLE001
                warning = _join_warning(
                    warning,
                    f"Could not check ISP folder {extra.mailbox!r}: {e}",
                )
                continue
            if not exists:
                missing = (
                    f"ISP folder {extra.mailbox!r} not found. Fix the folder name, then Save."
                )
                warning = _join_warning(warning, missing)
                logger.warning("%s [%s]", missing, account_id)
                continue
            policy = resolve_extra_folder_policy(imap_cfg, extra)
            logger.info(
                "Draining ISP folder %r → %s [%s]",
                extra.mailbox,
                ", ".join(extra.labels) or "(no labels)",
                account_id,
            )
            res, gmail_contexts = _process_mailbox(
                imap=imap,
                mailbox=extra.mailbox,
                state=state,
                account_id=account_id,
                gmail_accounts=gmail_accounts,
                config_dir=config_dir,
                gmail_contexts=gmail_contexts,
                delete_after_import=delete_after_import,
                never_mark_spam=policy.never_mark_spam,
                since_date=since_date,
                dry_run=dry_run,
                only_new=only_new,
                deliver_as_spam=False,
                log_prefix="Folder" if only_new else "Copy-all folder",
                process_for_calendar=policy.process_for_calendar,
                failed_mailbox=policy.failed_mailbox,
                archive_mailbox=policy.archive_mailbox,
                explicit_label_names=extra.labels,
                label_cache=label_cache,
                on_permanent_rejection=on_permanent_rejection,
            )
            imported += res.imported
            skipped += res.skipped_duplicate
            deleted += res.deleted
            if rejection_tally is not None:
                rejection_tally.add(res)
            drained.add(mailbox_identity(extra.mailbox))
            if res.error:
                if res.fatal:
                    warning = _join_warning(
                        warning,
                        f"ISP folder {extra.mailbox!r} could not be read: {res.error}",
                    )
                    logger.warning(
                        "Extra folder drain failed [%s] mailbox=%s: %s",
                        account_id,
                        extra.mailbox,
                        res.error,
                    )
                else:
                    run_error = res.error
                    break

    if check_spam_folder and not run_error:
        junk_folders: list[str] = []
        junk_list_error: str | None = None
        try:
            junk_folders = imap.find_junk_mailboxes(override=spam_mailbox_override)
        except Exception as e:  # noqa: BLE001
            label = (
                spam_mailbox_override.strip()
                if isinstance(spam_mailbox_override, str)
                and spam_mailbox_override.strip()
                else "junk/spam"
            )
            junk_list_error = f"ISP junk folder {label!r} could not be read: {e}"

        if junk_list_error:
            warning = _join_warning(warning, junk_list_error)
            logger.warning("%s [%s]", junk_list_error, account_id)
        elif not junk_folders:
            missing = (
                spam_folder_override_missing_msg(spam_mailbox_override)
                if spam_mailbox_override
                else SPAM_FOLDER_MISSING_MSG
            )
            warning = _join_warning(warning, missing)
            logger.warning("%s [%s]", missing, account_id)
        else:
            junk_policy = resolve_junk_policy(imap_cfg)
            junk_target = (
                "Gmail Spam"
                if junk_policy.labels is None
                else ", ".join(junk_policy.labels) or "(no labels)"
            )
            if junk_never_mark_spam_forced(imap_cfg):
                logger.info(
                    "spam_policy.labels do not include SPAM; never_mark_spam is forced on "
                    "for the junk folder [%s]",
                    account_id,
                )
            for junk in junk_folders:
                if run_error:
                    break
                junk_key = mailbox_identity(junk)
                if junk_key == primary_key:
                    # Already drained with the primary mailbox settings this run.
                    spam_cfg = imap_cfg.get("spam_policy")
                    spam_cfg = spam_cfg if isinstance(spam_cfg, dict) else {}
                    ignored = junk_policy.labels is not None or bool(
                        spam_cfg.get("failed_mailbox") or spam_cfg.get("archive_mailbox")
                    )
                    if ignored:
                        logger.warning(
                            "ISP junk folder %r is the primary mailbox [%s]; it is drained "
                            "once with the primary settings and spam_policy labels/move "
                            "settings are ignored for it",
                            junk,
                            account_id,
                        )
                    else:
                        logger.info(
                            "ISP junk folder %r is the primary mailbox [%s]; drained once "
                            "with primary settings, skipping junk pass",
                            junk,
                            account_id,
                        )
                    continue
                if junk_key in drained:
                    if junk_key in move_dest_keys:
                        reason = "a failed/archive move destination (messages moved there stay put)"
                    else:
                        reason = "already drained in this run as an extra folder"
                    logger.info(
                        "ISP junk folder %r skipped: %s [%s]", junk, reason, account_id
                    )
                    continue
                logger.info(
                    "Draining ISP junk folder %r → %s [%s]", junk, junk_target, account_id
                )
                spam_res, gmail_contexts = _process_mailbox(
                    imap=imap,
                    mailbox=junk,
                    state=state,
                    account_id=account_id,
                    gmail_accounts=gmail_accounts,
                    config_dir=config_dir,
                    gmail_contexts=gmail_contexts,
                    delete_after_import=delete_after_import,
                    never_mark_spam=junk_policy.never_mark_spam,
                    since_date=since_date,
                    dry_run=dry_run,
                    only_new=only_new,
                    # Unset labels keep the SPAM-only default; set labels replace it.
                    deliver_as_spam=junk_policy.labels is None,
                    explicit_label_names=junk_policy.labels,
                    log_prefix="Spam" if only_new else "Copy-all spam",
                    process_for_calendar=junk_policy.process_for_calendar,
                    failed_mailbox=junk_policy.failed_mailbox,
                    archive_mailbox=junk_policy.archive_mailbox,
                    label_cache=label_cache,
                    on_permanent_rejection=on_permanent_rejection,
                )
                imported += spam_res.imported
                skipped += spam_res.skipped_duplicate
                deleted += spam_res.deleted
                if rejection_tally is not None:
                    rejection_tally.add(spam_res)
                drained.add(mailbox_identity(junk))
                if spam_res.error:
                    if spam_res.fatal:
                        warning = _join_warning(
                            warning,
                            f"ISP junk folder {junk!r} could not be read: {spam_res.error}",
                        )
                        logger.warning(
                            "Spam folder drain failed [%s] mailbox=%s: %s",
                            account_id,
                            junk,
                            spam_res.error,
                        )
                    else:
                        run_error = spam_res.error

    return imported, skipped, deleted, run_error, warning, gmail_contexts


def run_once(
    config_path: str | None = None,
    dry_run: bool = False,
    account_id: str | None = None,
) -> dict[str, Any]:
    """
    Run one fetch cycle for one IMAP account: fetch NEW mail only (UID > last_processed),
    import to routed Gmail destinations, update state, delete from ISP.
    New messages are always imported as unread (used by Run fetch now and by the polling interval).

    If account_id is None, uses the first/sole IMAP account.
    If dry_run is True: fetch from ISP and simulate import (log only), do not delete.
    Returns dict with counts and last_fetch_time for UI.
    """
    if config_path is None:
        from .config import get_config_path

        config_path = str(get_config_path())
    # Resolve password only for this account so a bad sibling account cannot abort us.
    try:
        cfg = load_config(config_path, resolve_password=True, account_id=account_id)
    except ValueError as e:
        return _empty_result(error=str(e), account_id=account_id)
    config_dir = Path(config_path).resolve().parent
    try:
        imap_cfg = get_imap_account(cfg, account_id)
    except ValueError as e:
        return _empty_result(error=str(e), account_id=account_id)
    acct_id = str(imap_cfg.get("id") or DEFAULT_IMAP_ACCOUNT_ID)
    try:
        gmail_accounts = get_gmail_destinations_for_imap(cfg, imap_cfg)
    except ValueError as e:
        return _empty_result(error=str(e), account_id=acct_id)
    if not gmail_accounts:
        return _empty_result(
            error="No Gmail account configured (add 'gmail' or 'gmail_accounts' in config)",
            account_id=acct_id,
        )
    state_cfg = cfg.get("state", {})
    raw_db_path = state_cfg.get("db_path", "state.db")
    db_path = Path(raw_db_path)
    if not db_path.is_absolute():
        db_path = config_dir / db_path
    mailbox = primary_mailbox_name(imap_cfg)
    delete_after_import = imap_cfg.get("delete_after_import", True)
    primary_policy = resolve_primary_policy(imap_cfg)
    on_mode = on_permanent_rejection_mode(imap_cfg, warn=True)
    rejection_tally = _RejectionTally()
    check_spam_folder = bool(imap_cfg.get("check_spam_folder", True))
    spam_mailbox_override = imap_cfg.get("spam_mailbox") or None
    if isinstance(spam_mailbox_override, str) and not spam_mailbox_override.strip():
        spam_mailbox_override = None
    since_date = imap_cfg.get("since_date")
    if since_date == "":
        since_date = None
    password = imap_cfg.get("password")
    if not password:
        return _empty_result(
            error=f"IMAP password not set for account {acct_id!r}",
            account_id=acct_id,
        )

    state = StateStore(str(db_path))
    state.connect()

    imported = 0
    skipped_duplicate = 0
    deleted = 0
    run_error: str | None = None
    spam_folder_warning: str | None = None
    gmail_contexts: list[GmailContext] = []
    label_cache = _GmailLabelCache()
    uid_validity = 0

    try:
        with ImapImportSession(
            host=imap_cfg["host"],
            port=int(imap_cfg.get("port", 993)),
            username=imap_cfg["username"],
            password=password,
            mailbox=mailbox,
            use_ssl=imap_cfg.get("use_ssl", True),
        ) as imap:
            primary, gmail_contexts = _process_mailbox(
                imap=imap,
                mailbox=mailbox,
                state=state,
                account_id=acct_id,
                gmail_accounts=gmail_accounts,
                config_dir=config_dir,
                gmail_contexts=gmail_contexts,
                delete_after_import=delete_after_import,
                never_mark_spam=primary_policy.never_mark_spam,
                since_date=since_date,
                dry_run=dry_run,
                only_new=True,
                deliver_as_spam=False,
                explicit_label_names=primary_policy.labels,
                on_permanent_rejection=on_mode,
                process_for_calendar=primary_policy.process_for_calendar,
                failed_mailbox=primary_policy.failed_mailbox,
                archive_mailbox=primary_policy.archive_mailbox,
                label_cache=label_cache,
            )
            imported += primary.imported
            skipped_duplicate += primary.skipped_duplicate
            deleted += primary.deleted
            uid_validity = primary.uid_validity
            rejection_tally.add(primary)
            if primary.error:
                run_error = primary.error
            if primary.fatal:
                state.close()
                return {
                    "error": primary.error,
                    "imported": imported,
                    "skipped_duplicate": skipped_duplicate,
                    "deleted": deleted,
                    "account_id": acct_id,
                    "spam_folder_warning": None,
                    "rejected": rejection_tally.count,
                    "rejection_warning": rejection_tally.warning_text(),
                }

            extra_i, extra_s, extra_d, run_error, spam_folder_warning, gmail_contexts = (
                _drain_extra_and_junk(
                    imap=imap,
                    imap_cfg=imap_cfg,
                    primary_mailbox=mailbox,
                    state=state,
                    account_id=acct_id,
                    gmail_accounts=gmail_accounts,
                    config_dir=config_dir,
                    gmail_contexts=gmail_contexts,
                    delete_after_import=delete_after_import,
                    since_date=since_date,
                    dry_run=dry_run,
                    only_new=True,
                    on_permanent_rejection=on_mode,
                    rejection_tally=rejection_tally,
                    check_spam_folder=check_spam_folder,
                    spam_mailbox_override=spam_mailbox_override,
                    run_error=run_error,
                    label_cache=label_cache,
                )
            )
            imported += extra_i
            skipped_duplicate += extra_s
            deleted += extra_d
    except Exception as e:
        logger.exception("IMAP session failed [%s]: %s", acct_id, e)
        state.close()
        return _empty_result(error=str(e), account_id=acct_id)

    last_fetch = state.get_last_fetch_time(mailbox, uid_validity, account_id=acct_id)
    state.close()
    return {
        "error": run_error,
        "imported": imported,
        "skipped_duplicate": skipped_duplicate,
        "deleted": deleted,
        "last_fetch_time": last_fetch,
        "account_id": acct_id,
        "spam_folder_warning": spam_folder_warning,
        "rejected": rejection_tally.count,
        "rejection_warning": rejection_tally.warning_text(),
    }


def run_copy_all(
    config_path: str | None = None,
    delete_after_import: bool = False,
    dry_run: bool = False,
    account_id: str | None = None,
) -> dict[str, Any]:
    """
    Copy all messages from one ISP mailbox to its routed Gmail destinations.
    Preserves read/unread from IMAP \\Seen. Skips messages already in Gmail (by hash or Message-ID).
    delete_after_import: if True, delete from ISP after successful import (or after skip when already in Gmail).
    Returns same shape as run_once.
    """
    if config_path is None:
        from .config import get_config_path

        config_path = str(get_config_path())
    try:
        cfg = load_config(config_path, resolve_password=True, account_id=account_id)
    except ValueError as e:
        return _empty_result(error=str(e), account_id=account_id)
    config_dir = Path(config_path).resolve().parent
    try:
        imap_cfg = get_imap_account(cfg, account_id)
    except ValueError as e:
        return _empty_result(error=str(e), account_id=account_id)
    acct_id = str(imap_cfg.get("id") or DEFAULT_IMAP_ACCOUNT_ID)
    try:
        gmail_accounts = get_gmail_destinations_for_imap(cfg, imap_cfg)
    except ValueError as e:
        return _empty_result(error=str(e), account_id=acct_id)
    if not gmail_accounts:
        return _empty_result(
            error="No Gmail account configured (add 'gmail' or 'gmail_accounts' in config)",
            account_id=acct_id,
        )
    state_cfg = cfg.get("state", {})
    raw_db_path = state_cfg.get("db_path", "state.db")
    db_path = Path(raw_db_path)
    if not db_path.is_absolute():
        db_path = config_dir / db_path
    mailbox = primary_mailbox_name(imap_cfg)
    primary_policy = resolve_primary_policy(imap_cfg)
    on_mode = on_permanent_rejection_mode(imap_cfg, warn=True)
    rejection_tally = _RejectionTally()
    check_spam_folder = bool(imap_cfg.get("check_spam_folder", True))
    spam_mailbox_override = imap_cfg.get("spam_mailbox") or None
    if isinstance(spam_mailbox_override, str) and not spam_mailbox_override.strip():
        spam_mailbox_override = None
    since_date = imap_cfg.get("since_date")
    if since_date == "":
        since_date = None
    password = imap_cfg.get("password")
    if not password:
        return _empty_result(
            error=f"IMAP password not set for account {acct_id!r}",
            account_id=acct_id,
        )

    state = StateStore(str(db_path))
    state.connect()

    imported = 0
    skipped_duplicate = 0
    deleted = 0
    run_error: str | None = None
    spam_folder_warning: str | None = None
    gmail_contexts: list[GmailContext] = []
    label_cache = _GmailLabelCache()
    uid_validity = 0

    try:
        with ImapImportSession(
            host=imap_cfg["host"],
            port=int(imap_cfg.get("port", 993)),
            username=imap_cfg["username"],
            password=password,
            mailbox=mailbox,
            use_ssl=imap_cfg.get("use_ssl", True),
        ) as imap:
            primary, gmail_contexts = _process_mailbox(
                imap=imap,
                mailbox=mailbox,
                state=state,
                account_id=acct_id,
                gmail_accounts=gmail_accounts,
                config_dir=config_dir,
                gmail_contexts=gmail_contexts,
                delete_after_import=delete_after_import,
                never_mark_spam=primary_policy.never_mark_spam,
                since_date=since_date,
                dry_run=dry_run,
                only_new=False,
                deliver_as_spam=False,
                log_prefix="Copy-all",
                explicit_label_names=primary_policy.labels,
                on_permanent_rejection=on_mode,
                process_for_calendar=primary_policy.process_for_calendar,
                failed_mailbox=primary_policy.failed_mailbox,
                archive_mailbox=primary_policy.archive_mailbox,
                label_cache=label_cache,
            )
            imported += primary.imported
            skipped_duplicate += primary.skipped_duplicate
            deleted += primary.deleted
            uid_validity = primary.uid_validity
            rejection_tally.add(primary)
            if primary.error:
                run_error = primary.error
            if primary.fatal:
                state.close()
                return {
                    "error": primary.error,
                    "imported": imported,
                    "skipped_duplicate": skipped_duplicate,
                    "deleted": deleted,
                    "account_id": acct_id,
                    "spam_folder_warning": None,
                    "rejected": rejection_tally.count,
                    "rejection_warning": rejection_tally.warning_text(),
                }

            extra_i, extra_s, extra_d, run_error, spam_folder_warning, gmail_contexts = (
                _drain_extra_and_junk(
                    imap=imap,
                    imap_cfg=imap_cfg,
                    primary_mailbox=mailbox,
                    state=state,
                    account_id=acct_id,
                    gmail_accounts=gmail_accounts,
                    config_dir=config_dir,
                    gmail_contexts=gmail_contexts,
                    delete_after_import=delete_after_import,
                    since_date=since_date,
                    dry_run=dry_run,
                    only_new=False,
                    on_permanent_rejection=on_mode,
                    rejection_tally=rejection_tally,
                    check_spam_folder=check_spam_folder,
                    spam_mailbox_override=spam_mailbox_override,
                    run_error=run_error,
                    label_cache=label_cache,
                )
            )
            imported += extra_i
            skipped_duplicate += extra_s
            deleted += extra_d
    except Exception as e:
        logger.exception("IMAP session failed [%s]: %s", acct_id, e)
        state.close()
        return _empty_result(error=str(e), account_id=acct_id)

    last_fetch = state.get_last_fetch_time(mailbox, uid_validity, account_id=acct_id)
    state.close()
    return {
        "error": run_error,
        "imported": imported,
        "skipped_duplicate": skipped_duplicate,
        "deleted": deleted,
        "last_fetch_time": last_fetch,
        "account_id": acct_id,
        "spam_folder_warning": spam_folder_warning,
        "rejected": rejection_tally.count,
        "rejection_warning": rejection_tally.warning_text(),
    }


def run_all_accounts(
    config_path: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Run run_once for every IMAP account; aggregate counts."""
    if config_path is None:
        from .config import get_config_path

        config_path = str(get_config_path())
    cfg = load_config(config_path, resolve_password=False)
    accounts = get_imap_accounts(cfg)
    if not accounts:
        return _empty_result(error="No IMAP account configured")

    totals = {"imported": 0, "skipped_duplicate": 0, "deleted": 0, "rejected": 0}
    per_account: list[dict[str, Any]] = []
    errors: list[str] = []
    rejection_warnings: list[str] = []
    last_fetch_time: str | None = None

    for acct in accounts:
        aid = str(acct.get("id") or DEFAULT_IMAP_ACCOUNT_ID)
        result = run_once(config_path=config_path, dry_run=dry_run, account_id=aid)
        per_account.append(result)
        totals["imported"] += int(result.get("imported") or 0)
        totals["skipped_duplicate"] += int(result.get("skipped_duplicate") or 0)
        totals["deleted"] += int(result.get("deleted") or 0)
        totals["rejected"] += int(result.get("rejected") or 0)
        if result.get("rejection_warning"):
            rejection_warnings.append(f"{aid}: {result['rejection_warning']}")
        if result.get("last_fetch_time"):
            last_fetch_time = str(result["last_fetch_time"])
        if result.get("error"):
            errors.append(f"{aid}: {result['error']}")

    return {
        "error": "; ".join(errors) if errors else None,
        "imported": totals["imported"],
        "skipped_duplicate": totals["skipped_duplicate"],
        "deleted": totals["deleted"],
        "rejected": totals["rejected"],
        "rejection_warning": "; ".join(rejection_warnings) if rejection_warnings else None,
        "last_fetch_time": last_fetch_time,
        "accounts": per_account,
    }


def setup_logging() -> None:
    """Configure logging to systemd journal (stdout) and structured format."""
    import sys

    level = os.environ.get("LOG_LEVEL", "INFO").upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
        stream=sys.stdout,
    )
    # Suppress noisy googleapiclient message about file_cache and oauth2client
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.WARNING)

"""Telegram update receiver, authorization filter, and durable analyzer state."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import tempfile
import threading
from typing import Any, Callable, Dict, Iterable, Optional, Tuple

import requests

import main
from analyzer.settings import (
    AnalyzerSecretRedactor,
    AnalyzerSecrets,
    AnalyzerSettings,
    sanitize_analyzer_exception,
)

ANALYZER_STATE_FILE_NAME = "analyzer_state.json"
MAX_STATE_RECORDS = 1000
DEFAULT_TELEGRAM_TIMEOUT_SECONDS = 15
_LOCK_BYTE_COUNT = 1

CHAT_ACTION_TYPING = "typing"
# Telegram drops a chat action after roughly five seconds, so the indicator is
# repeated well inside that window.
CHAT_ACTION_REFRESH_SECONDS = 4.0
# A chat action is a courtesy, never a delivery obligation, so it gets a short
# timeout and can never hold the analysis pipeline hostage.
CHAT_ACTION_TIMEOUT_SECONDS = 3

STATUS_RECEIVED = "RECEIVED"
STATUS_PROCESSING = "PROCESSING"
STATUS_SENT = "SENT"
STATUS_FAILED = "FAILED"
STATUS_DELIVERY_UNKNOWN = "DELIVERY_UNKNOWN"

VALID_STATUSES = frozenset(
    {
        STATUS_RECEIVED,
        STATUS_PROCESSING,
        STATUS_SENT,
        STATUS_FAILED,
        STATUS_DELIVERY_UNKNOWN,
    }
)
TERMINAL_STATUSES = frozenset(
    {
        STATUS_SENT,
        STATUS_FAILED,
        STATUS_DELIVERY_UNKNOWN,
    }
)

_ALLOWED_TRANSITIONS = {
    STATUS_RECEIVED: frozenset({STATUS_PROCESSING, STATUS_FAILED}),
    STATUS_PROCESSING: frozenset(
        {STATUS_SENT, STATUS_FAILED, STATUS_DELIVERY_UNKNOWN}
    ),
    STATUS_SENT: frozenset(),
    STATUS_FAILED: frozenset(),
    STATUS_DELIVERY_UNKNOWN: frozenset(),
}


class TelegramReceiverError(Exception):
    """Base error for Telegram receiver and state operations."""


class TelegramLockError(TelegramReceiverError):
    """Raised when another receiver process owns the bot-token lock."""


class TelegramConflictError(TelegramReceiverError):
    """Raised when Telegram returns HTTP 409 for getUpdates."""


class AnalyzerStateError(TelegramReceiverError):
    """Raised when persisted analyzer state is invalid or a transition is illegal."""


@dataclass(frozen=True)
class AuthorizedTelegramMessage:
    """Validated private incoming Telegram message from an allowed user."""

    update_id: int
    chat_id: int
    user_id: int
    message_id: int
    text: str
    telegram_message_time: datetime
    received_time: datetime


@dataclass(frozen=True)
class UpdateRecord:
    """Durable processing record for one accepted Telegram update_id."""

    update_id: int
    chat_id: int
    message_id: int
    telegram_message_time: datetime
    received_time: datetime
    report_time: Optional[datetime]
    status: str
    failure_reason: Optional[str]


@dataclass(frozen=True)
class AnalyzerState:
    """Persisted receiver offset and bounded update records."""

    next_offset: Optional[int]
    records: Dict[int, UpdateRecord]


@dataclass(frozen=True)
class SendResult:
    """Outcome of a single Telegram reply attempt."""

    status: str
    reason: Optional[str]
    message_id: Optional[int]


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _is_valid_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def receiver_lock_path(bot_token: str, directory: Optional[Path] = None) -> Path:
    """Return a per-bot-token lockfile path without embedding the raw token."""
    digest = hashlib.sha256(bot_token.encode("utf-8")).hexdigest()[:16]
    filename = f".analyzer-receiver-{digest}.lock"
    if directory is not None:
        return Path(directory) / filename
    return main.project_path(filename)


class TelegramReceiverLock:
    """Single-process OS lockfile per bot token (msvcrt on Windows, flock on POSIX)."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self._descriptor: Optional[int] = None

    @property
    def held(self) -> bool:
        return self._descriptor is not None

    def acquire(self) -> None:
        if self._descriptor is not None:
            return
        try:
            descriptor = os.open(
                str(self.path),
                os.O_RDWR | os.O_CREAT | getattr(os, "O_BINARY", 0),
                0o600,
            )
        except OSError as exc:
            raise TelegramLockError(
                f"Cannot open receiver lock file {self.path}: {exc.__class__.__name__}"
            ) from exc
        try:
            self._lock(descriptor)
        except OSError as exc:
            os.close(descriptor)
            raise TelegramLockError(
                f"Another receiver instance holds lock {self.path}: {exc.__class__.__name__}"
            ) from exc
        self._descriptor = descriptor
        try:
            os.lseek(descriptor, _LOCK_BYTE_COUNT, os.SEEK_SET)
            os.write(descriptor, f"{os.getpid()}\n".encode("ascii"))
        except OSError:
            pass

    def release(self) -> None:
        descriptor = self._descriptor
        if descriptor is None:
            return
        self._descriptor = None
        try:
            self._unlock(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)

    def _lock(self, descriptor: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_NBLCK, _LOCK_BYTE_COUNT)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock(self, descriptor: int) -> None:
        if os.name == "nt":
            import msvcrt

            os.lseek(descriptor, 0, os.SEEK_SET)
            msvcrt.locking(descriptor, msvcrt.LK_UNLCK, _LOCK_BYTE_COUNT)
        else:
            import fcntl

            fcntl.flock(descriptor, fcntl.LOCK_UN)

    def __enter__(self) -> "TelegramReceiverLock":
        self.acquire()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.release()


def _prune_records(records: Dict[int, UpdateRecord]) -> Dict[int, UpdateRecord]:
    if len(records) <= MAX_STATE_RECORDS:
        return dict(records)
    kept_ids = sorted(records.keys())[-MAX_STATE_RECORDS:]
    return {uid: records[uid] for uid in kept_ids}


def _record_to_dict(record: UpdateRecord) -> Dict[str, Any]:
    return {
        "update_id": record.update_id,
        "chat_id": record.chat_id,
        "message_id": record.message_id,
        "telegram_message_time": main.format_utc_timestamp(
            record.telegram_message_time
        ),
        "received_time": main.format_utc_timestamp(record.received_time),
        "report_time": main.format_utc_timestamp(record.report_time),
        "status": record.status,
        "failure_reason": record.failure_reason,
    }


def _parse_required_utc(value: Any, key: str) -> datetime:
    if not isinstance(value, str) or not value.strip():
        raise AnalyzerStateError(f"Missing required timestamp {key}")
    try:
        parsed = main.parse_utc_timestamp(value, key)
    except main.ConfigurationError as exc:
        raise AnalyzerStateError(f"Invalid timestamp {key}: {exc}") from exc
    if parsed is None:
        raise AnalyzerStateError(f"Missing required timestamp {key}")
    return parsed


def _parse_optional_utc(value: Any, key: str) -> Optional[datetime]:
    if value is None:
        return None
    if not isinstance(value, str):
        raise AnalyzerStateError(f"Invalid timestamp {key}")
    try:
        return main.parse_utc_timestamp(value, key)
    except main.ConfigurationError as exc:
        raise AnalyzerStateError(f"Invalid timestamp {key}: {exc}") from exc


def _record_from_dict(raw: Any, key_id: str) -> UpdateRecord:
    if not isinstance(raw, dict):
        raise AnalyzerStateError(f"Record {key_id} must be a JSON object")
    update_id = raw.get("update_id")
    chat_id = raw.get("chat_id")
    message_id = raw.get("message_id")
    if not _is_valid_int(update_id) or str(update_id) != key_id:
        raise AnalyzerStateError(f"Record {key_id} has invalid update_id")
    if not _is_valid_int(chat_id):
        raise AnalyzerStateError(f"Record {key_id} has invalid chat_id")
    if not _is_valid_int(message_id) or message_id <= 0:
        raise AnalyzerStateError(f"Record {key_id} has invalid message_id")
    status = raw.get("status")
    if not isinstance(status, str) or status not in VALID_STATUSES:
        raise AnalyzerStateError(f"Record {key_id} has invalid status")
    failure_reason = raw.get("failure_reason")
    if failure_reason is not None and not isinstance(failure_reason, str):
        raise AnalyzerStateError(f"Record {key_id} has invalid failure_reason")
    return UpdateRecord(
        update_id=update_id,
        chat_id=chat_id,
        message_id=message_id,
        telegram_message_time=_parse_required_utc(
            raw.get("telegram_message_time"), "telegram_message_time"
        ),
        received_time=_parse_required_utc(raw.get("received_time"), "received_time"),
        report_time=_parse_optional_utc(raw.get("report_time"), "report_time"),
        status=status,
        failure_reason=failure_reason,
    )


def load_analyzer_state(path: Path) -> AnalyzerState:
    """Load analyzer_state.json or return an empty state if it does not exist."""
    target = Path(path)
    if not target.exists():
        return AnalyzerState(next_offset=None, records={})
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise AnalyzerStateError(
            f"Cannot read analyzer state {target}: {exc.__class__.__name__}"
        ) from exc
    if not isinstance(raw, dict):
        raise AnalyzerStateError("Analyzer state root must be a JSON object")

    next_offset = raw.get("next_offset")
    if next_offset is not None and (not _is_valid_int(next_offset) or next_offset < 0):
        raise AnalyzerStateError("Analyzer state next_offset must be a non-negative int")

    raw_records = raw.get("records")
    if raw_records is None:
        raw_records = {}
    if not isinstance(raw_records, dict):
        raise AnalyzerStateError("Analyzer state records must be a JSON object")

    records: Dict[int, UpdateRecord] = {}
    for key_id, entry in raw_records.items():
        if not isinstance(key_id, str):
            raise AnalyzerStateError("Analyzer state record key must be a string")
        parsed = _record_from_dict(entry, key_id)
        records[parsed.update_id] = parsed

    return AnalyzerState(next_offset=next_offset, records=_prune_records(records))


def write_analyzer_state(path: Path, state: AnalyzerState) -> None:
    """Atomically write analyzer_state.json using temp file, flush, fsync, os.replace."""
    target = Path(path)
    pruned = _prune_records(state.records)
    document = {
        "next_offset": state.next_offset,
        "records": {
            str(uid): _record_to_dict(pruned[uid]) for uid in sorted(pruned.keys())
        },
    }
    directory = target.parent
    directory.mkdir(parents=True, exist_ok=True)
    handle = None
    temporary_path: Optional[Path] = None
    try:
        fd, temp_name = tempfile.mkstemp(
            dir=str(directory), prefix=target.name + ".", suffix=".tmp"
        )
        temporary_path = Path(temp_name)
        handle = os.fdopen(fd, "w", encoding="utf-8")
        json.dump(document, handle, indent=2, sort_keys=True)
        handle.write("\n")
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        handle = None
        os.replace(str(temporary_path), str(target))
        temporary_path = None
    finally:
        if handle is not None:
            handle.close()
        if temporary_path is not None and temporary_path.exists():
            temporary_path.unlink()


class AnalyzerStateStore:
    """Thread-safe durable state store for Telegram updates and delivery outcomes."""

    def __init__(
        self,
        path: Path,
        state: Optional[AnalyzerState] = None,
        redactor: Optional[AnalyzerSecretRedactor] = None,
    ) -> None:
        self.path = Path(path)
        self._lock = threading.RLock()
        self._redactor = redactor
        self.state = state if state is not None else load_analyzer_state(self.path)

    def _sanitize_reason(self, reason: Optional[str]) -> Optional[str]:
        if reason is None:
            return None
        cleaned = " ".join(str(reason).split())
        if self._redactor is not None:
            cleaned = self._redactor.redact(cleaned)
        return cleaned[:240] if cleaned else None

    def _commit(self, next_offset: Optional[int], records: Dict[int, UpdateRecord]) -> AnalyzerState:
        updated = AnalyzerState(
            next_offset=next_offset,
            records=_prune_records(records),
        )
        write_analyzer_state(self.path, updated)
        self.state = updated
        return updated

    def has_record(self, update_id: int) -> bool:
        with self._lock:
            return update_id in self.state.records

    def get_record(self, update_id: int) -> Optional[UpdateRecord]:
        with self._lock:
            return self.state.records.get(update_id)

    def record_received(self, message: AuthorizedTelegramMessage) -> UpdateRecord:
        with self._lock:
            if message.update_id in self.state.records:
                raise AnalyzerStateError(
                    f"Duplicate update_id {message.update_id} already recorded"
                )
            record = UpdateRecord(
                update_id=message.update_id,
                chat_id=message.chat_id,
                message_id=message.message_id,
                telegram_message_time=message.telegram_message_time,
                received_time=message.received_time,
                report_time=None,
                status=STATUS_RECEIVED,
                failure_reason=None,
            )
            new_records = dict(self.state.records)
            new_records[message.update_id] = record
            self._commit(self.state.next_offset, new_records)
            return record

    def advance_offset(self, next_offset: int) -> None:
        if not _is_valid_int(next_offset) or next_offset < 0:
            raise AnalyzerStateError("next_offset must be a non-negative integer")
        with self._lock:
            current = self.state.next_offset
            if current is not None and next_offset <= current:
                return
            self._commit(next_offset, self.state.records)

    def _transition(
        self,
        update_id: int,
        new_status: str,
        *,
        report_time: Optional[datetime] = None,
        failure_reason: Optional[str] = None,
    ) -> UpdateRecord:
        with self._lock:
            existing = self.state.records.get(update_id)
            if existing is None:
                raise AnalyzerStateError(f"Unknown update_id {update_id}")
            if new_status not in _ALLOWED_TRANSITIONS.get(existing.status, frozenset()):
                raise AnalyzerStateError(
                    f"Illegal state transition {existing.status} -> {new_status} for update_id {update_id}"
                )
            updated_record = UpdateRecord(
                update_id=existing.update_id,
                chat_id=existing.chat_id,
                message_id=existing.message_id,
                telegram_message_time=existing.telegram_message_time,
                received_time=existing.received_time,
                report_time=report_time if report_time is not None else existing.report_time,
                status=new_status,
                failure_reason=self._sanitize_reason(failure_reason),
            )
            new_records = dict(self.state.records)
            new_records[update_id] = updated_record
            self._commit(self.state.next_offset, new_records)
            return updated_record

    def mark_processing(
        self, update_id: int, report_time: Optional[datetime] = None
    ) -> UpdateRecord:
        return self._transition(update_id, STATUS_PROCESSING, report_time=report_time)

    def mark_sent(self, update_id: int) -> UpdateRecord:
        return self._transition(update_id, STATUS_SENT)

    def mark_failed(
        self,
        update_id: int,
        reason: str,
        report_time: Optional[datetime] = None,
    ) -> UpdateRecord:
        return self._transition(
            update_id,
            STATUS_FAILED,
            report_time=report_time,
            failure_reason=reason,
        )

    def mark_delivery_unknown(
        self,
        update_id: int,
        reason: str,
        report_time: Optional[datetime] = None,
    ) -> UpdateRecord:
        return self._transition(
            update_id,
            STATUS_DELIVERY_UNKNOWN,
            report_time=report_time,
            failure_reason=reason,
        )

    def recover_on_restart(self) -> Tuple[int, ...]:
        """Transition stale PROCESSING records to FAILED and return resumable RECEIVED ids."""
        with self._lock:
            changed = False
            new_records = dict(self.state.records)
            resumable: list[int] = []
            for uid in sorted(new_records.keys()):
                rec = new_records[uid]
                if rec.status == STATUS_PROCESSING:
                    new_records[uid] = UpdateRecord(
                        update_id=rec.update_id,
                        chat_id=rec.chat_id,
                        message_id=rec.message_id,
                        telegram_message_time=rec.telegram_message_time,
                        received_time=rec.received_time,
                        report_time=rec.report_time,
                        status=STATUS_FAILED,
                        failure_reason="interrupted_on_restart",
                    )
                    changed = True
                elif rec.status == STATUS_RECEIVED:
                    resumable.append(uid)
            if changed:
                self._commit(self.state.next_offset, new_records)
            return tuple(resumable)


def extract_authorized_message(
    update: Any,
    allowed_user_ids: Iterable[int],
    received_time: Optional[datetime] = None,
) -> Optional[AuthorizedTelegramMessage]:
    """Return an AuthorizedTelegramMessage or None if unauthorized/non-private/unsupported."""
    if not isinstance(update, dict):
        return None
    update_id = update.get("update_id")
    if not _is_valid_int(update_id) or update_id < 0:
        return None

    message = update.get("message")
    if not isinstance(message, dict):
        return None

    chat = message.get("chat")
    if not isinstance(chat, dict) or chat.get("type") != "private":
        return None
    chat_id = chat.get("id")
    if not _is_valid_int(chat_id):
        return None

    sender = message.get("from")
    if not isinstance(sender, dict):
        return None
    user_id = sender.get("id")
    if not _is_valid_int(user_id) or user_id not in set(allowed_user_ids):
        return None

    message_id = message.get("message_id")
    if not _is_valid_int(message_id) or message_id <= 0:
        return None

    text = message.get("text")
    if not isinstance(text, str) or not text.strip():
        return None

    raw_date = message.get("date")
    if not _is_valid_int(raw_date) or raw_date <= 0:
        return None
    telegram_message_time = datetime.fromtimestamp(raw_date, tz=timezone.utc)
    now = received_time if received_time is not None else _utc_now()

    return AuthorizedTelegramMessage(
        update_id=update_id,
        chat_id=chat_id,
        user_id=user_id,
        message_id=message_id,
        text=text,
        telegram_message_time=telegram_message_time,
        received_time=now,
    )


class TelegramReceiver:
    """Single-consumer Telegram receiver and reply sender for the analyzer."""

    def __init__(
        self,
        settings: AnalyzerSettings,
        secrets: AnalyzerSecrets,
        store: AnalyzerStateStore,
        *,
        lock: Optional[TelegramReceiverLock] = None,
        session: Any = None,
        utc_now: Callable[[], datetime] = _utc_now,
        request_timeout_seconds: int = DEFAULT_TELEGRAM_TIMEOUT_SECONDS,
    ) -> None:
        self.settings = settings
        self.secrets = secrets
        self.store = store
        self.lock = lock
        self.session = session if session is not None else requests
        self.utc_now = utc_now
        self.request_timeout_seconds = request_timeout_seconds
        # The typing indicator posts from a helper thread while the delivery
        # posts from the main thread, and a requests.Session is not thread safe.
        self._post_lock = threading.Lock()
        self.redactor = AnalyzerSecretRedactor(
            telegram_bot_token=secrets.telegram_bot_token,
            ai_api_key=secrets.ai_api_key,
        )
        if self.store._redactor is None:
            self.store._redactor = self.redactor

    def handle_update(self, update: Any) -> Optional[AuthorizedTelegramMessage]:
        """Process one incoming Telegram update dict with deduplication and persistence."""
        if not isinstance(update, dict):
            return None
        update_id = update.get("update_id")
        if not _is_valid_int(update_id) or update_id < 0:
            return None

        if self.store.has_record(update_id):
            self.store.advance_offset(update_id + 1)
            return None

        authorized = extract_authorized_message(
            update,
            self.settings.telegram_allowed_user_ids,
            received_time=self.utc_now(),
        )
        if authorized is None:
            self.store.advance_offset(update_id + 1)
            return None

        self.store.record_received(authorized)
        self.store.advance_offset(update_id + 1)
        return authorized

    def poll_once(self, long_poll_seconds: int = 0) -> Tuple[AuthorizedTelegramMessage, ...]:
        """Poll getUpdates once. Halts on HTTP 409 without calling deleteWebhook."""
        if self.lock is not None and not self.lock.held:
            raise TelegramLockError("Receiver lock must be held before polling")

        params: Dict[str, Any] = {
            "timeout": max(0, int(long_poll_seconds)),
            "allowed_updates": ["message"],
        }
        if self.store.state.next_offset is not None:
            params["offset"] = self.store.state.next_offset

        url = f"{main.TELEGRAM_BASE_URL}/bot{self.secrets.telegram_bot_token}/getUpdates"
        try:
            response = self.session.get(
                url,
                params=params,
                timeout=self.request_timeout_seconds + max(0, int(long_poll_seconds)),
            )
        except requests.exceptions.RequestException as exc:
            raise TelegramReceiverError(
                sanitize_analyzer_exception(exc, self.redactor)
            ) from exc

        status = getattr(response, "status_code", None)
        if status == 409:
            raise TelegramConflictError(
                "Telegram getUpdates conflict (HTTP 409): another consumer or webhook is active"
            )
        if status != 200:
            raise TelegramReceiverError(f"Telegram getUpdates HTTP {status}")

        try:
            payload = response.json()
        except (ValueError, TypeError, AttributeError) as exc:
            raise TelegramReceiverError("Telegram getUpdates returned invalid JSON") from exc

        if not isinstance(payload, dict) or payload.get("ok") is not True:
            raise TelegramReceiverError("Telegram getUpdates response not ok")

        updates = payload.get("result")
        if not isinstance(updates, list):
            raise TelegramReceiverError("Telegram getUpdates result must be a list")

        accepted: list[AuthorizedTelegramMessage] = []
        for update in updates:
            msg = self.handle_update(update)
            if msg is not None:
                accepted.append(msg)
        return tuple(accepted)

    def send_reply(
        self,
        chat_id: int,
        reply_to_message_id: int,
        text: str,
    ) -> SendResult:
        """Send a single plain-text reply with reply_parameters. Never auto-retries."""
        url = f"{main.TELEGRAM_BASE_URL}/bot{self.secrets.telegram_bot_token}/sendMessage"
        body = {
            "chat_id": chat_id,
            "text": text,
            "reply_parameters": {"message_id": reply_to_message_id},
        }
        try:
            with self._post_lock:
                response = self.session.post(
                    url,
                    json=body,
                    timeout=self.request_timeout_seconds,
                )
        except requests.exceptions.ConnectTimeout:
            return SendResult(
                status=STATUS_FAILED,
                reason="connect_timeout",
                message_id=None,
            )
        except (
            requests.exceptions.Timeout,
            requests.exceptions.ConnectionError,
            requests.exceptions.RequestException,
        ) as exc:
            return SendResult(
                status=STATUS_DELIVERY_UNKNOWN,
                reason=sanitize_analyzer_exception(exc, self.redactor),
                message_id=None,
            )

        outcome, detail = main.classify_telegram_answer(response)
        if outcome == main.DELIVERY_DELIVERED:
            sent_msg_id: Optional[int] = None
            try:
                result_obj = response.json().get("result")
                if isinstance(result_obj, dict) and _is_valid_int(
                    result_obj.get("message_id")
                ):
                    sent_msg_id = result_obj["message_id"]
            except (ValueError, TypeError, AttributeError):
                pass
            return SendResult(status=STATUS_SENT, reason=None, message_id=sent_msg_id)
        if outcome == main.DELIVERY_REJECTED_RETRYABLE:
            reason = f"rate_limited:{detail}" if detail is not None else "rate_limited"
            return SendResult(status=STATUS_FAILED, reason=reason, message_id=None)
        if outcome == main.DELIVERY_REJECTED_PERMANENT:
            reason = str(detail) if detail is not None else "rejected"
            return SendResult(status=STATUS_FAILED, reason=reason, message_id=None)
        reason = str(detail) if detail is not None else "delivery_unconfirmed"
        return SendResult(status=STATUS_DELIVERY_UNKNOWN, reason=reason, message_id=None)

    def send_chat_action(self, chat_id: int, action: str = CHAT_ACTION_TYPING) -> bool:
        """Post a Telegram chat action so the user sees a live typing indicator.

        The indicator is a courtesy: every failure is swallowed and reported as
        ``False`` so it can never disturb the analysis pipeline or the
        terminal state machine of the delivery.
        """
        url = f"{main.TELEGRAM_BASE_URL}/bot{self.secrets.telegram_bot_token}/sendChatAction"
        body = {"chat_id": chat_id, "action": action}
        try:
            with self._post_lock:
                response = self.session.post(
                    url,
                    json=body,
                    timeout=CHAT_ACTION_TIMEOUT_SECONDS,
                )
        except Exception:  # noqa: BLE001 - a courtesy call never breaks the run
            return False
        status = getattr(response, "status_code", None)
        if status != 200:
            return False
        try:
            payload = response.json()
        except (ValueError, TypeError, AttributeError):
            return False
        # sendChatAction answers with {"ok": true, "result": true}; the result is
        # a boolean, not the message object that classify_telegram_answer needs.
        return isinstance(payload, dict) and payload.get("ok") is True

    def deliver_reply(self, update_id: int, text: str) -> SendResult:
        """Send reply for an active PROCESSING update_id and persist terminal state."""
        record = self.store.get_record(update_id)
        if record is None:
            raise AnalyzerStateError(f"Unknown update_id {update_id}")
        if record.status in TERMINAL_STATUSES:
            raise AnalyzerStateError(
                f"Refusing to send for terminal update_id {update_id} (status={record.status})"
            )
        if record.status != STATUS_PROCESSING:
            raise AnalyzerStateError(
                f"update_id {update_id} must be PROCESSING before delivery (status={record.status})"
            )

        result = self.send_reply(record.chat_id, record.message_id, text)
        if result.status == STATUS_SENT:
            self.store.mark_sent(update_id)
        elif result.status == STATUS_FAILED:
            self.store.mark_failed(update_id, result.reason or "send_failed")
        else:
            self.store.mark_delivery_unknown(
                update_id, result.reason or "delivery_unknown"
            )
        return result

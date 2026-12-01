"""Unit tests for analyzer/telegram_receiver.py."""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import requests

from analyzer.settings import (
    DEFAULT_ENTRY_ALLOCATION_SPLIT,
    AnalyzerSecrets,
    AnalyzerSettings,
)
from analyzer.telegram_receiver import (
    ANALYZER_STATE_FILE_NAME,
    MAX_STATE_RECORDS,
    STATUS_DELIVERY_UNKNOWN,
    STATUS_FAILED,
    STATUS_PROCESSING,
    STATUS_RECEIVED,
    STATUS_SENT,
    AnalyzerState,
    AnalyzerStateError,
    AnalyzerStateStore,
    AuthorizedTelegramMessage,
    TelegramConflictError,
    TelegramLockError,
    TelegramReceiver,
    TelegramReceiverLock,
    UpdateRecord,
    extract_authorized_message,
    load_analyzer_state,
    receiver_lock_path,
)


def _sample_settings(allowed_ids=(111222333,)) -> AnalyzerSettings:
    return AnalyzerSettings(
        telegram_allowed_user_ids=tuple(allowed_ids),
        max_report_age_minutes=60,
        signal_validity_minutes=5,
        analysis_deadline_seconds=90,
        market_data_timeout_seconds=25,
        market_data_max_snapshot_seconds=15,
        kline_limit_per_interval=30,
        depth_limit_selected_symbols=20,
        sl_reference_price_type="MARK_PRICE",
        leverage_reference=20,
        margin_mode_reference="CROSS",
        ai_max_calls_per_analysis=2,
        ai_messages_url="https://api.anthropic.com/v1/messages",
        ai_model="claude-sonnet-4-5",
        ai_api_version="2023-06-01",
        ai_auth_mode="x-api-key",
        ai_max_tokens=4096,
        ai_timeout_seconds=30,
        ai_structured_output_supported=False,
        position_margin_allocation_pct=Decimal("1.5"),
        target_rr=Decimal("1.5"),
        entry_allocation_split=DEFAULT_ENTRY_ALLOCATION_SPLIT,
        reference_margin_total_usdt=None,
    )


def _sample_secrets() -> AnalyzerSecrets:
    return AnalyzerSecrets(
        telegram_bot_token="123456:ABC-DEF1234ghIkl-zyx57W2v1u123ew11",
        ai_api_key="sk-ant-test-secret-key-999",
    )


def _make_update(
    update_id: int = 100,
    *,
    chat_id: int = 999888,
    chat_type: str = "private",
    user_id: object = 111222333,
    message_id: int = 42,
    text: object = "Market report text",
    date_epoch: int = 1796112000,
) -> dict:
    return {
        "update_id": update_id,
        "message": {
            "message_id": message_id,
            "from": {"id": user_id, "is_bot": False, "first_name": "Trader"},
            "chat": {"id": chat_id, "type": chat_type},
            "date": date_epoch,
            "text": text,
        },
    }


class _FakeResponse:
    def __init__(self, status_code: int, payload=None, json_error: bool = False):
        self.status_code = status_code
        self._payload = payload
        self._json_error = json_error

    def json(self):
        if self._json_error:
            raise ValueError("not json")
        return self._payload


class _FakeSession:
    def __init__(self, get_responses=None, post_responses=None):
        self.get_calls = []
        self.post_calls = []
        self._get_responses = list(get_responses or [])
        self._post_responses = list(post_responses or [])

    def get(self, url, **kwargs):
        self.get_calls.append((url, kwargs))
        item = self._get_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url, **kwargs):
        self.post_calls.append((url, kwargs))
        item = self._post_responses.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


class TelegramReceiverTests(unittest.TestCase):
    def test_authorization_and_private_chat_filtering(self):
        now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
        allowed = (111222333,)

        msg = extract_authorized_message(_make_update(), allowed, received_time=now)
        self.assertIsNotNone(msg)
        self.assertEqual(msg.update_id, 100)
        self.assertEqual(msg.chat_id, 999888)
        self.assertEqual(msg.user_id, 111222333)
        self.assertEqual(msg.message_id, 42)
        self.assertEqual(msg.received_time, now)

        # Unauthorized user
        self.assertIsNone(
            extract_authorized_message(_make_update(user_id=999999), allowed)
        )
        # Bool user_id rejected
        self.assertIsNone(
            extract_authorized_message(_make_update(user_id=True), (1, True))
        )
        # Non-private chats
        for chat_type in ("group", "supergroup", "channel"):
            self.assertIsNone(
                extract_authorized_message(_make_update(chat_type=chat_type), allowed)
            )
        # Unsupported updates: empty text, non-string text, edited_message
        self.assertIsNone(
            extract_authorized_message(_make_update(text="   "), allowed)
        )
        self.assertIsNone(
            extract_authorized_message(_make_update(text=None), allowed)
        )
        self.assertIsNone(
            extract_authorized_message({"update_id": 101, "edited_message": {}}, allowed)
        )

    def test_duplicate_update_id_deduplication_and_received_before_offset(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / ANALYZER_STATE_FILE_NAME
            store = AnalyzerStateStore(state_path)
            session = _FakeSession(
                get_responses=[
                    _FakeResponse(
                        200,
                        {
                            "ok": True,
                            "result": [
                                _make_update(update_id=50, chat_id=777, message_id=10),
                                _make_update(update_id=50, chat_id=777, message_id=10),
                                _make_update(update_id=51, user_id=999999),
                            ],
                        },
                    )
                ]
            )
            now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
            receiver = TelegramReceiver(
                _sample_settings(),
                _sample_secrets(),
                store,
                session=session,
                utc_now=lambda: now,
            )

            write_snapshots = []
            orig_commit = store._commit

            def _spy_commit(next_offset, records):
                res = orig_commit(next_offset, records)
                write_snapshots.append((res.next_offset, dict(res.records)))
                return res

            with patch.object(store, "_commit", side_effect=_spy_commit):
                accepted = receiver.poll_once()

            self.assertEqual(len(accepted), 1)
            self.assertEqual(accepted[0].update_id, 50)
            # First commit persisted RECEIVED before advancing next_offset
            self.assertIsNone(write_snapshots[0][0])
            self.assertIn(50, write_snapshots[0][1])
            self.assertEqual(write_snapshots[0][1][50].status, STATUS_RECEIVED)
            # Final offset advanced past ignored update 51
            self.assertEqual(store.state.next_offset, 52)
            self.assertNotIn(51, store.state.records)

            # Even if next_offset were manually lower, exact membership deduplicates 50
            store.state = AnalyzerState(next_offset=10, records=store.state.records)
            self.assertIsNone(receiver.handle_update(_make_update(update_id=50)))

    def test_os_lock_single_process_ownership(self):
        with tempfile.TemporaryDirectory() as tmp:
            secrets = _sample_secrets()
            lock_path = receiver_lock_path(secrets.telegram_bot_token, Path(tmp))
            self.assertNotIn(secrets.telegram_bot_token, str(lock_path))

            lock1 = TelegramReceiverLock(lock_path)
            lock2 = TelegramReceiverLock(lock_path)
            lock1.acquire()
            try:
                self.assertTrue(lock1.held)
                with self.assertRaises(TelegramLockError):
                    lock2.acquire()
            finally:
                lock1.release()
            self.assertFalse(lock1.held)

            # Re-acquirable after release
            with lock2:
                self.assertTrue(lock2.held)

    def test_409_conflict_halts_cleanly_without_delete_webhook(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AnalyzerStateStore(Path(tmp) / ANALYZER_STATE_FILE_NAME)
            session = _FakeSession(get_responses=[_FakeResponse(409, {"ok": False})])
            receiver = TelegramReceiver(
                _sample_settings(),
                _sample_secrets(),
                store,
                session=session,
            )
            with self.assertRaises(TelegramConflictError):
                receiver.poll_once()
            self.assertEqual(len(session.get_calls), 1)
            self.assertEqual(len(session.post_calls), 0)
            self.assertIn("/getUpdates", session.get_calls[0][0])

    def test_atomic_state_persistence_and_bounded_1000_record_pruning(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / ANALYZER_STATE_FILE_NAME
            store = AnalyzerStateStore(state_path)
            now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)

            # Populate 1005 records
            records = {}
            for uid in range(1, MAX_STATE_RECORDS + 6):
                records[uid] = UpdateRecord(
                    update_id=uid,
                    chat_id=999,
                    message_id=uid,
                    telegram_message_time=now,
                    received_time=now,
                    report_time=None,
                    status=STATUS_SENT,
                    failure_reason=None,
                )
            store._commit(1006, records)

            loaded = load_analyzer_state(state_path)
            self.assertEqual(loaded.next_offset, 1006)
            self.assertEqual(len(loaded.records), MAX_STATE_RECORDS)
            self.assertNotIn(1, loaded.records)
            self.assertNotIn(5, loaded.records)
            self.assertIn(6, loaded.records)
            self.assertIn(1005, loaded.records)
            # No leftover .tmp files
            leftovers = [p for p in Path(tmp).iterdir() if p.name.endswith(".tmp")]
            self.assertEqual(leftovers, [])

            raw_json = json.loads(state_path.read_text(encoding="utf-8"))
            self.assertTrue(
                raw_json["records"]["6"]["received_time"].endswith("+00:00")
            )

    def test_restart_recovery_and_no_auto_resend_for_delivery_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / ANALYZER_STATE_FILE_NAME
            store = AnalyzerStateStore(state_path)
            now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)

            for uid, status in (
                (10, STATUS_RECEIVED),
                (11, STATUS_PROCESSING),
                (12, STATUS_DELIVERY_UNKNOWN),
                (13, STATUS_SENT),
            ):
                store.record_received(
                    AuthorizedTelegramMessage(
                        update_id=uid,
                        chat_id=777,
                        user_id=111222333,
                        message_id=uid * 10,
                        text="report",
                        telegram_message_time=now,
                        received_time=now,
                    )
                )
                if status != STATUS_RECEIVED:
                    store.mark_processing(uid)
                if status == STATUS_DELIVERY_UNKNOWN:
                    store.mark_delivery_unknown(uid, "read_timeout")
                elif status == STATUS_SENT:
                    store.mark_sent(uid)

            reloaded = AnalyzerStateStore(state_path)
            resumable = reloaded.recover_on_restart()
            self.assertEqual(resumable, (10,))

            rec_11 = reloaded.get_record(11)
            self.assertEqual(rec_11.status, STATUS_FAILED)
            self.assertEqual(rec_11.failure_reason, "interrupted_on_restart")

            rec_12 = reloaded.get_record(12)
            self.assertEqual(rec_12.status, STATUS_DELIVERY_UNKNOWN)

            session = _FakeSession()
            receiver = TelegramReceiver(
                _sample_settings(),
                _sample_secrets(),
                reloaded,
                session=session,
            )
            with self.assertRaises(AnalyzerStateError):
                receiver.deliver_reply(12, "should not resend")
            self.assertEqual(len(session.post_calls), 0)

    def test_reply_parameters_and_delivery_unknown_without_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / ANALYZER_STATE_FILE_NAME
            store = AnalyzerStateStore(state_path)
            now = datetime(2026, 12, 1, 10, 0, 0, tzinfo=timezone.utc)
            secrets = _sample_secrets()

            # Case 1: Successful reply uses incoming chat_id and reply_parameters.message_id
            store.record_received(
                AuthorizedTelegramMessage(
                    update_id=200,
                    chat_id=555444333,
                    user_id=111222333,
                    message_id=88,
                    text="report",
                    telegram_message_time=now,
                    received_time=now,
                )
            )
            store.mark_processing(200, report_time=now)

            session_ok = _FakeSession(
                post_responses=[
                    _FakeResponse(200, {"ok": True, "result": {"message_id": 901}})
                ]
            )
            receiver_ok = TelegramReceiver(
                _sample_settings(), secrets, store, session=session_ok
            )
            res_ok = receiver_ok.deliver_reply(200, "Analisa siap")
            self.assertEqual(res_ok.status, STATUS_SENT)
            self.assertEqual(res_ok.message_id, 901)
            self.assertEqual(len(session_ok.post_calls), 1)
            sent_json = session_ok.post_calls[0][1]["json"]
            self.assertEqual(sent_json["chat_id"], 555444333)
            self.assertEqual(sent_json["reply_parameters"], {"message_id": 88})
            self.assertEqual(store.get_record(200).status, STATUS_SENT)

            # Case 2: ReadTimeout marks DELIVERY_UNKNOWN, no retry, token redacted
            store.record_received(
                AuthorizedTelegramMessage(
                    update_id=201,
                    chat_id=555444333,
                    user_id=111222333,
                    message_id=89,
                    text="report",
                    telegram_message_time=now,
                    received_time=now,
                )
            )
            store.mark_processing(201, report_time=now)
            session_timeout = _FakeSession(
                post_responses=[
                    requests.exceptions.ReadTimeout(
                        f"https://api.telegram.org/bot{secrets.telegram_bot_token}/sendMessage timed out"
                    )
                ]
            )
            receiver_timeout = TelegramReceiver(
                _sample_settings(), secrets, store, session=session_timeout
            )
            res_timeout = receiver_timeout.deliver_reply(201, "Analisa siap")
            self.assertEqual(res_timeout.status, STATUS_DELIVERY_UNKNOWN)
            self.assertEqual(len(session_timeout.post_calls), 1)
            rec_201 = store.get_record(201)
            self.assertEqual(rec_201.status, STATUS_DELIVERY_UNKNOWN)
            self.assertNotIn(secrets.telegram_bot_token, rec_201.failure_reason)

    def test_chat_action_is_a_courtesy_and_never_touches_the_state(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = AnalyzerStateStore(Path(tmp) / ANALYZER_STATE_FILE_NAME)
            secrets = _sample_secrets()

            session_ok = _FakeSession(
                post_responses=[_FakeResponse(200, {"ok": True, "result": True})]
            )
            receiver_ok = TelegramReceiver(
                _sample_settings(), secrets, store, session=session_ok
            )
            self.assertTrue(receiver_ok.send_chat_action(555444333))
            url, kwargs = session_ok.post_calls[0]
            self.assertTrue(url.endswith("/sendChatAction"))
            self.assertEqual(kwargs["json"], {"chat_id": 555444333, "action": "typing"})

            # A failed courtesy call returns False and never raises.
            session_fail = _FakeSession(
                post_responses=[requests.exceptions.ConnectionError("no route")]
            )
            receiver_fail = TelegramReceiver(
                _sample_settings(), secrets, store, session=session_fail
            )
            self.assertFalse(receiver_fail.send_chat_action(555444333))

            # No update record exists, so the state machine is untouched.
            self.assertEqual(store.state.records, {})


if __name__ == "__main__":
    unittest.main()

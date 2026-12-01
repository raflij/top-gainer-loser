"""End-to-end orchestrator for the Binance Futures daily scalping AI analyzer."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import logging
import threading
import time
from typing import Any, Callable, Dict, List, Optional, Sequence, Set, Tuple

import requests

from analyzer.ai_client import (
    AICallLimitError,
    AIClient,
    AIClientError,
    AIDeadlineExceededError,
    AIMessageResult,
    AIRequestError,
    AIResponseError,
    build_initial_prompt,
    build_repair_prompt,
    build_replacement_prompt,
)
from analyzer.analysis_validator import (
    AnalysisValidationError,
    ValidatedAnalysisOutput,
    ValidatedCandidate,
    validate_ai_output,
)
from analyzer.market_data import (
    AnalyzerBinanceTransport,
    CandidateVerificationResult,
    ExchangeInfoCache,
    InitialMarketDataBundle,
    MarketDataError,
    SelectedCandidateSpec,
    fetch_initial_market_data,
    verify_selected_candidate,
    verify_selected_candidates,
)
from analyzer.report_builder import (
    build_failure_report,
    build_progress_notice,
    build_signal_report,
)
from analyzer.report_parser import ParsedMarketReport, ReportParseError, parse_market_report
from analyzer.settings import (
    AnalyzerSecretRedactor,
    AnalyzerSecrets,
    AnalyzerSettings,
    load_default_analyzer_secrets,
    load_default_analyzer_settings,
    sanitize_analyzer_exception,
)
from analyzer.telegram_receiver import (
    ANALYZER_STATE_FILE_NAME,
    AnalyzerStateStore,
    AuthorizedTelegramMessage,
    CHAT_ACTION_REFRESH_SECONDS,
    STATUS_DELIVERY_UNKNOWN,
    STATUS_FAILED,
    STATUS_RECEIVED,
    STATUS_SENT,
    SendResult,
    TERMINAL_STATUSES,
    TelegramReceiver,
    TelegramReceiverLock,
    receiver_lock_path,
)
import main


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


@dataclass(frozen=True)
class AnalysisRunResult:
    """Outcome summary for processing one authorized Telegram report message."""

    update_id: int
    status: str
    ai_calls_made: int
    long_symbol: Optional[str] = None
    short_symbol: Optional[str] = None
    issuance_time: Optional[datetime] = None
    failure_reason: Optional[str] = None
    sent_message_ids: Tuple[int, ...] = ()


class _AnalysisDeadlineExceeded(Exception):
    """Internal sentinel raised when the monotonic analysis deadline expires."""


class _TypingIndicator:
    """Keep a Telegram typing indicator alive while the analysis runs.

    The indicator is a courtesy only. The thread is a daemon, every failure is
    swallowed, and stopping it never touches the delivery state machine.
    """

    def __init__(
        self,
        receiver: TelegramReceiver,
        chat_id: int,
        *,
        refresh_seconds: float = CHAT_ACTION_REFRESH_SECONDS,
    ) -> None:
        self._receiver = receiver
        self._chat_id = chat_id
        self._refresh_seconds = max(0.5, float(refresh_seconds))
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(
            target=self._run,
            name="analyzer-typing-indicator",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        thread = self._thread
        self._thread = None
        if thread is not None:
            thread.join(timeout=1.0)

    def _run(self) -> None:
        while not self._stop.is_set():
            self._receiver.send_chat_action(self._chat_id)
            self._stop.wait(self._refresh_seconds)


def _send_progress_notice(
    receiver: TelegramReceiver,
    update_id: int,
    stage: str,
) -> None:
    """Send the immediate acknowledgement that the analysis has started.

    The notice is deliberately not part of the terminal delivery state: it
    never marks the update as sent and its failure is ignored, so the real
    report still owns the final state transition.
    """
    record = receiver.store.get_record(update_id)
    if record is None:
        return
    try:
        receiver.send_reply(
            record.chat_id,
            record.message_id,
            build_progress_notice(stage),
        )
    except Exception:  # noqa: BLE001 - a courtesy notice never breaks the run
        return


def _remaining_seconds(deadline_monotonic: float, monotonic_fn: Callable[[], float]) -> float:
    return deadline_monotonic - monotonic_fn()


def _check_deadline(deadline_monotonic: float, monotonic_fn: Callable[[], float]) -> float:
    remaining = _remaining_seconds(deadline_monotonic, monotonic_fn)
    if remaining <= 0:
        raise _AnalysisDeadlineExceeded("Batas waktu analisis (analysis_deadline_seconds) terlampaui.")
    return remaining


def _candidate_to_spec(candidate: ValidatedCandidate) -> SelectedCandidateSpec:
    return SelectedCandidateSpec(
        direction=candidate.direction,
        symbol=candidate.symbol,
        entry_1=candidate.entry_1.price,
        stop_loss=candidate.stop_loss,
        tp_1=candidate.take_profits[0],
    )


def _candidate_to_locked_dict(candidate: ValidatedCandidate) -> Dict[str, Any]:
    return {
        "symbol": candidate.symbol,
        "confidence": candidate.confidence,
        "entry_1": str(candidate.entry_1.price),
        "entry_2": str(candidate.entry_2.price) if candidate.entry_2 is not None else None,
        "stop_loss": str(candidate.stop_loss),
        "take_profit": [str(tp) for tp in candidate.take_profits],
        "reason": list(candidate.reasons),
    }


def _has_alternative_symbol(
    market_data: InitialMarketDataBundle,
    direction: str,
    excluded_symbols: Set[str],
) -> bool:
    group = market_data.strongest if direction == "long" else market_data.weakest
    return any(item.symbol not in excluded_symbols for item in group)


def _deliver_messages(
    receiver: TelegramReceiver,
    update_id: int,
    messages: Sequence[str],
    *,
    before_delivery: Optional[Callable[[], None]] = None,
) -> Tuple[str, Optional[str], Tuple[int, ...]]:
    """Send 1 or 2 plain-text messages for an active PROCESSING update_id."""
    if before_delivery is not None:
        before_delivery()
    if not messages:
        receiver.store.mark_failed(update_id, "empty_report_messages")
        return STATUS_FAILED, "empty_report_messages", ()

    if len(messages) == 1:
        res: SendResult = receiver.deliver_reply(update_id, messages[0])
        msg_ids = (res.message_id,) if res.message_id is not None else ()
        return res.status, res.reason, msg_ids

    record = receiver.store.get_record(update_id)
    if record is None:
        return STATUS_FAILED, "unknown_update_id", ()

    sent_ids: List[int] = []
    for part in messages:
        res = receiver.send_reply(record.chat_id, record.message_id, part)
        if res.message_id is not None:
            sent_ids.append(res.message_id)
        if res.status == STATUS_DELIVERY_UNKNOWN:
            reason = res.reason or "delivery_unknown"
            receiver.store.mark_delivery_unknown(update_id, reason)
            return STATUS_DELIVERY_UNKNOWN, reason, tuple(sent_ids)
        if res.status == STATUS_FAILED:
            reason = res.reason or "send_failed"
            receiver.store.mark_failed(update_id, reason)
            return STATUS_FAILED, reason, tuple(sent_ids)

    receiver.store.mark_sent(update_id)
    return STATUS_SENT, None, tuple(sent_ids)


def _send_failure_notice(
    receiver: TelegramReceiver,
    update_id: int,
    *,
    reason: str,
    utc_now: Callable[[], datetime],
    report_time: Optional[datetime],
    long_unavailable_reason: Optional[str],
    short_unavailable_reason: Optional[str],
    redactor: AnalyzerSecretRedactor,
    ai_calls_made: int,
    before_delivery: Optional[Callable[[], None]] = None,
) -> AnalysisRunResult:
    failure_messages = build_failure_report(
        reason=reason,
        failure_time=utc_now(),
        report_time=report_time,
        long_unavailable_reason=long_unavailable_reason,
        short_unavailable_reason=short_unavailable_reason,
        redactor=redactor,
    )
    status, send_reason, msg_ids = _deliver_messages(
        receiver,
        update_id,
        failure_messages,
        before_delivery=before_delivery,
    )
    return AnalysisRunResult(
        update_id=update_id,
        status=status,
        ai_calls_made=ai_calls_made,
        failure_reason=send_reason or reason,
        sent_message_ids=msg_ids,
    )


def process_authorized_message(
    message: AuthorizedTelegramMessage,
    *,
    settings: AnalyzerSettings,
    secrets: AnalyzerSecrets,
    receiver: TelegramReceiver,
    exchange_info_cache: Optional[ExchangeInfoCache] = None,
    binance_session: Any = None,
    ai_session: Any = None,
    monotonic: Callable[[], float] = time.monotonic,
    utc_now: Callable[[], datetime] = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
    logger: Optional[logging.Logger] = None,
) -> AnalysisRunResult:
    """Run the bounded end-to-end analysis pipeline for one authorized Telegram update.

    The user gets an immediate acknowledgement and a live typing indicator
    while the pipeline runs, so a long analysis never looks like a silent bot.
    Both signals are courtesies: they never own the terminal delivery state.
    """
    redactor = AnalyzerSecretRedactor(
        telegram_bot_token=secrets.telegram_bot_token,
        ai_api_key=secrets.ai_api_key,
    )
    log = logger or logging.getLogger("analyzer.orchestrator")

    existing = receiver.store.get_record(message.update_id)
    if existing is None:
        existing = receiver.store.record_received(message)
    elif existing.status in TERMINAL_STATUSES:
        return AnalysisRunResult(
            update_id=message.update_id,
            status="SKIPPED",
            ai_calls_made=0,
            failure_reason=existing.failure_reason,
        )

    if existing.status == STATUS_RECEIVED:
        receiver.store.mark_processing(message.update_id)

    _send_progress_notice(receiver, message.update_id, "Menyiapkan data pasar Binance")

    indicator = _TypingIndicator(receiver, message.chat_id)
    indicator.start()
    try:
        return _analyze_and_deliver(
            message,
            settings=settings,
            secrets=secrets,
            receiver=receiver,
            exchange_info_cache=exchange_info_cache,
            binance_session=binance_session,
            ai_session=ai_session,
            monotonic=monotonic,
            utc_now=utc_now,
            sleep=sleep,
            redactor=redactor,
            logger=log,
            stop_indicator=indicator.stop,
        )
    finally:
        indicator.stop()


def _analyze_and_deliver(
    message: AuthorizedTelegramMessage,
    *,
    settings: AnalyzerSettings,
    secrets: AnalyzerSecrets,
    receiver: TelegramReceiver,
    exchange_info_cache: Optional[ExchangeInfoCache],
    binance_session: Any,
    ai_session: Any,
    monotonic: Callable[[], float],
    utc_now: Callable[[], datetime],
    sleep: Callable[[float], None],
    redactor: AnalyzerSecretRedactor,
    logger: logging.Logger,
    stop_indicator: Optional[Callable[[], None]] = None,
) -> AnalysisRunResult:
    """Run the analysis pipeline and deliver its result for one authorized update."""
    start_monotonic = monotonic()
    deadline_monotonic = start_monotonic + float(settings.analysis_deadline_seconds)

    report: Optional[ParsedMarketReport] = None
    ai_client = AIClient(
        settings,
        secrets,
        session=ai_session,
        redactor=redactor,
        logger=logger,
    )
    long_unavailable_reason: Optional[str] = None
    short_unavailable_reason: Optional[str] = None

    try:
        _check_deadline(deadline_monotonic, monotonic)

        # 1. Parse and validate the legacy monitor report
        report = parse_market_report(
            message.text,
            max_report_age_minutes=settings.max_report_age_minutes,
            received_time=message.received_time,
        )

        _check_deadline(deadline_monotonic, monotonic)

        # 2. Fetch initial bounded Binance market data via isolated shared client
        transport = AnalyzerBinanceTransport(
            settings,
            session=binance_session,
            monotonic=monotonic,
            utc_now=utc_now,
            sleep=sleep,
            redactor=redactor,
        )
        cache = exchange_info_cache or ExchangeInfoCache()
        market_data = fetch_initial_market_data(
            report,
            settings,
            transport=transport,
            exchange_info_cache=cache,
            deadline_monotonic=deadline_monotonic,
        )
        analysis_time_ms = market_data.server_time_ms
        analysis_time = datetime.fromtimestamp(analysis_time_ms / 1000, tz=timezone.utc)

        if not market_data.strongest:
            long_unavailable_reason = "Tidak ada simbol valid pada grup strongest."
        if not market_data.weakest:
            short_unavailable_reason = "Tidak ada simbol valid pada grup weakest."

        # 3. AI Call #1 + optional Call #2 (repair-only OR replacement-only)
        remaining = _check_deadline(deadline_monotonic, monotonic)
        sys_prompt, init_messages = build_initial_prompt(report, market_data, settings)

        repair_used = False
        validated: Optional[ValidatedAnalysisOutput] = None
        call1_result: Optional[AIMessageResult] = None
        call1_raw_text = ""
        repair_errors: Optional[Sequence[str]] = None

        try:
            call1_result = ai_client.request_messages(
                sys_prompt,
                init_messages,
                remaining_deadline_seconds=remaining,
            )
            call1_raw_text = call1_result.raw_text
            validated = validate_ai_output(
                call1_result.parsed_json,
                market_data,
                settings,
            )
        except AIResponseError as exc:
            repair_errors = (str(exc),)
            call1_raw_text = exc.detail or str(exc)
        except AnalysisValidationError as exc:
            repair_errors = exc.errors

        if validated is None:
            if repair_errors is None or ai_client.calls_remaining <= 0:
                return _send_failure_notice(
                    receiver,
                    message.update_id,
                    reason="Output AI tidak valid dan perbaikan tidak tersedia.",
                    utc_now=utc_now,
                    report_time=report.report_time,
                    long_unavailable_reason=long_unavailable_reason,
                    short_unavailable_reason=short_unavailable_reason,
                    redactor=redactor,
                    ai_calls_made=ai_client.calls_made,
                    before_delivery=stop_indicator,
                )

            remaining = _check_deadline(deadline_monotonic, monotonic)
            repair_used = True
            rep_sys, rep_msgs = build_repair_prompt(
                report,
                market_data,
                settings,
                previous_raw_output=call1_raw_text,
                validation_errors=repair_errors,
            )
            call2_result = ai_client.request_messages(
                rep_sys,
                rep_msgs,
                remaining_deadline_seconds=remaining,
            )
            validated = validate_ai_output(
                call2_result.parsed_json,
                market_data,
                settings,
            )

        long_cand = validated.long_candidate
        short_cand = validated.short_candidate
        if long_cand is None and validated.long_null_reason:
            long_unavailable_reason = validated.long_null_reason
        if short_cand is None and validated.short_null_reason:
            short_unavailable_reason = validated.short_null_reason

        # 4. Post-analysis verification for selected candidates
        specs: List[SelectedCandidateSpec] = []
        if long_cand is not None:
            specs.append(_candidate_to_spec(long_cand))
        if short_cand is not None:
            specs.append(_candidate_to_spec(short_cand))

        verifications: Dict[str, CandidateVerificationResult] = {}
        if specs:
            _check_deadline(deadline_monotonic, monotonic)
            verifications = verify_selected_candidates(
                specs,
                settings,
                analysis_time_ms=analysis_time_ms,
                transport=transport,
                deadline_monotonic=deadline_monotonic,
            )

        long_verif = verifications.get("LONG")
        short_verif = verifications.get("SHORT")

        long_failed = long_cand is not None and (long_verif is None or not long_verif.passed)
        short_failed = short_cand is not None and (short_verif is None or not short_verif.passed)

        if long_failed and long_verif is not None and long_verif.invalid_reason:
            long_unavailable_reason = long_verif.invalid_reason
        if short_failed and short_verif is not None and short_verif.invalid_reason:
            short_unavailable_reason = short_verif.invalid_reason

        # 5. Optional replacement-only Call #2 (never combined with repair)
        if (long_failed or short_failed) and not repair_used and ai_client.calls_remaining > 0:
            excluded: Set[str] = set()
            if long_cand is not None:
                excluded.add(long_cand.symbol)
            if short_cand is not None:
                excluded.add(short_cand.symbol)

            target_dir: Optional[str] = None
            if long_failed and _has_alternative_symbol(market_data, "long", excluded):
                target_dir = "long"
            elif short_failed and _has_alternative_symbol(market_data, "short", excluded):
                target_dir = "short"
            elif long_failed:
                long_unavailable_reason = (
                    f"{long_unavailable_reason or 'Gagal verifikasi'}; seluruh simbol grup strongest sudah dicoba."
                )
            elif short_failed:
                short_unavailable_reason = (
                    f"{short_unavailable_reason or 'Gagal verifikasi'}; seluruh simbol grup weakest sudah dicoba."
                )

            if target_dir is not None:
                remaining = _check_deadline(deadline_monotonic, monotonic)
                locked_dir = "short" if target_dir == "long" else "long"
                locked_cand = short_cand if target_dir == "long" else long_cand
                locked_verif = short_verif if target_dir == "long" else long_verif
                locked_dict = (
                    _candidate_to_locked_dict(locked_cand)
                    if locked_cand is not None and locked_verif is not None and locked_verif.passed
                    else None
                )

                repl_sys, repl_msgs = build_replacement_prompt(
                    report,
                    market_data,
                    settings,
                    target_direction=target_dir,
                    excluded_symbols=sorted(excluded),
                    locked_direction=locked_dir,
                    locked_candidate=locked_dict,
                )
                repl_result = ai_client.request_messages(
                    repl_sys,
                    repl_msgs,
                    remaining_deadline_seconds=remaining,
                )
                repl_validated = validate_ai_output(
                    repl_result.parsed_json,
                    market_data,
                    settings,
                    requested_directions=(target_dir,),
                    excluded_symbols=excluded,
                )

                new_cand = (
                    repl_validated.long_candidate
                    if target_dir == "long"
                    else repl_validated.short_candidate
                )
                if new_cand is None:
                    reason_text = (
                        repl_validated.long_null_reason
                        if target_dir == "long"
                        else repl_validated.short_null_reason
                    ) or "Kandidat pengganti tidak tersedia."
                    if target_dir == "long":
                        long_cand = None
                        long_verif = None
                        long_unavailable_reason = reason_text
                    else:
                        short_cand = None
                        short_verif = None
                        short_unavailable_reason = reason_text
                else:
                    _check_deadline(deadline_monotonic, monotonic)
                    new_verif = verify_selected_candidate(
                        _candidate_to_spec(new_cand),
                        settings,
                        analysis_time_ms=analysis_time_ms,
                        transport=transport,
                        deadline_monotonic=deadline_monotonic,
                    )
                    if target_dir == "long":
                        long_cand = new_cand
                        long_verif = new_verif
                        if not new_verif.passed:
                            long_unavailable_reason = (
                                new_verif.invalid_reason or "Kandidat pengganti gagal verifikasi."
                            )
                        else:
                            long_unavailable_reason = None
                    else:
                        short_cand = new_cand
                        short_verif = new_verif
                        if not new_verif.passed:
                            short_unavailable_reason = (
                                new_verif.invalid_reason or "Kandidat pengganti gagal verifikasi."
                            )
                        else:
                            short_unavailable_reason = None

        long_passed = long_cand is not None and long_verif is not None and long_verif.passed
        short_passed = short_cand is not None and short_verif is not None and short_verif.passed

        if not long_passed and not short_passed:
            return _send_failure_notice(
                receiver,
                message.update_id,
                reason="Tidak ada kandidat yang lolos verifikasi pasca-analisis.",
                utc_now=utc_now,
                report_time=report.report_time,
                long_unavailable_reason=long_unavailable_reason,
                short_unavailable_reason=short_unavailable_reason,
                redactor=redactor,
                ai_calls_made=ai_client.calls_made,
                before_delivery=stop_indicator,
            )

        # 6. Final deadline check before capturing issuance_time and sending signal
        _check_deadline(deadline_monotonic, monotonic)
        issuance_time = utc_now()

        built = build_signal_report(
            settings=settings,
            report_time=report.report_time,
            analysis_time=analysis_time,
            issuance_time=issuance_time,
            long_candidate=long_cand if long_passed else None,
            short_candidate=short_cand if short_passed else None,
            long_verification=long_verif if long_passed else None,
            short_verification=short_verif if short_passed else None,
            long_unavailable_reason=long_unavailable_reason if not long_passed else None,
            short_unavailable_reason=short_unavailable_reason if not short_passed else None,
            redactor=redactor,
        )

        status, send_reason, msg_ids = _deliver_messages(
            receiver,
            message.update_id,
            built.messages,
            before_delivery=stop_indicator,
        )
        return AnalysisRunResult(
            update_id=message.update_id,
            status=status,
            ai_calls_made=ai_client.calls_made,
            long_symbol=long_cand.symbol if long_passed and long_cand is not None else None,
            short_symbol=short_cand.symbol if short_passed and short_cand is not None else None,
            issuance_time=issuance_time,
            failure_reason=send_reason,
            sent_message_ids=msg_ids,
        )

    except (_AnalysisDeadlineExceeded, AIDeadlineExceededError):
        return _send_failure_notice(
            receiver,
            message.update_id,
            reason="Batas waktu analisis terlampaui sebelum sinyal dapat diterbitkan.",
            utc_now=utc_now,
            report_time=report.report_time if report is not None else None,
            long_unavailable_reason=long_unavailable_reason,
            short_unavailable_reason=short_unavailable_reason,
            redactor=redactor,
            ai_calls_made=ai_client.calls_made,
            before_delivery=stop_indicator,
        )
    except (
        ReportParseError,
        MarketDataError,
        AIClientError,
        AnalysisValidationError,
    ) as exc:
        safe_detail = sanitize_analyzer_exception(exc, redactor)
        return _send_failure_notice(
            receiver,
            message.update_id,
            reason=safe_detail,
            utc_now=utc_now,
            report_time=report.report_time if report is not None else None,
            long_unavailable_reason=long_unavailable_reason,
            short_unavailable_reason=short_unavailable_reason,
            redactor=redactor,
            ai_calls_made=ai_client.calls_made,
            before_delivery=stop_indicator,
        )
    except Exception as exc:  # noqa: BLE001
        safe_detail = sanitize_analyzer_exception(exc, redactor)
        return _send_failure_notice(
            receiver,
            message.update_id,
            reason=f"Kesalahan internal analyzer: {safe_detail}",
            utc_now=utc_now,
            report_time=report.report_time if report is not None else None,
            long_unavailable_reason=long_unavailable_reason,
            short_unavailable_reason=short_unavailable_reason,
            redactor=redactor,
            ai_calls_made=ai_client.calls_made,
            before_delivery=stop_indicator,
        )


def run_analyzer_once(
    *,
    settings: Optional[AnalyzerSettings] = None,
    secrets: Optional[AnalyzerSecrets] = None,
    store: Optional[AnalyzerStateStore] = None,
    receiver: Optional[TelegramReceiver] = None,
    exchange_info_cache: Optional[ExchangeInfoCache] = None,
    telegram_session: Any = None,
    binance_session: Any = None,
    ai_session: Any = None,
    long_poll_seconds: int = 0,
    monotonic: Callable[[], float] = time.monotonic,
    utc_now: Callable[[], datetime] = _utc_now,
    sleep: Callable[[float], None] = time.sleep,
) -> Tuple[AnalysisRunResult, ...]:
    """Poll Telegram once under single-process lock and process any authorized reports."""
    cfg = settings or load_default_analyzer_settings()
    sec = secrets or load_default_analyzer_secrets()
    redactor = AnalyzerSecretRedactor(
        telegram_bot_token=sec.telegram_bot_token,
        ai_api_key=sec.ai_api_key,
    )
    state_store = store or AnalyzerStateStore(
        main.project_path(ANALYZER_STATE_FILE_NAME),
        redactor=redactor,
    )
    lock = TelegramReceiverLock(receiver_lock_path(sec.telegram_bot_token))
    lock.acquire()
    try:
        active_receiver = receiver or TelegramReceiver(
            cfg,
            sec,
            state_store,
            lock=lock,
            session=telegram_session or requests.Session(),
            utc_now=utc_now,
        )
        resumable_ids = state_store.recover_on_restart()
        cache = exchange_info_cache or ExchangeInfoCache()
        results: List[AnalysisRunResult] = []

        for uid in resumable_ids:
            rec = state_store.get_record(uid)
            if rec is None or rec.status != STATUS_RECEIVED:
                continue
            # Resumable RECEIVED records without raw message text cannot be re-parsed;
            # transition cleanly to FAILED without auto-replaying stale content.
            state_store.mark_failed(uid, "received_without_payload_on_restart")
            results.append(
                AnalysisRunResult(
                    update_id=uid,
                    status=STATUS_FAILED,
                    ai_calls_made=0,
                    failure_reason="received_without_payload_on_restart",
                )
            )

        messages = active_receiver.poll_once(long_poll_seconds=long_poll_seconds)
        for msg in messages:
            res = process_authorized_message(
                msg,
                settings=cfg,
                secrets=sec,
                receiver=active_receiver,
                exchange_info_cache=cache,
                binance_session=binance_session,
                ai_session=ai_session,
                monotonic=monotonic,
                utc_now=utc_now,
                sleep=sleep,
            )
            results.append(res)
        return tuple(results)
    finally:
        lock.release()


def run_analyzer_cli() -> int:
    """Standalone CLI entrypoint for running one analyzer polling cycle."""
    try:
        run_analyzer_once()
        return main.EXIT_CODE_SUCCESS
    except main.ConfigurationError as exc:
        logging.getLogger("analyzer.orchestrator").error("Configuration error: %s", exc)
        return main.EXIT_CODE_INVALID_CONFIGURATION
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("analyzer.orchestrator").error(
            "Analyzer halted: %s", sanitize_analyzer_exception(exc)
        )
        return main.EXIT_CODE_RUNTIME_FAILURE


if __name__ == "__main__":
    raise SystemExit(run_analyzer_cli())

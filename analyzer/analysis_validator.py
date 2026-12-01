"""Deterministic local validation, R:R math, and allocation estimation for AI candidates."""

from __future__ import annotations

from dataclasses import dataclass
from decimal import Decimal, ROUND_DOWN, localcontext
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from analyzer.market_data import InitialMarketDataBundle, SymbolMarketSnapshot
from analyzer.settings import AnalyzerSettings

CONFIDENCE_LEVELS = frozenset({"TINGGI", "SEDANG", "RENDAH"})
RR_STATUS_MET = "MEMENUHI"
RR_STATUS_BELOW_TARGET = "DI BAWAH TARGET"

MAX_REASON_ITEMS = 3
MAX_REASON_CHARS = 240
MAX_TP_ITEMS = 3

_ROOT_KEYS = frozenset({"long", "short"})
_CANDIDATE_KEYS = frozenset(
    {
        "symbol",
        "confidence",
        "entry_1",
        "entry_2",
        "stop_loss",
        "take_profit",
        "reason",
    }
)
_DECIMAL_MATH_PRECISION = 50
_HUNDRED = Decimal("100")


class AnalysisValidationError(Exception):
    """Raised when AI output violates schema, filter, or ordering rules."""

    def __init__(self, errors: Sequence[str]) -> None:
        cleaned = tuple(str(err) for err in errors if str(err).strip())
        if not cleaned:
            cleaned = ("Validasi output AI gagal.",)
        self.errors: Tuple[str, ...] = cleaned
        super().__init__("; ".join(cleaned))


@dataclass(frozen=True)
class EntryEvaluation:
    """Validated entry price, gross R:R, and optional nominal quantity estimate."""

    label: str
    price: Decimal
    gross_rr: Decimal
    rr_status: str
    notional_usdt: Optional[Decimal] = None
    estimated_qty: Optional[Decimal] = None
    actual_notional_usdt: Optional[Decimal] = None
    min_qty_ok: Optional[bool] = None
    max_qty_ok: Optional[bool] = None
    min_notional_ok: Optional[bool] = None


@dataclass(frozen=True)
class AllocationSimulation:
    """Indicative allocation simulation when reference_margin_total_usdt is set."""

    reference_margin_total_usdt: Decimal
    allocation_pct: Decimal
    leverage_reference: int
    indicative_margin_usdt: Decimal
    indicative_notional_usdt: Decimal
    simulated_avg_entry: Optional[Decimal]
    combined_gross_rr: Optional[Decimal]
    combined_rr_status: Optional[str]


@dataclass(frozen=True)
class ValidatedCandidate:
    """Fully validated LONG or SHORT candidate ready for post-analysis verification."""

    direction: str
    symbol: str
    confidence: str
    entry_1: EntryEvaluation
    entry_2: Optional[EntryEvaluation]
    stop_loss: Decimal
    take_profits: Tuple[Decimal, ...]
    reasons: Tuple[str, ...]
    snapshot: SymbolMarketSnapshot
    allocation: Optional[AllocationSimulation]
    warnings: Tuple[str, ...]


@dataclass(frozen=True)
class ValidatedAnalysisOutput:
    """Validated AI output containing up to one LONG and one SHORT candidate."""

    long_candidate: Optional[ValidatedCandidate]
    short_candidate: Optional[ValidatedCandidate]
    long_null_reason: Optional[str] = None
    short_null_reason: Optional[str] = None


def _parse_positive_json_decimal(
    value: Any,
    field_name: str,
    errors: List[str],
) -> Optional[Decimal]:
    """Parse a finite positive JSON number (int or Decimal, never bool/str/float)."""
    if isinstance(value, bool) or not isinstance(value, (int, Decimal)):
        errors.append(f"{field_name} harus berupa angka JSON positif (bukan bool/string/float).")
        return None
    dec = Decimal(value) if isinstance(value, int) else value
    if not dec.is_finite():
        errors.append(f"{field_name} harus berupa angka finite (bukan NaN/Infinity).")
        return None
    if dec <= Decimal("0"):
        errors.append(f"{field_name} harus lebih besar dari 0.")
        return None
    return dec


def _is_exact_tick_multiple(price: Decimal, tick_size: Decimal) -> bool:
    """Return True if price is an exact Decimal multiple of tick_size."""
    with localcontext() as ctx:
        ctx.prec = _DECIMAL_MATH_PRECISION
        return (price % tick_size) == Decimal("0")


def _compute_gross_rr(
    direction: str,
    entry_price: Decimal,
    stop_loss: Decimal,
    tp_1: Decimal,
) -> Optional[Decimal]:
    """Compute gross R:R against TP1 using exact Decimal arithmetic."""
    with localcontext() as ctx:
        ctx.prec = _DECIMAL_MATH_PRECISION
        if direction == "long":
            denominator = entry_price - stop_loss
            numerator = tp_1 - entry_price
        else:
            denominator = stop_loss - entry_price
            numerator = entry_price - tp_1
        if denominator <= Decimal("0"):
            return None
        return numerator / denominator


def _round_down_to_step(raw_qty: Decimal, step_size: Decimal) -> Decimal:
    """Round quantity down to an exact multiple of step_size."""
    with localcontext() as ctx:
        ctx.prec = _DECIMAL_MATH_PRECISION
        steps = (raw_qty / step_size).to_integral_value(rounding=ROUND_DOWN)
        return steps * step_size


def _validate_candidate(
    direction: str,
    raw_candidate: Any,
    valid_snapshots: Dict[str, SymbolMarketSnapshot],
    excluded_set: frozenset[str],
    settings: AnalyzerSettings,
    errors: List[str],
) -> Optional[ValidatedCandidate]:
    prefix = direction
    if not isinstance(raw_candidate, dict):
        errors.append(f"{prefix} harus berupa JSON object atau null.")
        return None

    actual_keys = set(raw_candidate.keys())
    missing_keys = sorted(_CANDIDATE_KEYS - actual_keys)
    extra_keys = sorted(actual_keys - _CANDIDATE_KEYS)
    if missing_keys:
        errors.append(f"{prefix} kekurangan field wajib: {', '.join(missing_keys)}.")
    if extra_keys:
        errors.append(f"{prefix} memiliki field tidak dikenal: {', '.join(extra_keys)}.")
    if missing_keys or extra_keys:
        return None

    local_errors: List[str] = []

    raw_symbol = raw_candidate["symbol"]
    snapshot: Optional[SymbolMarketSnapshot] = None
    symbol = ""
    if not isinstance(raw_symbol, str) or not raw_symbol.strip():
        local_errors.append(f"{prefix}.symbol harus berupa string non-kosong.")
    else:
        symbol = raw_symbol.strip()
        if symbol in excluded_set:
            local_errors.append(f"{prefix}.symbol '{symbol}' termasuk simbol yang dikecualikan.")
        elif symbol not in valid_snapshots:
            expected_group = "strongest" if direction == "long" else "weakest"
            local_errors.append(
                f"{prefix}.symbol '{symbol}' tidak berada di grup valid {expected_group}."
            )
        else:
            snapshot = valid_snapshots[symbol]

    confidence = raw_candidate["confidence"]
    if not isinstance(confidence, str) or confidence not in CONFIDENCE_LEVELS:
        local_errors.append(
            f"{prefix}.confidence harus salah satu dari TINGGI, SEDANG, atau RENDAH."
        )

    raw_reasons = raw_candidate["reason"]
    reasons: List[str] = []
    if not isinstance(raw_reasons, list) or not (1 <= len(raw_reasons) <= MAX_REASON_ITEMS):
        local_errors.append(f"{prefix}.reason harus berupa array berisi 1 sampai {MAX_REASON_ITEMS} string.")
    else:
        for idx, item in enumerate(raw_reasons, start=1):
            if not isinstance(item, str) or not item.strip():
                local_errors.append(f"{prefix}.reason[{idx}] harus berupa string non-kosong.")
            elif len(item) > MAX_REASON_CHARS:
                local_errors.append(
                    f"{prefix}.reason[{idx}] melebihi batas {MAX_REASON_CHARS} karakter."
                )
            else:
                reasons.append(item.strip())

    entry_1_price = _parse_positive_json_decimal(
        raw_candidate["entry_1"], f"{prefix}.entry_1", local_errors
    )
    raw_entry_2 = raw_candidate["entry_2"]
    entry_2_price: Optional[Decimal] = None
    if raw_entry_2 is not None:
        entry_2_price = _parse_positive_json_decimal(
            raw_entry_2, f"{prefix}.entry_2", local_errors
        )
    stop_loss_price = _parse_positive_json_decimal(
        raw_candidate["stop_loss"], f"{prefix}.stop_loss", local_errors
    )

    raw_tps = raw_candidate["take_profit"]
    tp_prices: List[Decimal] = []
    if not isinstance(raw_tps, list) or not (1 <= len(raw_tps) <= MAX_TP_ITEMS):
        local_errors.append(
            f"{prefix}.take_profit harus berupa array berisi 1 sampai {MAX_TP_ITEMS} angka."
        )
    else:
        for idx, tp_val in enumerate(raw_tps, start=1):
            parsed_tp = _parse_positive_json_decimal(
                tp_val, f"{prefix}.take_profit[{idx}]", local_errors
            )
            if parsed_tp is not None:
                tp_prices.append(parsed_tp)

    if local_errors or snapshot is None:
        errors.extend(local_errors)
        return None

    assert entry_1_price is not None
    assert stop_loss_price is not None

    tick_size = snapshot.filters.tick_size
    price_checks: List[Tuple[str, Decimal]] = [
        (f"{prefix}.entry_1", entry_1_price),
        (f"{prefix}.stop_loss", stop_loss_price),
    ]
    if entry_2_price is not None:
        price_checks.append((f"{prefix}.entry_2", entry_2_price))
    for idx, tp_price in enumerate(tp_prices, start=1):
        price_checks.append((f"{prefix}.take_profit[{idx}]", tp_price))

    for field_name, price_val in price_checks:
        if not _is_exact_tick_multiple(price_val, tick_size):
            local_errors.append(
                f"{field_name} ({price_val}) bukan kelipatan tepat tickSize ({tick_size}) untuk {symbol}."
            )

    last_price = snapshot.last_price
    if entry_2_price is not None and entry_1_price == entry_2_price:
        local_errors.append(f"{prefix}.entry_1 dan {prefix}.entry_2 tidak boleh bernilai sama.")

    if direction == "long":
        if entry_2_price is not None:
            if not (stop_loss_price < entry_2_price < entry_1_price < last_price):
                local_errors.append(
                    f"{prefix} wajib memenuhi stop_loss < entry_2 < entry_1 < last_price ({last_price})."
                )
        else:
            if not (stop_loss_price < entry_1_price < last_price):
                local_errors.append(
                    f"{prefix} wajib memenuhi stop_loss < entry_1 < last_price ({last_price})."
                )
        prev_tp = entry_1_price
        for idx, tp_price in enumerate(tp_prices, start=1):
            if not (prev_tp < tp_price):
                local_errors.append(
                    f"{prefix}.take_profit[{idx}] harus lebih tinggi dan menaik ketat di atas entry_1."
                )
                break
            prev_tp = tp_price
    else:
        if entry_2_price is not None:
            if not (last_price < entry_1_price < entry_2_price < stop_loss_price):
                local_errors.append(
                    f"{prefix} wajib memenuhi last_price ({last_price}) < entry_1 < entry_2 < stop_loss."
                )
        else:
            if not (last_price < entry_1_price < stop_loss_price):
                local_errors.append(
                    f"{prefix} wajib memenuhi last_price ({last_price}) < entry_1 < stop_loss."
                )
        prev_tp = entry_1_price
        for idx, tp_price in enumerate(tp_prices, start=1):
            if not (tp_price < prev_tp):
                local_errors.append(
                    f"{prefix}.take_profit[{idx}] harus lebih rendah dan menurun ketat di bawah entry_1."
                )
                break
            prev_tp = tp_price

    if local_errors:
        errors.extend(local_errors)
        return None

    tp_1 = tp_prices[0]
    warnings: List[str] = []

    rr_1 = _compute_gross_rr(direction, entry_1_price, stop_loss_price, tp_1)
    if rr_1 is None:
        errors.append(f"{prefix}.entry_1 menghasilkan penyebut R:R tidak valid (<= 0).")
        return None
    rr_1_status = RR_STATUS_MET if rr_1 >= settings.target_rr else RR_STATUS_BELOW_TARGET
    if rr_1_status == RR_STATUS_BELOW_TARGET:
        warnings.append(
            f"R:R Entry 1 ({rr_1:.2f}) di bawah target ({settings.target_rr})."
        )

    rr_2: Optional[Decimal] = None
    rr_2_status: Optional[str] = None
    if entry_2_price is not None:
        rr_2 = _compute_gross_rr(direction, entry_2_price, stop_loss_price, tp_1)
        if rr_2 is None:
            errors.append(f"{prefix}.entry_2 menghasilkan penyebut R:R tidak valid (<= 0).")
            return None
        rr_2_status = RR_STATUS_MET if rr_2 >= settings.target_rr else RR_STATUS_BELOW_TARGET
        if rr_2_status == RR_STATUS_BELOW_TARGET:
            warnings.append(
                f"R:R Entry 2 ({rr_2:.2f}) di bawah target ({settings.target_rr})."
            )

    ref_margin = settings.reference_margin_total_usdt
    if ref_margin is None:
        entry_1_eval = EntryEvaluation(
            label="entry_1",
            price=entry_1_price,
            gross_rr=rr_1,
            rr_status=rr_1_status,
        )
        entry_2_eval = (
            EntryEvaluation(
                label="entry_2",
                price=entry_2_price,
                gross_rr=rr_2,
                rr_status=rr_2_status,
            )
            if entry_2_price is not None and rr_2 is not None and rr_2_status is not None
            else None
        )
        return ValidatedCandidate(
            direction=direction,
            symbol=symbol,
            confidence=confidence,
            entry_1=entry_1_eval,
            entry_2=entry_2_eval,
            stop_loss=stop_loss_price,
            take_profits=tuple(tp_prices),
            reasons=tuple(reasons),
            snapshot=snapshot,
            allocation=None,
            warnings=tuple(warnings),
        )

    with localcontext() as ctx:
        ctx.prec = _DECIMAL_MATH_PRECISION
        indicative_margin = ref_margin * settings.position_margin_allocation_pct / _HUNDRED
        indicative_notional = indicative_margin * Decimal(settings.leverage_reference)

        if entry_2_price is None:
            e1_notional = indicative_notional
            e2_notional: Optional[Decimal] = None
        else:
            e1_notional = (
                indicative_notional * settings.entry_allocation_split["entry_1"] / _HUNDRED
            )
            e2_notional = (
                indicative_notional * settings.entry_allocation_split["entry_2"] / _HUNDRED
            )

        filters = snapshot.filters
        e1_qty = _round_down_to_step(e1_notional / entry_1_price, filters.step_size)
        e1_actual_notional = e1_qty * entry_1_price
        e1_min_qty_ok = e1_qty >= filters.min_qty
        e1_max_qty_ok = e1_qty <= filters.max_qty
        e1_min_notional_ok = e1_actual_notional >= filters.min_notional

        if not e1_min_qty_ok:
            warnings.append(f"Estimasi qty Entry 1 ({e1_qty}) di bawah minQty ({filters.min_qty}).")
        if not e1_max_qty_ok:
            warnings.append(f"Estimasi qty Entry 1 ({e1_qty}) melebihi maxQty ({filters.max_qty}).")
        if not e1_min_notional_ok:
            warnings.append(
                f"Estimasi notional Entry 1 ({e1_actual_notional:.2f}) di bawah MIN_NOTIONAL ({filters.min_notional})."
            )

        entry_1_eval = EntryEvaluation(
            label="entry_1",
            price=entry_1_price,
            gross_rr=rr_1,
            rr_status=rr_1_status,
            notional_usdt=e1_notional,
            estimated_qty=e1_qty,
            actual_notional_usdt=e1_actual_notional,
            min_qty_ok=e1_min_qty_ok,
            max_qty_ok=e1_max_qty_ok,
            min_notional_ok=e1_min_notional_ok,
        )

        entry_2_eval = None
        e2_qty = Decimal("0")
        if entry_2_price is not None and e2_notional is not None and rr_2 is not None and rr_2_status is not None:
            e2_qty = _round_down_to_step(e2_notional / entry_2_price, filters.step_size)
            e2_actual_notional = e2_qty * entry_2_price
            e2_min_qty_ok = e2_qty >= filters.min_qty
            e2_max_qty_ok = e2_qty <= filters.max_qty
            e2_min_notional_ok = e2_actual_notional >= filters.min_notional

            if not e2_min_qty_ok:
                warnings.append(
                    f"Estimasi qty Entry 2 ({e2_qty}) di bawah minQty ({filters.min_qty})."
                )
            if not e2_max_qty_ok:
                warnings.append(
                    f"Estimasi qty Entry 2 ({e2_qty}) melebihi maxQty ({filters.max_qty})."
                )
            if not e2_min_notional_ok:
                warnings.append(
                    f"Estimasi notional Entry 2 ({e2_actual_notional:.2f}) di bawah MIN_NOTIONAL ({filters.min_notional})."
                )

            entry_2_eval = EntryEvaluation(
                label="entry_2",
                price=entry_2_price,
                gross_rr=rr_2,
                rr_status=rr_2_status,
                notional_usdt=e2_notional,
                estimated_qty=e2_qty,
                actual_notional_usdt=e2_actual_notional,
                min_qty_ok=e2_min_qty_ok,
                max_qty_ok=e2_max_qty_ok,
                min_notional_ok=e2_min_notional_ok,
            )

        total_qty = e1_qty + (e2_qty if entry_2_price is not None else Decimal("0"))
        if total_qty > Decimal("0"):
            if entry_2_price is not None:
                simulated_avg_entry = (e1_qty * entry_1_price + e2_qty * entry_2_price) / total_qty
            else:
                simulated_avg_entry = entry_1_price
            combined_rr = _compute_gross_rr(
                direction, simulated_avg_entry, stop_loss_price, tp_1
            )
            combined_rr_status: Optional[str] = None
            if combined_rr is not None:
                combined_rr_status = (
                    RR_STATUS_MET
                    if combined_rr >= settings.target_rr
                    else RR_STATUS_BELOW_TARGET
                )
        else:
            simulated_avg_entry = None
            combined_rr = None
            combined_rr_status = None
            warnings.append("Total estimasi qty adalah 0 setelah pembulatan stepSize.")

        allocation = AllocationSimulation(
            reference_margin_total_usdt=ref_margin,
            allocation_pct=settings.position_margin_allocation_pct,
            leverage_reference=settings.leverage_reference,
            indicative_margin_usdt=indicative_margin,
            indicative_notional_usdt=indicative_notional,
            simulated_avg_entry=simulated_avg_entry,
            combined_gross_rr=combined_rr,
            combined_rr_status=combined_rr_status,
        )

    return ValidatedCandidate(
        direction=direction,
        symbol=symbol,
        confidence=confidence,
        entry_1=entry_1_eval,
        entry_2=entry_2_eval,
        stop_loss=stop_loss_price,
        take_profits=tuple(tp_prices),
        reasons=tuple(reasons),
        snapshot=snapshot,
        allocation=allocation,
        warnings=tuple(warnings),
    )


def validate_ai_output(
    payload: Any,
    market_data: InitialMarketDataBundle,
    settings: AnalyzerSettings,
    *,
    requested_directions: Sequence[str] = ("long", "short"),
    excluded_symbols: Iterable[str] = (),
) -> ValidatedAnalysisOutput:
    """Validate parsed AI JSON output against schema, filters, ordering, and R:R."""
    if not isinstance(payload, dict):
        raise AnalysisValidationError(
            ["Root output AI harus berupa JSON object dengan key 'long' dan 'short'."]
        )

    actual_keys = set(payload.keys())
    missing_root = sorted(_ROOT_KEYS - actual_keys)
    extra_root = sorted(actual_keys - _ROOT_KEYS)
    root_errors: List[str] = []
    if missing_root:
        root_errors.append(f"Root output kekurangan key: {', '.join(missing_root)}.")
    if extra_root:
        root_errors.append(f"Root output memiliki key tidak dikenal: {', '.join(extra_root)}.")
    if root_errors:
        raise AnalysisValidationError(root_errors)

    requested_set = frozenset(requested_directions)
    excluded_set = frozenset(s.strip() for s in excluded_symbols if isinstance(s, str) and s.strip())
    strongest_map = {item.symbol: item for item in market_data.strongest}
    weakest_map = {item.symbol: item for item in market_data.weakest}

    errors: List[str] = []
    long_candidate: Optional[ValidatedCandidate] = None
    short_candidate: Optional[ValidatedCandidate] = None
    long_null_reason: Optional[str] = None
    short_null_reason: Optional[str] = None

    for direction, group_map in (("long", strongest_map), ("short", weakest_map)):
        raw_val = payload[direction]
        is_requested = direction in requested_set
        has_valid_candidates = any(sym not in excluded_set for sym in group_map)

        if raw_val is None:
            if not is_requested:
                if direction == "long":
                    long_null_reason = "direction_not_requested"
                else:
                    short_null_reason = "direction_not_requested"
            elif not has_valid_candidates:
                if direction == "long":
                    long_null_reason = "empty_valid_group"
                else:
                    short_null_reason = "empty_valid_group"
            else:
                errors.append(
                    f"{direction} tidak boleh null karena kandidat valid tersedia."
                )
            continue

        if not is_requested:
            errors.append(f"{direction} sedang dikunci/tidak diminta sehingga harus null.")
            continue
        if not has_valid_candidates:
            errors.append(f"{direction} harus null karena tidak ada kandidat valid pada grupnya.")
            continue

        validated = _validate_candidate(
            direction=direction,
            raw_candidate=raw_val,
            valid_snapshots=group_map,
            excluded_set=excluded_set,
            settings=settings,
            errors=errors,
        )
        if direction == "long":
            long_candidate = validated
        else:
            short_candidate = validated

    if (
        long_candidate is not None
        and short_candidate is not None
        and long_candidate.symbol == short_candidate.symbol
    ):
        errors.append(
            f"Simbol LONG dan SHORT tidak boleh sama ({long_candidate.symbol})."
        )

    if errors:
        raise AnalysisValidationError(errors)

    return ValidatedAnalysisOutput(
        long_candidate=long_candidate,
        short_candidate=short_candidate,
        long_null_reason=long_null_reason,
        short_null_reason=short_null_reason,
    )

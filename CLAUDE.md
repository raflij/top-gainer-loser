# Working in this repository

Read-only Binance USDⓈ-M perpetual market monitor. Python 3.10+, one pinned
third-party dependency (`requests==2.34.2`), everything else standard library.

## Quality gate

No linter is configured. The gate is:

```
python -m compileall -q main.py analyzer tests
python -m unittest discover -s tests
```

Tests live in `tests/test_main.py` and the `tests/test_analyzer_*.py` family
and must never contact Binance or Telegram. `tests/test_main.py` waits on an
hour boundary in one case, so a full discovery run needs more than the default
command timeout.

## Layout

`main.py` holds the whole program. Every path resolves from `main.BASE_DIR`
through `main.project_path()`, so nothing depends on the current working
directory.

## Conventions

- Exit codes live only in `main.py` as `EXIT_CODE_*` constants. Never write a
  numeric exit code anywhere else.
- Configuration problems raise `main.ConfigurationError`; the caller maps that
  to exit code 2. Validation never prints a secret value.
- Booleans are rejected wherever an integer is expected. Check
  `isinstance(value, bool)` before the `int` check.
- Monetary and threshold values use `decimal.Decimal` parsed from integers or
  strings only. A JSON float is rejected outright.
- Timestamps in `state.json` are always timezone-aware UTC. Use
  `parse_utc_timestamp()` and `format_utc_timestamp()`; never touch the JSON
  document directly.
- The state file is replaced atomically through `tempfile.mkstemp()` in the
  same directory plus `os.replace()`. Write permission on the project
  directory is required, not only on the state file.
- `main.RuntimeStateStore` owns the runtime state. Change it only through
  `store.replace(**changes)`, which writes the file before it updates the
  in-memory copy. `RunContext.state` is a property that reads the store.
- Log through `setup.events` (a `main.MonitorLogger`), never through a raw
  `logging.getLogger(...)` call, so the redaction filter always applies.
- `sanitize_exception()` reduces an exception to its class plus a masked
  message. Never log a `requests` exception directly; a Telegram request URL
  carries the bot token.

## Binance client

Every Binance request goes through `main.BinanceClient.get()`. The client owns
the load usage header (`X-MBX-USED-WEIGHT-<digits><letter>`, never the bare
`X-MBX-USED-WEIGHT`) and the two control states:

- A failure cancels the round. The client keeps the first failure and re-raises
  it for every later request of that round, so nothing is ever repeated. Call
  `client.begin_round()` before the first request of a round.
- HTTP 429 raises `BinanceRateLimited`. A valid `Retry-After` becomes
  `next_fetch_not_before_utc`, measured from the synchronized host UTC clock.
  An absent or invalid header stores nothing.
- HTTP 418 raises `BinanceHalt` after storing the local halt marker. The
  program then exits with code 78 and the marker is cleared only by the owner.

A stored wait is evaluated once per process against the host UTC clock and is
then measured with `time.monotonic()`. The client takes injectable `session`,
`monotonic`, `utc_now`, and `sleep` callables so the tests never touch the
network or the real clock.

## Time and scheduling

The program never reads the wall clock of the computer for a report or a wait.
`main.BinanceTime` holds the `serverTime` of a round and the monotonic moment
at which that answer arrived; `estimate_ms()` adds the monotonic time that
passed since then.

- `main.BinanceResponse.received_monotonic` records when an answer arrived.
  The client fills it, so the estimate of any later round is anchored there.
- `main.parse_server_time()` accepts only a positive integer. A bool, a float,
  a string, zero, a negative number, and a missing value are rejected.
- `main.next_hour_boundary()` returns the first boundary strictly after the
  estimate, so a moment exactly on a boundary belongs to the hour that ended.
- `main.BinanceTimeScheduler` owns the startup read, the boundary wait, and
  the estimate. `synchronize()` retries every `STARTUP_SYNC_RETRY_SECONDS` and
  never retries a halt; a rate limit is left to the stored wait of the client.
- `main.fetch_server_time()` cancels the round when the payload is unusable.
  Call `client.cancel_round(error)` so no later request of that round is sent.
- `main.run_round(context, binance_time)` is the single pipeline seam. It runs
  the catalogue, the market summary, the numeric filters, the freshness check,
  the ranking, the report build, and the delivery, and returns the exit code of
  the round. Both modes call it unchanged. The start and end of the check are
  recorded through `check_started` and `check_finished` events that wrap the
  body of the round.

## Contract catalogue

`main.fetch_eligible_contracts(client, excluded_assets)` reads
`/fapi/v1/exchangeInfo` once per round and returns the monitored contracts.
`main.parse_exchange_info(payload, excluded_assets)` holds the whole filter and
raises `main.ContractListError` for every unusable answer.

- The eligibility is strict: `PERPETUAL`, `TRADING`, `quoteAsset == USDT`,
  `marginAsset == USDT`, and a base asset outside `excluded_assets`. Any other
  contract type, including `TRADIFI_PERPETUAL`, is never monitored.
- The `symbol` is the identity that joins the contract with the market data of
  the same round. An empty or duplicated symbol cancels the round.
- A monitored contract needs exactly one `PRICE_FILTER` with a finite positive
  `tickSize` parsed with `Decimal` from an integer or a string only. The
  `pricePrecision` field of the answer is never a substitute for it.
- A structural problem cancels the round, so call `client.cancel_round(error)`
  before raising, exactly like `main.fetch_server_time()` does.
- `main.EligibleContract` carries `symbol`, `base_asset`, and `tick_size`. The
  display scale of the price is `max(0, -exponent)` of the normalized tick size.
- The market summary is read once per round from `/fapi/v1/ticker/24hr` with
  no symbol parameter. `main.parse_market_snapshot(payload, contracts)` is the
  pure join and `main.fetch_market_snapshot(client, contracts)` adds the
  request. The join is strict: every contract eligible under the same-round
  catalogue needs exactly one record, and a duplicated symbol cancels the round
  even when it belongs to a contract that was not eligible.
- `main.MarketSnapshot` keeps the exchange values unchanged as they arrived.
  The numeric rules of the volume filter belong to the next work item, so no
  parsing happens while the summary is joined.
- `main.REQUEST_WEIGHTS` records the documented weight of every request of a
  round and `main.ROUND_REQUEST_WEIGHT` is their sum. The reviewed reference
  total is 42 weight units.
- The ranking candidates come from `main.select_ranking_candidates()`.
  `main.RankingCandidate` carries the decimal values and the tick size, and
  nothing is rounded there.
- A market value is parsed by `main._parse_decimal_value()`, which returns
  `None` for an unusable value instead of raising. A value that is unusable
  removes only its own contract from the ranking; it never cancels the round.
  Round-level integrity failures cancel the round.
- The threshold comparison is `>=` with a `Decimal` on both sides. A value
  exactly at `min_quote_volume_usdt` is accepted.

## Snapshot freshness

- `main.fetch_market_snapshot()` returns a `main.MarketSnapshotResult`, which
  carries the joined snapshots and the moment the summary answer arrived. The
  moment is what anchors the estimate of the Binance time for the freshness
  check, so the pipeline must not recompute it from the raw server time.
- The freshness check is `main.check_snapshot_freshness(snapshots, candidates,
  estimate_ms, max_age_minutes)`. It only inspects the ranking candidates, so
  a quiet contract with an old close time never cancels a round.
- The estimate is `binance_time.estimate_ms(summary.received_monotonic)`: the
  server time of the round plus the monotonic time that passed since the
  summary arrived. The wall clock of the computer is never read.
- The age of a candidate is `estimate_ms - closeTime`. It must satisfy
  `-CLOCK_SKEW_TOLERANCE_MS <= age_ms <= max_data_age_minutes * 60 * 1000`.
  The tolerance is a code constant; the limit is a setting.
- `openTime` and `closeTime` must be non-negative integer milliseconds with
  `openTime <= closeTime`. Anything else cancels the round with
  `main.FreshnessError`.
- `main.SnapshotFreshness` records the smallest, the largest, and the median
  age of the candidates. The median uses `statistics.median`, so the middle of
  an even number of ages is the mean of the two middle values.

## Ranking

- `main.rank_candidates(candidates)` is a pure function over the candidates of
  the round, so it can be covered without a client, exactly like
  `parse_exchange_info()` and `select_ranking_candidates()`.
- Fewer than `MIN_RANKED_PAIRS` distinct symbols cancel the round with
  `main.RankingError`. The count is over distinct symbols, so a repeated
  symbol never lowers the count.
- The order uses the raw `priceChangePercent` `Decimal`; no rounding happens
  here. Equal changes are ordered by the uppercase symbol and then by the raw
  symbol, so the result never depends on the locale or on the case of the
  symbol as the exchange sent it.
- The strongest group is the first `TOP_N` of the descending order; the
  weakest group is the last `BOTTOM_N` of that same order, re-sorted
  ascending. The two groups therefore never share a symbol.
- `MonitorLogger.ranked_results(group, entries)` names the group, for example
  `strongest` or `weakest`, and records the raw values. The rounding and the
  display scale belong to the report.

## Report

- `main.build_report(ranking, reference_time)` is a pure function over the
  ranking of the round and the reference time, so it can be covered without a
  client. The layout follows the fixed template of PRD section 7.3.
- The header time comes from `binance_time.reference_datetime()`, which is the
  server time of the round cut to the minute. `main.format_report_timestamp()`
  renders it as `DD NamaBulan YYYY | HH:MM UTC` from the fixed
  `main.INDONESIAN_MONTH_NAMES` mapping, never from the operating-system locale.
- The price scale is `max(0, -exponent)` of `Decimal.normalize()` of the tick
  size, so `0.00100000` gives three decimals and `10.00000000`, normalized as
  `1E+1`, gives none. `pricePrecision` is never used.
- The percentage change is rounded to one decimal with `ROUND_HALF_UP` and
  carries an explicit sign. A value that rounds to zero, for example `-0.04`,
  is shown as `0.0%` without a sign.
- The traded value uses `ROUND_HALF_UP` to two decimals with a comma as the
  thousands separator and a period as the decimal separator, independent of
  the locale.
- A message longer than `TELEGRAM_MAX_CHARS` is never truncated and never
  split. `main.build_report()` raises `main.ReportError` with the reason
  `report_too_long` instead, and the round is cancelled.
- `main._quantize()` raises the decimal context precision for the single
  operation, because the default context holds only 28 significant digits and
  `Decimal.quantize()` raises `InvalidOperation` beyond that.
- The message text is never written to the log. `MonitorLogger.report_built()`
  records only the length and the reference time.

## Telegram delivery and retry

- The single send of a report goes through `main._send_once()`, which posts only
  `chat_id` and `text` and returns the outcome and a `retry_after`.
  `main.send_telegram_report()` is the thin wrapper that returns just the
  outcome. The retry loop around it is `main.deliver_telegram_report()`.
- A retry is made only after `DELIVERY_NOT_SENT` (proven untransmitted) or
  `DELIVERY_REJECTED_RETRYABLE`. `DELIVERY_REJECTED_PERMANENT`,
  `DELIVERY_UNCONFIRMED`, and `DELIVERY_DELIVERED` are never retried.
- The wait before a retry is the configured `retry_delays_seconds` for that
  attempt, or the Telegram `retry_after` when one was given. A `retry_after` is
  never shortened to a configured delay. The total number of attempts never
  exceeds `max_retries + 1`.
- The waits are measured with the injectable monotonic counter, never the wall
  clock. If a required wait would end after the next UTC hour boundary of the
  Binance estimate, no wait and no retry happen; the delivery is recorded as
  failed with the reason `retry_window_exceeded` (outcome `main.DELIVERY_FAILED`)
  so a stale report is never sent into the next hour.
- `main.RunContext` carries an optional `telegram_session` (default `None`).
  `run_round()` passes it to the delivery, so a test that reaches a report
  injects a stand-in session and never contacts the real Telegram.

## Startup order

`main.start()` holds the fixed sequence: version guard, settings, secrets,
state, the 418 marker check, the instance lock, then the run. No Binance
request may precede the marker check. `main.main()` wraps it with the signal
handling and the lock release.

The round pipeline plugs in through the `Runner` seam that `main.main()`
accepts. `run_once()` and `run_routine()` read the official server time and
then call the shared pipeline `run_round(context, binance_time)`. The
one-shot mode exits 0 only when delivery is confirmed and 1 for any
cancelled round, failed delivery, or unconfirmed outcome. The routine loop
continues after a cancelled round and waits out an active persisted 429
wait before resuming at the first UTC hour boundary not earlier than the
deadline.

## AI analyzer

`analyzer/` is a second program: it reads the monitor report that the user
forwards to the Telegram bot, analyzes it, and replies with a signal. It is
read-only, uses public market data only, and never places an order.

- `analyzer/report_builder.py` renders the plain-text Telegram message. The
  layout is icon-led: every semantic role has one `_ICON_*` constant, so the
  whole visual vocabulary changes in one place. The report stays plain text
  with no `parse_mode`, stays at or below `TELEGRAM_MAX_CHARS` per message, and
  keeps the deterministic two-message split at the SHORT candidate boundary.
- The times in the analyzer report are WIB. `format_wib_date()`,
  `format_wib_time()`, and `format_wib_datetime()` read the fixed
  `main.INDONESIAN_MONTH_NAMES` mapping, never the operating-system locale.
- `analyzer/telegram_receiver.py` owns the Telegram side. `send_reply()` posts
  a message without touching the state, and `deliver_reply()` is the only path
  that owns a terminal transition of the `RECEIVED -> PROCESSING -> SENT |
  FAILED | DELIVERY_UNKNOWN` machine.
- The progress notice and the typing indicator are courtesies. Neither owns a
  state transition, and every failure of either is swallowed. The indicator
  stops before the report is delivered, so no typing action lands after the
  answer.
- `analyzer/settings.py` holds `ai_effort` (`low`, `medium`, `high`, `xhigh`,
  `max`, or `null`) and `ai_thinking_adaptive`. The client sends them as
  `output_config.effort` and `thinking: {type: "adaptive"}`.
- The free-text `reason` strings quote the payload numbers verbatim. The
  system prompt forbids the comma-as-decimal-separator rewrite that turned
  `-27.867` into `-27,867%`, so a percentage in a reason always keeps the dot
  of `price_change_percent_24h`.
- The analyzer prompt carries the whole market snapshot, so the answer budget
  must also cover the reasoning tokens of the adaptive mode. `ai_max_tokens`
  defaults to 8192; a 4096 budget truncates the answer at the `high` effort
  level and the round fails with `ai_max_tokens_truncated`.

## Testing tips

- To prove "no request was made", use `RecordedHttpCalls` in
  `tests/test_main.py`. It patches `requests.get`, `requests.request`, and
  `requests.Session.request`, so the proof holds for any client implementation.
- The Binance client tests use `FakeSession` and `FakeResponse` in
  `tests/test_main.py` plus an injected clock, so they never reach Binance.
- On Windows, `msvcrt.locking` locks from the current file position, so
  `os.lseek` must reset it before every call. The locked byte cannot be read
  while the lock is held.
- `signal.raise_signal()` reaches a Python handler on Windows, so a clean
  shutdown can be triggered in-process.

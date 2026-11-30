# PRD: Binance Futures Market Monitor

## Introduction

A Python program that runs on both Windows and Ubuntu. Each hour it fetches Binance
USDT-M futures market data, picks the five contracts with the largest 24-hour price
change and the five with the smallest, then sends one text report to Telegram.

The program is read-only. It does not trade, hold funds, check balances, or open
positions. It only watches the market and reports it.

## Goals

- Send one hourly report to Telegram with 10 ranked contracts (5 strongest, 5 weakest by 24-hour price change)
- Run unattended on both Windows and Ubuntu, restarting automatically after a reboot
- Make exactly 3 Binance API calls per cycle (time, exchangeInfo, 24hr ticker) — 42 total request weight
- Never send a report from incomplete or stale data (older than 5 minutes)
- Keep secrets (Telegram bot token, chat ID) out of source code and logs
- Keep logs bounded to a maximum of 7 files (1 active + 6 daily archives)
- Never run two copies of the checker at the same time

## Non-Goals

- No trading, buying, selling, or opening/closing positions
- No balance or account checks
- No fund management
- No price-direction prediction
- No full market history storage
- No web UI or app interface
- No special database (no SQLite, no Postgres)
- No catching up on missed hourly reports after downtime

## User Stories

### US-001: Fetch the official Binance server time
**Description:** As an operator, I want the program to use Binance's official server time (UTC) as the time reference, so that the report timestamp is never affected by the computer's local timezone.

**Acceptance Criteria:**
- [ ] The program calls `GET /fapi/v1/time` before each check
- [ ] All report timestamps and log entries use UTC
- [ ] If the time call fails, the check is aborted and no timestamp is fabricated locally
- [ ] The next scheduled run is calculated from the UTC hour boundary
- [ ] Changing the computer's timezone does not change the timestamp in the report

### US-002: Fetch the futures contract list
**Description:** As an operator, I want the program to fetch the full futures contract list each cycle, so that only currently-trading, perpetual, USDT-quoted contracts enter the ranking.

**Acceptance Criteria:**
- [ ] The program calls `GET /fapi/v1/exchangeInfo` each cycle
- [ ] Only contracts where `contractType == "PERPETUAL"` are considered
- [ ] Only contracts where `status == "TRADING"` are considered
- [ ] Only contracts where `quoteAsset == "USDT"` and `marginAsset == "USDT"` are considered
- [ ] Contracts whose base asset appears in the owner-maintained exclusion list are rejected
- [ ] If the contract list is empty or unreadable, the check is aborted

### US-003: Fetch all 24-hour market data in one call
**Description:** As an operator, I want the program to fetch the 24-hour summary for every pair in a single API call, so that no per-pair calls are made and request weight stays at 42 per cycle.

**Acceptance Criteria:**
- [ ] The program calls `GET /fapi/v1/ticker/24hr` with no symbol filter
- [ ] No per-pair API calls are made to fetch prices
- [ ] `lastPrice`, `priceChangePercent`, `quoteVolume`, and `closeTime` are read from this call
- [ ] Total request weight per cycle is exactly 42 (1 + 1 + 40)
- [ ] If the ticker data is incomplete for any contract in the ranking, the check is aborted

### US-004: Filter contracts by trading volume
**Description:** As an operator, I want only contracts with at least 20,000,000 USDT of 24-hour trading volume to enter the ranking, so that illiquid pairs do not distort the results.

**Acceptance Criteria:**
- [ ] `quoteVolume` is read as a decimal/float and compared against 20,000,000
- [ ] Pairs with `quoteVolume < 20,000,000` are excluded from the ranking
- [ ] Pairs with `quoteVolume == 0`, null, or unreadable are excluded
- [ ] The 20M threshold is configurable in `settings.json`

### US-005: Validate data freshness
**Description:** As an operator, I want the program to reject any market data older than 5 minutes, so that the report never shows stale prices.

**Acceptance Criteria:**
- [ ] The program calculates `server_time - closeTime` for the ticker data
- [ ] If the difference exceeds 5 minutes, the check is aborted and logged
- [ ] The 5-minute limit is configurable in `settings.json`
- [ ] The freshness check uses the official Binance server time, not the local clock

### US-006: Validate data completeness
**Description:** As an operator, I want the program to abort the report if any required field is missing, so that a partial report is never sent.

**Acceptance Criteria:**
- [ ] `lastPrice`, `priceChangePercent`, `quoteVolume`, and `closeTime` must all be present for every ranked contract
- [ ] `lastPrice` must be greater than 0
- [ ] `priceChangePercent` must be parseable as a number
- [ ] If any field is missing or invalid for a candidate contract, that contract is excluded; if fewer than 10 valid contracts remain, the entire report is aborted
- [ ] The abort reason is written to the log

### US-007: Rank the 10 contracts
**Description:** As an operator, I want the five strongest and five weakest contracts by 24-hour price change, sorted correctly, so that the report is consistent and reproducible.

**Acceptance Criteria:**
- [ ] Ranking uses the raw `priceChangePercent` value before any display rounding
- [ ] The 5 highest values form the "strongest" group; the 5 lowest form the "weakest" group
- [ ] Ties are broken alphabetically by pair name
- [ ] No pair appears more than once in either group
- [ ] At least 10 distinct eligible pairs must exist before ranking proceeds
- [ ] Each ranked pair shows: pair name, price change %, last price, and 24-hour volume in USDT

### US-008: Format and send the Telegram report
**Description:** As an operator, I want the program to send one formatted text message to Telegram, so that I receive the report in my Telegram chat.

**Acceptance Criteria:**
- [ ] The report is a plain text message that fits within 4,096 characters after Telegram's formatting processing
- [ ] The message follows the fixed format defined in §6 of the spec
- [ ] The report is only sent after all validation checks have passed
- [ ] Success is recorded only after Telegram returns a positive response
- [ ] If Telegram returns `retry_after`, the program waits that number of seconds before retrying
- [ ] If the send result is unknown (timeout after send), the program does NOT immediately resend — it marks the send as unconfirmed

### US-009: Handle transient network and Telegram failures
**Description:** As an operator, I want the program to retry transient failures with a bounded retry count, so that a temporary blip does not permanently lose an hourly report.

**Acceptance Criteria:**
- [ ] Internet disconnection: up to 3 retries with progressive backoff
- [ ] Telegram outage: up to 3 retries with progressive backoff
- [ ] Telegram rate limit (`retry_after`): wait the specified seconds, then retry
- [ ] Invalid bot token: stop sending, log the error, do not retry
- [ ] Invalid chat/destination: stop sending, log the error, do not retry
- [ ] The 3-retry limit is configurable in `settings.json`

### US-010: Handle Binance rate-limit and block responses
**Description:** As an operator, I want the program to stop making requests when Binance returns 429 or 418, so that the program does not get its IP blocked permanently.

**Acceptance Criteria:**
- [ ] On HTTP 429: stop further Binance calls for this cycle, log the event
- [ ] On HTTP 418: stop the program entirely (IP is blocked), log the event, do not auto-restart
- [ ] The systemd service and Windows Task Scheduler are configured not to auto-restart the program after a 418 block
- [ ] The program does NOT assume Binance provides a `retry_after` header — it stops and waits

### US-011: Apply per-request timeout
**Description:** As an operator, I want every HTTP request to have a 15-second timeout, so that the program never hangs indefinitely on a dead connection.

**Acceptance Criteria:**
- [ ] Every Binance and Telegram HTTP request uses a 15-second timeout
- [ ] A timeout is treated as a transient failure and enters the retry logic
- [ ] The 15-second value is configurable in `settings.json`

### US-012: Run in scheduled loops without overlap
**Description:** As an operator, I want the program to wait until the next UTC hour boundary and never run two checks simultaneously, so that reports are sent exactly once per hour.

**Acceptance Criteria:**
- [ ] In "scheduled" mode, the program calculates seconds until the next UTC hour boundary and sleeps
- [ ] The sleep is monotonic — unaffected by the computer's clock changing
- [ ] If the computer was off and missed an hour, the program does NOT send a backfill report
- [ ] A file lock or process guard prevents a second instance from running a check while the first is active
- [ ] Windows Task Scheduler uses `MultipleInstancesPolicy = IgnoreNew`
- [ ] Ubuntu systemd service does not restart into a second concurrent instance

### US-013: Support one-shot and scheduled execution modes
**Description:** As an operator, I want two run modes — one-shot (run once, then exit) and scheduled (loop hourly) — so that the same binary can be used for testing and for production.

**Acceptance Criteria:**
- [ ] `python main.py --once` runs one check and exits
- [ ] `python main.py` (no flag) enters the scheduled loop
- [ ] The OS scheduler (Task Scheduler or systemd) calls the one-shot mode on its own timer, OR the scheduled loop runs under a process guard — only one scheduling mechanism is used per installation
- [ ] Both modes use the same check logic

### US-014: Auto-restart after computer reboot
**Description:** As an operator, I want the program to resume automatically after the computer reboots, so that monitoring continues without manual intervention.

**Acceptance Criteria:**
- [ ] Windows: a Task Scheduler task is registered to start the program at boot/logon
- [ ] Ubuntu: a systemd service is registered with `Restart=on-failure` and a `RestartSec` delay
- [ ] After a reboot, the next scheduled check runs at the next UTC hour boundary
- [ ] The OS-level guard prevents concurrent instances

### US-015: Write activity logs with rotation
**Description:** As an operator, I want the program to log all check events to a rotating file, so that I can audit what happened without unbounded disk usage.

**Acceptance Criteria:**
- [ ] Logs are written in UTC
- [ ] The active log file rotates daily using Python's `TimedRotatingFileHandler`
- [ ] Maximum 6 backup files are kept (7 files total including the active one)
- [ ] Log entries record: check start time, check end time, number of contracts checked, number that passed filtering, the 10 ranked results, send success/failure, abort reason, Binance fetch timestamps, and any exceptions
- [ ] The Telegram bot token and chat ID never appear in any log line

### US-016: Manage secrets separately from settings
**Description:** As an operator, I want the Telegram bot token and chat destination stored in a separate secrets file with restricted file permissions, so that they are not exposed in version control or shared project files.

**Acceptance Criteria:**
- [ ] `secrets.json` contains the Telegram bot token and chat ID
- [ ] `secrets.json` is NOT included in `requirements.txt` or any distributable project file
- [ ] On Ubuntu: `chmod 600 secrets.json` (owner read/write only)
- [ ] On Windows: the ACL on `secrets.json` is restricted to the owning user
- [ ] The bot token is never logged, printed, or written to any log file
- [ ] If the token is suspected compromised, the owner rotates it in `secrets.json`

## Functional Requirements

- **FR-1:** The program must call `GET /fapi/v1/time` at the start of every check and use the returned UTC millisecond timestamp as the time reference for the entire cycle.
- **FR-2:** The program must call `GET /fapi/v1/exchangeInfo` to obtain the full contract list on every cycle.
- **FR-3:** The program must call `GET /fapi/v1/ticker/24hr` with no symbol filter to obtain 24-hour summaries for all pairs in one call.
- **FR-4:** Total request weight per normal cycle must be 42 (time=1, exchangeInfo=1, ticker/24hr=40).
- **FR-5:** Only contracts with `contractType=PERPETUAL`, `status=TRADING`, `quoteAsset=USDT`, and `marginAsset=USDT` may enter the ranking.
- **FR-6:** Contracts whose base asset is in the owner-maintained exclusion list (`excluded_assets` in `settings.json`) must be rejected.
- **FR-7:** The exclusion list must be explicitly maintained by the owner; an empty or unreviewed list does not satisfy the filtering requirement.
- **FR-8:** Only contracts with `quoteVolume >= 20,000,000` USDT may enter the ranking.
- **FR-9:** `lastPrice` must be present and greater than 0 for every ranked contract.
- **FR-10:** `priceChangePercent` must be parseable as a number for every ranked contract.
- **FR-11:** `quoteVolume` must not be null, negative, or unreadable for every ranked contract.
- **FR-12:** Market data must not be older than 5 minutes (based on `closeTime` vs. Binance server time).
- **FR-13:** Each pair may appear at most once across both ranking groups.
- **FR-14:** At least 10 distinct eligible pairs must pass all filters before the report is generated; if fewer, the report is aborted and the reason is logged.
- **FR-15:** Ranking uses raw (unrounded) `priceChangePercent`. Ties are broken alphabetically by pair name.
- **FR-16:** The report must display, for each of the 10 ranked contracts: pair name, price change % (formatted with one decimal, e.g. `+18.4%`), last price (formatted to 2 significant decimals), and 24-hour volume in USDT (formatted, e.g. `142 million USDT`).
- **FR-17:** The report must follow the fixed format specified in §6 of the original spec, including the disclaimer that ranking is not a price-direction prediction.
- **FR-18:** The report must not exceed 4,096 characters after Telegram formatting.
- **FR-19:** The report must only be sent after all validation checks have passed.
- **FR-20:** On Telegram transient failure (network, outage): up to 3 retries with progressive backoff.
- **FR-21:** On Telegram rate limit: wait `retry_after` seconds, then retry.
- **FR-22:** On invalid bot token or invalid chat ID: stop sending, log the error, do not retry.
- **FR-23:** If a send timeout occurs and the result is unknown: do NOT resend; mark as unconfirmed.
- **FR-24:** On Binance HTTP 429: stop all Binance calls for this cycle, log the event.
- **FR-25:** On Binance HTTP 418: stop the program entirely, log the event. The OS process supervisor must not auto-restart the program after a 418.
- **FR-26:** Every HTTP request (Binance and Telegram) must use a 15-second timeout.
- **FR-27:** In scheduled mode, the program sleeps until the next UTC hour boundary using a monotonic clock.
- **FR-28:** Missed hourly checks (due to downtime) are not backfilled.
- **FR-29:** A process guard (file lock or OS-level task configuration) must prevent two concurrent instances of the check.
- **FR-30:** Windows Task Scheduler must use `MultipleInstancesPolicy = IgnoreNew`.
- **FR-31:** Ubuntu systemd service must use `Restart=on-failure` with a `RestartSec` delay, and must not restart into a concurrent instance.
- **FR-32:** The program supports two modes: `--once` (run one check, exit) and default (scheduled loop).
- **FR-33:** Logs must be written in UTC to a daily-rotating file, maximum 6 backup files (7 total).
- **FR-34:** Log entries must record: check start/end time, contracts checked, contracts passing filters, the 10 ranked results, send status, abort reason, Binance fetch timestamps, and exceptions.
- **FR-35:** The Telegram bot token and chat ID must never appear in any log line.
- **FR-36:** `secrets.json` must be excluded from any distributable project package.
- **FR-37:** On Ubuntu, `secrets.json` must have permissions `600`.
- **FR-38:** All file paths in the program must use Python's `pathlib.Path` or `os.path` for cross-platform compatibility.
- **FR-39:** The program must use exactly one third-party HTTP library for both Binance and Telegram calls.
- **FR-40:** All third-party dependency versions must be pinned in `requirements.txt` with exact versions tested before deployment.

## Project Structure

```
binance-market-monitor/
├── main.py            # All check, filter, rank, and send logic
├── settings.json      # Schedule, thresholds, exclusion list, timeouts
├── secrets.json       # Telegram bot token, chat ID (NOT in version control)
├── requirements.txt   # Pinned dependency versions
└── logs/              # Rotating log files
```

## Configuration Reference

### `settings.json`
| Key | Default | Description |
|---|---|---|
| `check_interval_minutes` | `60` | Minutes between checks (scheduled mode) |
| `time_reference` | `"utc"` | Time reference for all timestamps |
| `top_n` | `5` | Number of strongest contracts to report |
| `bottom_n` | `5` | Number of weakest contracts to report |
| `min_quote_volume_usdt` | `20000000` | Minimum 24h volume in USDT to enter ranking |
| `request_timeout_seconds` | `15` | Timeout for every HTTP request |
| `max_retries` | `3` | Maximum retries for transient failures |
| `max_data_age_minutes` | `5` | Maximum age of market data before abort |
| `log_retention_files` | `7` | Maximum log files to keep (1 active + 6 archives) |
| `excluded_assets` | `[]` | List of base assets to exclude (owner-maintained) |
| `telegram_chat_id_source` | `"secrets"` | Where to read the chat ID |

### `secrets.json`
| Key | Description |
|---|---|
| `telegram_bot_token` | Bot API token for sending |
| `telegram_chat_id` | Destination chat ID |

## Design Considerations

- **No UI.** The program is a text-based CLI with no interactive interface.
- **Single binary.** One `main.py` file contains all logic. No package structure, no modules split across files.
- **No database.** All state is in-memory per cycle; only logs and the two JSON files persist.
- **Cross-platform.** The same `main.py` runs on Windows and Ubuntu. Use `pathlib` for all file paths. No OS-specific code in the main check logic.

## Technical Considerations

- **Binance API endpoints used (all public, no auth required):**
  - `GET https://fapi.binance.com/fapi/v1/time` — weight 1
  - `GET https://fapi.binance.com/fapi/v1/exchangeInfo` — weight 1
  - `GET https://fapi.binance.com/fapi/v1/ticker/24hr` (no symbol) — weight 40
- **Telegram API:**
  - `POST https://api.telegram.org/bot<TOKEN>/sendMessage` — plain text
  - Message limit: 4,096 characters
  - Rate limit response includes `retry_after` (seconds)
- **HTTP client:** One third-party library (e.g., `requests`) for all outbound HTTP. Pinned in `requirements.txt`.
- **Logging:** Python `logging` with `TimedRotatingFileHandler` (`when='midnight'`, `backupCount=6`, `utc=True`).
- **Time handling:** Python `datetime` with `timezone.utc` for all timestamps. Use `time.monotonic()` or `asyncio` equivalent for sleep durations to avoid clock-change issues.
- **Process guard:** Use a file lock (e.g., `msvcrt.locking` on Windows, `fcntl.flock` on Linux) OR rely solely on the OS scheduler's `MultipleInstancesPolicy`/`Restart` policy. Only one mechanism per installation.
- **418 handling:** On receiving HTTP 418 from Binance, the program must exit with a non-zero code AND the OS supervisor must be configured to NOT restart it (or to restart only after a long backoff, e.g. 1 hour, to allow the IP block to lift).

## Windows Deployment

1. Create a Task Scheduler task that runs `python main.py --once` every 60 minutes at UTC hour boundaries (use a trigger aligned to 00:00 UTC; the program itself sleeps to the next boundary in scheduled mode).
2. Set `MultipleInstancesPolicy = IgnoreNew` in the task's settings.
3. Alternatively, run `python main.py` (scheduled mode) under Task Scheduler with a single trigger at boot/logon, and let the program's internal loop handle the hourly cadence.
4. Ensure the task does NOT restart the program after a 418 block — either configure the task to "Stop the task if it runs longer than X" or use a wrapper script that checks the exit code.

## Ubuntu Deployment

1. Create a systemd service file:
   ```ini
   [Unit]
   Description=Binance Futures Market Monitor
   After=network-online.target
   Wants=network-online.target

   [Service]
   WorkingDirectory=/path/to/binance-market-monitor
   ExecStart=/usr/bin/python3 main.py
   Restart=on-failure
   RestartSec=300
   # Do NOT restart on 418 block: use a wrapper or check exit code

   [Install]
   WantedBy=multi-user.target
   ```
2. Set `secrets.json` permissions: `chmod 600 secrets.json`
3. Enable the service: `systemctl enable binance-market-monitor`

## Success Metrics

- A report is received in Telegram within 5 minutes of every UTC hour boundary (assuming network and Binance are available)
- No duplicate reports are sent in a single hour
- The program's exit code after a 418 block is non-zero, and the OS supervisor does NOT immediately restart it
- Log files never exceed 7 in count
- The Telegram bot token appears in no log file, no source file, and no distributed package
- The program runs identically on Windows and Ubuntu with no code changes

## Open Questions

1. **418 recovery:** After a 418 block, should the program auto-retry after a fixed backoff (e.g. 1 hour), or must the operator manually restart it? The spec says "do not auto-restart during the block" — does that mean the systemd `Restart=on-failure` is suppressed for 418 specifically, or does the operator intervene?
2. **Exclusion list scope:** Should the `excluded_assets` list include stablecoins (USDC, DAI, etc.) by default, or is it left entirely to the owner to populate? The spec says the list is owner-maintained and an empty list is insufficient — what is the minimum required content?
3. **Volume threshold granularity:** Is the 20M USDT threshold a hard minimum (strictly greater than or equal to 20,000,000), or is it "at least" (>=)? The spec says "minimal 20.000.000 USDT" which reads as >=.
4. **Retry backoff curve:** For the 3-retry logic, what backoff schedule is intended? Fixed 5s/10s/15s? Exponential? The spec says "progressive" but does not specify the curve.
5. **Report time label:** The report header shows "Waktu UTC: 01 Desember 2026 | 00:00". Should the date format be fixed to Indonesian month names, or use ISO 8601? The spec example uses Indonesian.
6. **One-shot vs. scheduled in OS scheduling:** The spec says "only one scheduling mechanism per installation." Should the deployment docs explicitly forbid running both a Task Scheduler trigger AND the internal loop simultaneously?

## Reference Sources

| Source | Used For |
|---|---|
| Binance USDⓈ-M Futures API docs | `/fapi/v1/time`, `/fapi/v1/exchangeInfo`, `/fapi/v1/ticker/24hr` field definitions, request weight values, 429/418 semantics |
| Telegram Bot API docs | `sendMessage` endpoint, 4,096-char limit, `retry_after` field, success response format |
| Python `datetime` / `logging` docs | UTC handling, `TimedRotatingFileHandler` rotation |
| OWASP Secrets Management Cheat Sheet | File permission guidance for `secrets.json` |
| Microsoft Task Scheduler docs | `MultipleInstancesPolicy`, boot/logon triggers |
| systemd docs | `Restart=on-failure`, `RestartSec` |

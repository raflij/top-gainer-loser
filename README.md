# Binance Futures Market Monitor

A text-based monitoring program for Binance USDⓈ-M USDT-margined perpetual
contracts. Once per UTC hour it reads the official Binance market summary,
ranks the five strongest and the five weakest 24-hour percentage movers, and
publishes one plain-text report to a Telegram destination.

The program is strictly read-only. It uses only public market-data endpoints,
holds no Binance account credentials, performs no trading, and stores no market
data.

## How a monitoring round works

Each round uses exactly three Binance requests:

| Purpose | Endpoint | Request weight |
| --- | --- | --- |
| Official server time | `/fapi/v1/time` | 1 |
| Contract catalogue | `/fapi/v1/exchangeInfo` | 1 |
| Full 24-hour summary | `/fapi/v1/ticker/24hr` | 40 |

The reviewed reference total is 42 weight units per round.

Only perpetual contracts that are trading, quoted in USDT, margined in USDT,
and not covered by the owner's exclusion list can reach the ranking. A pair
must also trade at least the configured minimum 24-hour quote volume and carry
a market summary that is not older than the configured freshness limit.

The report states that the ranking describes the last 24 hours of price change
and is not a prediction of future price direction.

## Files

| File | Purpose |
| --- | --- |
| `main.py` | The single program: checks, filtering, ranking, reporting, and scheduling. |
| `settings.json` | Program settings. Holds no secrets. |
| `secrets.example.json` | Example Telegram keys and delivery destination. Contains placeholders only. |
| `state.example.json` | Example structure of the Binance restriction state. Contains initial values only. |
| `requirements.txt` | The single pinned third-party HTTP client. Everything else uses the Python standard library. |
| `.gitignore` | Keeps runtime secrets, state, logs, and the instance lock out of version control. |
| `deploy/` | Service definitions for Windows Task Scheduler and Ubuntu systemd. |
| `tests/` | Tests that use only the Python standard library test facilities. |

Four items exist only on a running installation and are never distributed or
committed: the Telegram secrets file, the runtime state file, the activity log
folder, and the single-instance lock file. On a fresh installation the owner
creates the first two by copying the example files and then fills in the real
values:

| Runtime file | Created from | Owner action |
| --- | --- | --- |
| `secrets.json` | `secrets.example.json` | Replace both placeholders with the real Telegram token and delivery destination. |
| `state.json` | `state.example.json` | Copy once. The program rejects a missing or invalid state file rather than recreating it. |

The service account needs write permission on the project folder itself, not
only on the state file, because the state file is replaced atomically through a
temporary file created in the same folder, and because the single-instance lock
file and the activity log folder are created there too.

## Configuration reference

`settings.json` holds the settings below. Every key is required; an invalid,
incomplete, or empty file stops the program before any Binance request.

| Setting | Initial value | Meaning |
| --- | --- | --- |
| `check_interval_minutes` | `60` | Checks run on every UTC hour boundary. |
| `time_reference` | `"utc"` | The fixed time reference. |
| `min_quote_volume_usdt` | `20000000` | Minimum 24-hour traded value. |
| `request_timeout_seconds` | `15` | Wait limit applied to every outbound request. |
| `max_retries` | `3` | Maximum Telegram retries after the first attempt. |
| `retry_delays_seconds` | `[5, 10, 20]` | Waits between Telegram retries. |
| `max_data_age_minutes` | `5` | Freshness limit for the market summary. |
| `log_retention_files` | `7` | One active log file plus six archives. |
| `excluded_assets` | empty list | Base assets excluded from the ranking. |

### The runtime state file

`state.json` carries the control state that has to survive a restart and holds
no market data:

| Field | Meaning |
| --- | --- |
| `binance_418_halt` | Local stop flag set when Binance answers with HTTP 418. |
| `next_fetch_not_before_utc` | Earliest moment a further Binance request may be sent, taken from a HTTP 429 answer. |
| `blocked_at_utc` | Moment the HTTP 418 answer was received. |
| `blocked_until_utc` | Estimated end of the Binance block, when the answer carried a valid `Retry-After`. |
| `manual_recovery_note` | Record of the recovery action approved by the owner. |

Every change to that file is written atomically: a temporary file in the same
folder is flushed and then moved over the state file, so an interrupted write
never leaves half a document behind and an invalid state never overwrites the
previous valid one. A missing, unreadable, or invalid state file stops the
program with exit code 2 before any Binance request; the program never
recreates the state on its own.

Some values are deliberately not configurable: the number of strongest and
weakest contracts, the minimum number of ranked pairs, the maximum Telegram
message length, the forward clock tolerance, and the startup resynchronisation
interval are fixed program constants.

### The Binance request client

Every Binance request goes through one helper. It applies
`request_timeout_seconds` as the single HTTP timeout, which bounds the wait for
the connection and for the answer. It is not a guarantee for the total wall
clock time of the whole exchange, and no request is repeated or refetched
automatically. A status other than success, HTTP 429, and HTTP 418 — for
example a 403 from the web application firewall, a 408, or a server error — is
a request failure: the round is cancelled, the reason is logged in a sanitized
form, and nothing is fetched again.

Binance reports the current load through a header whose name always carries the
interval, for example `X-MBX-USED-WEIGHT-1M`. The name and the value of the
header that Binance actually sent are written to the log when one is present.
A header named only `X-MBX-USED-WEIGHT` is never expected and never read. A
missing header never invalidates otherwise valid data.

Two Binance answers stop the program in a controlled way:

* **HTTP 429** cancels the round and no further Binance request of that round
  is sent. When the answer carries a valid `Retry-After` number of seconds,
  that number becomes `next_fetch_not_before_utc` in the state file, measured
  from the synchronized UTC clock of the host at the moment the answer was
  received. An absent or invalid header stores nothing, so no delay is
  invented. While a stored wait is active no request is sent at all. The
  stored deadline is evaluated once per process and the remaining wait is then
  measured with a monotonic counter, so a change of the host clock cannot
  shorten or extend it. The wait survives a restart, and once it has elapsed
  the stored value returns to null before the next request.
* **HTTP 418** stores the local halt marker together with the moment the
  answer was received and, when a valid `Retry-After` was present, the
  estimated end of the block. The program then stops with exit code 78. The
  marker stays active after that estimated end and is cleared only by the
  owner, after reviewing the cause.

The stored deadlines are computed from the synchronized UTC clock of the host.
The report timestamps and the hourly schedule use the official Binance server
time instead, so the two never depend on each other.

### The official time and the hourly schedule

The program never reads the clock of the computer for a report or for a wait.
It reads the official Binance time and keeps its own estimate of it.

The time answer must hold `serverTime` as a positive whole number of
milliseconds. An empty value, a decimal, a text, a zero, a negative number, and
a missing value are all rejected, and the round is cancelled. There is no
fallback to the local clock.

The estimate of the current Binance time is the server time of the round plus
the monotonic time that passed since that answer arrived. The monotonic counter
never moves backwards, so a change of the time zone or of the clock of the
computer can neither move a report nor shorten or extend a wait.

The next target is the first UTC hour boundary that lies strictly after the
current estimate. A moment that sits exactly on a boundary belongs to the hour
that just ended, so the following hour is chosen. After the wait the official
time is read again. When that fresh time is still earlier than the target, the
remainder is waited out and the time is read once more, so a round never starts
before its boundary. A late wake runs exactly one round: a missed boundary is
skipped and never replayed as a catch-up report.

The routine mode reads the official time once at startup to find the first
future boundary. That read sits outside the three counted requests of a round.
When it fails, the failure is logged and the read is repeated every 60 seconds
until it succeeds, so a reboot before the network is ready does not leave the
program idle. A rate limit is not retried early: the stored wait of the client
is honoured first. The single-shot mode reads the official time immediately
before its one round and never waits for a boundary.

The time shown on a report is the server time of the round cut to the minute,
not the boundary that was aimed for, so a manual run and a delay both stay
visible.

### The contract catalogue

Every round reads the contract catalogue from `/fapi/v1/exchangeInfo` once.
Only contracts that are perpetual, are trading, are quoted in USDT, are margined
in USDT, and whose base asset is absent from the exclusion list of the owner are
monitored. The filter is strict on purpose: a contract of any other type,
including `TRADIFI_PERPETUAL`, is never monitored. The monitored set is
recalculated from every answer, so a contract that Binance adds or retires
takes effect on the next round without any change to the program.

The `symbol` of a contract is its identity for the join with the market data of
the same round. An empty or repeated symbol identity cancels the round, as does
an answer that is empty, malformed, or incomplete.

Every monitored contract must carry exactly one `PRICE_FILTER` with a tick size
that reads as a finite positive decimal. The tick size decides how many decimal
places the price is shown with. The price precision field of the answer is never
used as a substitute for it. A missing, repeated, malformed, zero, or negative
tick size cancels the round.

### The market summary

Every round reads the whole market with one request to
`/fapi/v1/ticker/24hr`, sent without a symbol parameter. Binance answers with
one list of ticker records for every pair of the market, so no contract is
fetched on its own and no per-symbol request is ever made. The request weight
of that one request is 40, which is why the round total is 42 weight units.

The answer has to be that list of objects. An answer that is not a list, an
empty list, and a record that is not an object all cancel the round.

The list is indexed by the `symbol` field. Every contract that was eligible
under the catalogue of the same round needs exactly one record, so a missing
expected symbol cancels the round and no partial market is ever ranked. A
repeated symbol cancels the round as well, even when the repeated record
belongs to a contract that was not eligible.

Records of contracts that are not eligible under the catalogue of the same
round are ignored after the duplicate check. Nothing is ever taken from a
previous round: the answer of the current round is the only source.

The records carry the `symbol`, the `lastPrice`, the `priceChangePercent`,
the `quoteVolume`, the `openTime`, and the `closeTime` of every eligible
contract. The values are kept exactly as the exchange sent them, because the
numeric rules belong to the validity step that follows.

### The numeric filters and the ranking candidates

Every market record is turned into a decimal before it is compared. Only a
whole number or a text is accepted, exactly like the tick size of the
catalogue. A boolean, a floating point number, an empty text, a malformed
text, and a non-finite value such as NaN or Infinity are never usable, so no
floating point arithmetic ever touches a traded value, a price, or a change.

A contract becomes a ranking candidate when all of the following hold:

* Its 24-hour quote volume is readable and greater than zero.
* Its quote volume is at least the configured `min_quote_volume_usdt`. A value
  exactly at the threshold is accepted.
* Its last price is readable and greater than zero.
* Its price change is readable. A change of zero and a negative change are
  both normal values and are kept.

A contract whose own numbers are unusable leaves the ranking, and only that
contract. The round itself stays consistent, so a single unreadable record
never cancels a whole check. The number of contracts that remain and the
number that were removed are both written to the log.

### The freshness of the market summary

The ranking candidates are checked against the freshness limit before they
can be ranked. The age of a candidate is the estimated Binance time of the
round minus the close time of its market record. The estimate is the official
server time of the round plus the monotonic time that passed until the market
summary answer arrived, so the wall clock of the computer is never read.

A candidate is accepted only when all of the following hold:

* Its open time and its close time are whole millisecond numbers that are not
  negative, and the open time is not later than the close time.
* Its age is at most the configured `max_data_age_minutes`, five minutes by
  default.
* Its age is not more than one second in the future. That one second is a
  code constant and not a setting. It exists because the official time is
  read before the market summary, so a valid close time can legitimately be a
  little newer than the server time of the round.

An unusable timestamp on a candidate, an age beyond the limit, and an age
beyond the future tolerance all cancel the whole round, because the freshness
of the data cannot be established safely. A contract that is not a ranking
candidate is never checked, so a quiet contract with an old close time never
cancels a check.

The smallest, the largest, and the median age of the candidates are written
to the log of every round, so the real behaviour of the exchange can be
reviewed during the live smoke test.

This check compares the close time of the market summary with the estimated
Binance time. It is not proof that the last trade of every contract happened
within the last five minutes.

### The ranking of the ten contracts

The ranking is built from the candidates of the round only. The order uses the
raw 24 hour percentage change of the exchange, so no rounding happens before
the report is written. Contracts with the same change are ordered by their
symbol, so the same round always produces the same ranking whatever order the
data arrived in.

* The strongest group holds the five highest changes, ordered from the highest
  change to the lowest.
* The weakest group holds the five lowest changes, ordered from the lowest
  change to the highest.
* No contract appears in both groups and no contract appears twice.

At least ten distinct contracts have to survive the filters. Fewer than that
cancels the whole round and the reason is written to the log, so a report is
never built from a partial market.

Both groups describe a relative position inside the filtered 24 hour snapshot
of the round. They are not a prediction of the next price movement.

The traded value is the quote volume of the pair, expressed in USDT because
only pairs that are quoted in USDT are monitored. The number of units of the
underlying coin is never used as a substitute for it.

### The report

A fully successful round produces exactly one plain-text message. It carries
no markup, so Telegram needs no formatting mode, and it never exceeds the
documented Telegram limit of 4,096 characters. A message that would exceed
that limit is not shortened and not split into several messages. The round is
cancelled instead and the reason is written to the log, so no partial report
is ever sent.

The layout is fixed:

```text
LAPORAN PASAR FUTURES BINANCE
01 Desember 2026 | 00:00 UTC

5 TERKUAT
1. SYMBOL | +2.3% | Harga: 64000.120 USDT | Volume 24J: 123,456,789.12 USDT
...

5 TERLEMAH
1. SYMBOL | -3.2% | Harga: 64000.120 USDT | Volume 24J: 123,456,789.12 USDT
...

Catatan: Peringkat menggambarkan perubahan harga 24 jam, bukan prediksi arah harga berikutnya.
```

The time in the second line is the official Binance server time of the round
cut to the minute. The month name comes from a fixed Indonesian mapping, so
the report reads the same on every machine regardless of the language of the
operating system.

The displayed numbers follow fixed rules, so two rounds with the same data
produce the same text:

* The percentage change is rounded to one decimal place with a rounding that
  resolves ties upwards, and it carries an explicit plus or minus sign. A
  change that rounds to zero, for example -0.04, is shown as `0.0%` without a
  sign.
* The last price is shown with the number of decimals of the normalized
  tick size of the contract. A tick size of `0.00100000` gives three decimals
  and a tick size of `10.00000000`, which normalizes to `1E+1`, gives none at
  all. The precision field of the exchange is never used as a substitute for
  the tick size.
* The traded value is shown in USDT with two decimals, a comma as the
  thousands separator, and a period as the decimal separator, independently
  of the language of the operating system.

The report is built from the ranking alone, so it never shows a value that
was not part of the round. The message text itself is not written to the
activity log; only its length and its reference time are.

### The activity log

Every run writes to `logs/market-monitor.log`. The folder is created on first
use. The active file is replaced at midnight UTC, and at most six rotated
archives are kept beside it, so the folder never holds more than seven files.

Each line carries its own timestamp in UTC, followed by the severity, the
logger name, and the event. The log records the start and the end of a check,
the number of contracts that passed the eligibility filter, the number that
passed the numeric filters, the ten ranked contracts, the outcome of every
Telegram delivery attempt, the reason a round was cancelled, the timing and
status of each Binance request with the rate-limit usage header when Binance
sends one, and a sanitized description of every failure.

Secrets never reach the log. The Telegram bot token, any request address of
the shape `bot<digits>:<token>`, and the delivery destination are masked by a
filter that is attached to every handler, including the one that prints to the
screen. The delivery destination is shown only as its last four characters.
Errors raised by the HTTP client are reduced to their class and a masked
message before they are written, because a Telegram request address carries the
bot token. The HTTP client loggers are held at warning level and their debug
records are refused outright, so no request address can be printed.

### The exclusion list is a gate

`excluded_assets` must be a non-empty list of unique, uppercase asset codes.
The shipped file carries an empty list on purpose: the program refuses to run
until the owner reviews the active USDT perpetual contract list and records
the relevant stablecoins. The program checks the shape of the list only. The
review itself is the owner's decision.

## Requirements

* Python 3.10 or newer. Older interpreters are rejected with exit code 2.
* One third-party HTTP client, pinned in `requirements.txt`. No Binance SDK and
  no second HTTP client.

## Exit codes

| Code | Meaning |
| --- | --- |
| 0 | Successful single run or clean shutdown. |
| 1 | General runtime failure. |
| 2 | Invalid settings, secrets, or required state. |
| 78 | Local halt after an HTTP 418 response from Binance. |

## Startup sequence

Every start follows the same fixed order, so a problem is always reported at
the same point:

1. The interpreter version is checked.
2. The settings file is loaded and validated.
3. The secrets file is loaded and validated.
4. The runtime state file is loaded and validated.
5. The stored HTTP 418 marker is checked.
6. The single-instance lock is taken.
7. The selected mode runs.

No Binance request is made before the marker check has finished. When the
marker is active the program stops with exit code 78, leaves the marker
untouched, and makes no request at all, not even a request for the official
server time. Only the owner can clear the marker after review, so a restart
can never slip past a block.

## The single-instance lock

The program keeps one lock file in the project folder. The lock is taken
without waiting: on Linux and macOS the whole file is locked, and on Windows
the first byte of the file is locked. The lock is held for the whole life of
the process and is given up automatically when the process ends, including
when it is stopped by the operator.

Both the single-shot mode and the routine mode use the same lock, so a
manual check can never run beside the routine service. When another process
already holds the lock, the new process runs no check at all and stops with
exit code 1.

The lock file holds no secret. It records the process number of the owner so
that an operator can identify the process that holds it.

## Stopping the program

The routine service is stopped by the operating system, and a manual stop
ends the program cleanly: the lock is given up and the exit code is 0. The
signal that asks for this is handled by the program itself, so the log
records the shutdown.

## Deployment and operations

The program is read-only, stores no database, and needs only one folder on a
running machine plus the two deployment definitions in `deploy/`. The operating
system runs the program when the computer is up; the program owns the hourly
schedule. No second scheduler (a cron entry, an hourly Task Scheduler trigger,
or a second boot task) is created, and `--once` is never run while the routine
service is active, because both share the same single-instance lock.

### Installing on Ubuntu

1. Install Python 3.10 or newer and create a virtual environment:
   `python3 -m venv .venv`, then `pip install -r requirements.txt`.
2. Create the service account, for example
   `sudo useradd --system --no-create-home binance-monitor`.
3. Copy the program into a fixed folder and populate `settings.json`, including
   the owner-reviewed `excluded_assets`.
4. Copy `secrets.example.json` to `secrets.json` and fill in the real Telegram
   keys. Copy `state.example.json` to `state.json`.
5. Restrict the secrets file with `sudo chmod 600 secrets.json`.
6. Give the service account read and write access to the whole project folder,
   because the state file is replaced atomically in place and the lock file and
   the log folder are created there too:
   `sudo chown -R binance-monitor:binance-monitor /opt/binance-market-monitor`.
7. Run `python main.py --once` as the service account to test one round.
8. Copy `deploy/binance-market-monitor.service` to
   `/etc/systemd/system/`, then activate it:

   ```
   sudo systemctl daemon-reload
   sudo systemctl enable binance-market-monitor
   sudo systemctl start binance-market-monitor
   ```

   `network-online.target` only orders the start; it does not prove that
   Binance or Telegram are reachable, so the program's own startup read is
   still required. The service restarts after an ordinary failure with a five
   minute pause, but exit code 78 (a 418 halt) and exit code 2 (invalid
   configuration) never restart. At most three starts are allowed in a rolling
   thirty minute window.

### Installing on Windows

1. Install Python 3.10 or newer, create a virtual environment, and install the
   pinned dependency from `requirements.txt`.
2. Copy the program into a fixed folder and populate `settings.json`, including
   the owner-reviewed `excluded_assets`.
3. Copy `secrets.example.json` to `secrets.json` and fill in the real Telegram
   keys. Copy `state.example.json` to `state.json`.
4. Give the runner account read and write access to the project folder and
   restrict `secrets.json` with `icacls`, granting read to the runner account
   and full control to Administrators only.
5. Run `python main.py --once` to test one round.
6. Register the single task from `deploy/binance-market-monitor-task.xml` after
   replacing the paths and the account, for example
   `schtasks /Create /TN "BinanceMarketMonitor" /XML deploy\binance-market-monitor-task.xml /RU AKUN_PENJALAN /RP`.
7. Do not add an hourly trigger and do not enable automatic restart on failure.
   The task uses `BootTrigger` only: it starts the program when the computer
   boots, and `IgnoreNew` keeps a second instance of the same task from
   running. The program itself runs the hourly schedule and the single-instance
   lock still stops two processes from different paths.

### Secrets and permissions

The Telegram token and the delivery destination live only in `secrets.json`,
which is never committed or distributed. On Ubuntu it is restricted with
`chmod 600`; on Windows it is restricted with `icacls` so the runner account
can read it and only Administrators can change it. The secrets file is the
only place that holds them; no other file in the distributed set does.

The service account must be able to write the project folder, not only the
state file, because the state file is replaced through a temporary file in the
same folder and the lock file and the log folder are created there too.

### Recovering from an HTTP 418

When Binance answers with HTTP 418 the program stops with exit code 78 and
leaves the halt marker in `state.json`. The marker stays active even after the
estimated end of the block, and no restart policy clears or bypasses it. To
recover, first read `blocked_until_utc` when it is present to learn when the
block was expected to end, inspect the cause of the restriction, then clear
`binance_418_halt`, set `manual_recovery_note` to record the recovery action,
and only then start the service. Restarting before the cause is reviewed is the
one failure mode the whole design is built to prevent.

### Rotating the Telegram token

Replace the token in `secrets.json`, keep the delivery destination, and restart
the service. A token that is no longer valid is a permanent rejection, so the
delivery is not retried and the round is recorded as failed. The new token
takes effect on the next start.

### The synchronized clock

The persisted rate-limit deadline in `state.json` is measured from the
synchronized UTC clock of the host at the moment an answer arrived. The report
timestamps and the hourly schedule use the official Binance server time
instead. Keep the host clock synchronized: an out-of-sync clock changes when
a stored wait ends, even though it cannot move a report.

### Release checklist

These gates are the owner's responsibility before a release. The deployment
task does not mark them as passed; they are run manually on a real Windows and
Ubuntu host with a live Binance and Telegram connection.

* The program runs on both a Windows host and an Ubuntu host.
* After a reboot the program returns to the next UTC hour boundary.
* A systemd stop with exit code 78 is not restarted.
* A change of the host time zone leaves the report time in UTC.
* A live `--once` run delivers a real Telegram report.
* A live run records the smallest, the largest, and the median difference
  between the ticker `closeTime` and the round `serverTime`, and confirms that
  the one second future tolerance is enough for the observed behaviour.
* The Windows task keeps running past 72 hours and the systemd service is not
  stopped after several cancelled rounds.

## Project status

The program structure, settings validation, the secrets loader, the runtime
state store, the activity log, the startup sequence, the single-instance lock,
the exit codes, the Binance request client, the official server time with the
hourly schedule, the contract catalogue with its eligibility filter, the full
market summary in a single request, the numeric filters that decide which
contracts may be ranked, the freshness bound that decides whether the
summary of those candidates is recent enough, the ranking of the five
strongest and the five weakest contracts described here, the report that
renders that ranking, the Telegram delivery with its retry policy that never
crosses into the next hour, and the round pipeline that ties them together are
in place. The two run modes share the same pipeline: the one-shot mode exits 0
only when delivery is confirmed and 1 otherwise, and the routine loop
continues after a cancelled round, waits out an active persisted 429 wait, and
resumes at the first UTC hour boundary not earlier than the deadline. The
deployment definitions in `deploy/` and the operator runbook above complete the
program; the live platform smoke tests remain manual owner gates.

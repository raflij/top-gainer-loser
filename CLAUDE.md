# Working in this repository

Read-only Binance USDⓈ-M perpetual market monitor. Python 3.10+, one pinned
third-party dependency (`requests==2.34.2`), everything else standard library.

## Quality gate

No linter is configured. The gate is:

```
python -m compileall -q main.py tests/test_main.py
python -m unittest discover -s tests
```

Tests live in `tests/test_main.py` and must never contact Binance or Telegram.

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

## Startup order

`main.start()` holds the fixed sequence: version guard, settings, secrets,
state, the 418 marker check, the instance lock, then the run. No Binance
request may precede the marker check. `main.main()` wraps it with the signal
handling and the lock release.

The round pipeline plugs in through the `Runner` seam that `main.main()`
accepts. `run_once()` and `run_routine()` are placeholders until the pipeline
work item lands.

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

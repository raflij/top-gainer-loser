"""Module entrypoint for running the scalping AI analyzer (`python -m analyzer`)."""

from __future__ import annotations

from analyzer.orchestrator import run_analyzer_cli

if __name__ == "__main__":
    raise SystemExit(run_analyzer_cli())

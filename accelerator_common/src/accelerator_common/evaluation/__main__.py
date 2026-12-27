"""CLI for non-gating synthetic metadata diagnostics."""

from __future__ import annotations

import argparse
import json
import sys

from .local_runner import run_metadata_diagnostics


def main() -> int:
    parser = argparse.ArgumentParser(description="Run non-gating synthetic IQ tool-path diagnostics locally.")
    parser.add_argument("--metadata-jsonl", required=True, help="Synthetic observation metadata JSONL.")
    args = parser.parse_args()
    try:
        result = run_metadata_diagnostics(args.metadata_jsonl)
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"Diagnostic unavailable: {type(exc).__name__}", file=sys.stderr)
        return 1
    print(json.dumps(result, sort_keys=True))
    return 0 if result["failed"] == 0 and result["inconclusive"] == 0 else 1


if __name__ == "__main__":
    raise SystemExit(main())

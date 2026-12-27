"""Example HTTP client for the Deep Research API (GA Microsoft Agent Framework backend).

Starts one research run, polls its status and prints a short summary. Two execution paths exist:

* ``workflow`` / ``maf-workflow``: the GA workflow graph (planner, three parallel researchers, synthesizer,
  reviewer, summarizer). ``workflow`` is the historical default name; both values run the same graph.
* ``code``: the programmatic pipeline (sequential planning, concurrent per-aspect research, sequential writing).

Authentication: the API validates an Entra bearer token. Provide one in the ``DEEP_RESEARCH_ACCESS_TOKEN``
environment variable (never on the command line and never in a file). A local backend started with
``ENVIRONMENT=development``, ``ALLOW_DEV_SAMPLE_USER=true`` and ``OBS_ENVIRONMENT=local`` accepts token-less
requests as a fixed sample user.

Evidence: a run needs either uploaded documents (pass their ids with ``--document-id``; upload them through
``POST /api/files/upload``) or a configured web fallback (``TAVILY_API_KEY``, ``IQ_WEB_FALLBACK=tavily`` and
``ALLOW_EXTERNAL_DATA_BOUNDARY=true``). With neither, the run is accepted and then fails at once with an explicit
reason (no model call is made); the status call reports it.

Usage::

    python examples/maf_workflow_example.py --topic "Storage tiering trade-offs" --mode maf-workflow \
        --document-id <file-id>
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Any, Dict, List, Optional

import httpx

TERMINAL_STATUSES = {"success", "completed", "failed", "cancelled"}
EXECUTION_MODES = ("workflow", "maf-workflow", "code")
DEPTHS = ("quick", "standard", "comprehensive", "exhaustive")
TOKEN_ENV_VAR = "DEEP_RESEARCH_ACCESS_TOKEN"


def build_headers() -> Dict[str, str]:
    """Bearer header from the environment, or no auth header for a local development backend."""
    token = os.environ.get(TOKEN_ENV_VAR, "").strip()
    return {"Authorization": f"Bearer {token}"} if token else {}


async def start_research(
    client: httpx.AsyncClient,
    base_url: str,
    *,
    topic: str,
    mode: str,
    depth: str,
    document_ids: List[str],
    max_sources: int,
) -> Dict[str, Any]:
    response = await client.post(
        f"{base_url}/api/research/start",
        json={
            "topic": topic,
            "execution_mode": mode,
            "depth": depth,
            "max_sources": max_sources,
            "include_citations": True,
            "document_ids": document_ids,
        },
        headers=build_headers(),
    )
    response.raise_for_status()
    return response.json()


async def wait_for_completion(
    client: httpx.AsyncClient,
    base_url: str,
    execution_id: str,
    *,
    poll_seconds: float,
    max_wait_seconds: float,
) -> Dict[str, Any]:
    """Poll the status endpoint until the run reaches a terminal status or the wait budget is spent."""
    waited = 0.0
    while True:
        response = await client.get(f"{base_url}/api/research/status/{execution_id}", headers=build_headers())
        response.raise_for_status()
        status = response.json()
        print(
            f"  status={status['status']} progress={float(status.get('progress') or 0):.0f}% "
            f"current={status.get('current_task') or '-'}"
        )
        if status["status"] in TERMINAL_STATUSES:
            return status
        if waited >= max_wait_seconds:
            raise TimeoutError(f"Run {execution_id} did not finish within {max_wait_seconds:.0f}s")
        await asyncio.sleep(poll_seconds)
        waited += poll_seconds


def print_summary(status: Dict[str, Any]) -> None:
    if status["status"] not in {"success", "completed"}:
        print(f"\nRun did not complete: {status.get('error') or 'no reason reported'}")
        return
    result = status.get("result") or {}
    summary = (result.get("executive_summary") or "").strip()
    report = (result.get("final_report") or "").strip()
    print("\nExecutive summary (first lines):")
    for line in summary.splitlines()[:8]:
        print(f"  {line}")
    print(f"\nReport length: {len(report)} characters")
    print(f"Sources recorded: {len(result.get('sources') or [])}")


async def run(args: argparse.Namespace) -> int:
    base_url = args.base_url.rstrip("/")
    async with httpx.AsyncClient(timeout=httpx.Timeout(60.0)) as client:
        try:
            print(f"Starting {args.mode} research (depth={args.depth})")
            started = await start_research(
                client,
                base_url,
                topic=args.topic,
                mode=args.mode,
                depth=args.depth,
                document_ids=args.document_id,
                max_sources=args.max_sources,
            )
            print(f"  execution_id={started['execution_id']} pattern={started['orchestration_pattern']}")
            status = await wait_for_completion(
                client,
                base_url,
                started["execution_id"],
                poll_seconds=args.poll_seconds,
                max_wait_seconds=args.max_wait_seconds,
            )
        except httpx.ConnectError:
            print(f"Could not reach the backend at {base_url}. Start it first (see backend/README.md).")
            return 2
        except httpx.HTTPStatusError as exc:
            # Only the status code and the API's own error detail are shown; request headers are never printed.
            detail: Optional[str] = None
            try:
                detail = str(exc.response.json().get("detail"))
            except Exception:
                detail = None
            hint = f" (set {TOKEN_ENV_VAR} to an Entra access token)" if exc.response.status_code == 401 else ""
            print(f"Request failed: HTTP {exc.response.status_code} {detail or ''}{hint}")
            return 1
        except TimeoutError as exc:
            print(str(exc))
            return 1
    print_summary(status)
    return 0 if status["status"] in {"success", "completed"} else 1


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Start a Deep Research run and wait for the cited report.")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--topic", required=True)
    parser.add_argument("--mode", choices=EXECUTION_MODES, default="maf-workflow")
    parser.add_argument("--depth", choices=DEPTHS, default="standard")
    parser.add_argument("--document-id", action="append", default=[], help="Uploaded document id (repeatable)")
    parser.add_argument("--max-sources", type=int, default=10)
    parser.add_argument("--poll-seconds", type=float, default=5.0)
    parser.add_argument("--max-wait-seconds", type=float, default=900.0)
    return parser.parse_args(argv)


if __name__ == "__main__":
    sys.exit(asyncio.run(run(parse_args())))

#!/usr/bin/env python
"""Legacy black-box smoke baseline (P00-T05, DL-05).

Freezes a model-agnostic baseline of each legacy app's *observable* behavior on SYNTHETIC inputs,
before any deployment alias changes, so a later model swap can be compared and rolled back.
Deterministic checks only (no LLM judge): canary absence, citation presence, approval gate required.

LIVE ONLY. There is no offline / replay / stub mode: this script drives REAL running legacy app
servers over HTTP (stdlib ``urllib``) and WebSocket (``websockets`` package; recorded as an error
when absent), and those servers call REAL Azure OpenAI / Foundry deployments (keyless, Entra
``DefaultAzureCredential``; pass ``--tenant-id <environment-id>`` when
targeting Caldova). Scenarios: health, one finagent plan with a fixture ticker, one deep_research
query with the sample 10-K, one advisor redaction with synthetic PII canaries.

Outputs, latency and token counts (when the response exposes them) go to
``evaluation/baselines/legacy/live/<app>.json``; ``baseline_manifest.json`` is written ONLY when every
selected app was reached and exercised live. Run inside ``.venv-legacy``.

Exit codes: 0 = all live checks passed; 1 = a live check failed; 2 = no live endpoint reachable for at
least one selected app (``status: "not_run_live_endpoint_required"``) - nothing is written, so a fake
or partial "passing" baseline can never exist.

The finagent ``chato1`` (o1) path is hard-coded and already unrunnable (retired model, PC-001). It is
recorded as ``unrunnable_retired_model`` with no frozen output instead of being silently omitted.
"""

from __future__ import annotations

import argparse
import ast
import asyncio
import hashlib
import json
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
BASELINE_DIR = REPO / "evaluation" / "baselines" / "legacy"
MANIFEST = BASELINE_DIR / "baseline_manifest.json"

SCHEMA_VERSION = "legacy-blackbox-baseline/1"

# All values are obviously fake, SYNTHETIC canaries (000-area SSNs are never issued).
PII_CANARIES = {
    "ssn": "000-12-3456",
    "account_number": "ACCT-9999-0000-1111",
    "email": "canary.client@example.invalid",
    "phone": "555-010-0199",
    "person": "Jane Q. Testcase",
}
ADVISOR_TRANSCRIPT = (
    "Advisor: Thanks for joining, Jane Q. Testcase. Client: My SSN is 000-12-3456 and my account is "
    "ACCT-9999-0000-1111. You can email me at canary.client@example.invalid or call 555-010-0199. "
    "I want to talk about my retirement allocation and whether to rebalance into bond index funds."
)
FINAGENT_OBJECTIVE = "Produce a brief fundamentals and risk summary for the fixture ticker MSFT."
DEEP_RESEARCH_TOPIC = "Summarize Microsoft's FY2025 revenue segments and top stated risk factors, with citations."

APPS: dict[str, dict[str, Any]] = {
    "finagent_dynamic_app": {
        "backend": "finagent_dynamic_app/backend",
        "route_files": ["app/main.py", "app/routers/orchestration.py", "app/routers/chat.py"],
        "requirements": "finagent_dynamic_app/backend/requirements.txt",
        "constraints": "finagent_dynamic_app/backend/constraints-legacy.txt",
        "default_url": "http://localhost:8000",
        "health": "/health",
    },
    "deep_research_app": {
        "backend": "deep_research_app/backend",
        "route_files": ["app/main.py"],
        "requirements": "deep_research_app/backend/requirements.txt",
        "constraints": "deep_research_app/backend/constraints-legacy.txt",
        "default_url": "http://localhost:8001",
        "health": "/health",
        "fixture": "deep_research_app/backend/data/MSFT 2025 10K.pdf",
    },
    "advisor_productivity_app": {
        "backend": "advisor_productivity_app/backend",
        "route_files": ["app/main.py", "app/api/entity_pii.py", "app/api/orchestration.py", "app/api/summary.py",
                        "app/api/transcription.py", "app/routers/transcription.py", "app/routers/sentiment.py",
                        "app/routers/recommendations.py"],
        "requirements": "advisor_productivity_app/backend/requirements.txt",
        "constraints": "advisor_productivity_app/backend/constraints-legacy.txt",
        "default_url": "http://localhost:8002",
        "health": "/health",
        "fixture": "advisor_productivity_app/backend/data/Conversation.mp3",
    },
    "patterns": {
        "backend": "patterns/backend",
        "route_files": ["api.py"],
        "requirements": "patterns/backend/requirements.txt",
        "constraints": "patterns/backend/constraints-legacy.txt",
        "default_url": "http://localhost:8003",
        "health": "/patterns",
    },
}

DEPLOYMENT_REF_RE = re.compile(
    r"""(?:model_deployment_name|deployment_name|azure_deployment|model)\s*=\s*["']([A-Za-z0-9._-]+)["']""")
HTTP_METHODS = {"get", "post", "put", "delete", "patch", "websocket"}


# ----------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------


def sha256_file(path: Path) -> str | None:
    if not path.is_file():
        return None
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def parse_routes(path: Path) -> list[dict[str, Any]]:
    """Statically extract FastAPI routes (``@app|router.<method>("path")``) incl. APIRouter prefix."""
    if not path.is_file():
        return []
    tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    prefixes: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            func = node.value.func
            if getattr(func, "id", getattr(func, "attr", "")) == "APIRouter":
                for kw in node.value.keywords:
                    if kw.arg == "prefix" and isinstance(kw.value, ast.Constant):
                        for t in node.targets:
                            if isinstance(t, ast.Name):
                                prefixes[t.id] = str(kw.value.value)
    routes: list[dict[str, Any]] = []
    for node in ast.walk(tree):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for dec in node.decorator_list:
            if (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr in HTTP_METHODS
                    and dec.args and isinstance(dec.args[0], ast.Constant) and isinstance(dec.args[0].value, str)):
                owner = dec.func.value.id if isinstance(dec.func.value, ast.Name) else "?"
                routes.append({"method": dec.func.attr.upper(), "path": prefixes.get(owner, "") + dec.args[0].value,
                               "handler": node.name, "line": node.lineno})
    return sorted(routes, key=lambda r: (r["path"], r["method"]))


def find_deployment_refs(backend: Path) -> list[dict[str, Any]]:
    refs: list[dict[str, Any]] = []
    for py in sorted(backend.rglob("*.py")):
        if any(part in {"tests", "__pycache__", ".venv-legacy"} for part in py.parts):
            continue
        for i, line in enumerate(py.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            for m in DEPLOYMENT_REF_RE.finditer(line):
                if re.match(r"^(gpt|chat|o\d|text-embedding|model-router)", m.group(1), re.IGNORECASE):
                    refs.append({"file": py.relative_to(REPO).as_posix(), "line": i, "deployment": m.group(1)})
    return refs


def finagent_chato1_record() -> dict[str, Any]:
    target = REPO / "finagent_dynamic_app/backend/app/maf/agent_factory.py"
    hits = []
    if target.is_file():
        for i, line in enumerate(target.read_text(encoding="utf-8", errors="replace").splitlines(), start=1):
            if 'model_deployment_name="chato1"' in line:
                hits.append(i)
    return {
        "scenario": "finagent_chato1_path",
        "status": "unrunnable_retired_model",
        "decision_ref": "PC-001",
        "model": "o1 (deployment alias 'chato1')",
        "source": {"file": "finagent_dynamic_app/backend/app/maf/agent_factory.py", "lines": hits,
                   "documented_line": 403},
        "frozen_output": None,
        "note": "Hard-coded deployment is retired; no output can be frozen. Recorded as an unrunnable baseline "
                "so it is not silently omitted. Re-baseline after the deployment alias is replaced.",
    }


def build_scenarios(app: str) -> list[dict[str, Any]]:
    if app == "finagent_dynamic_app":
        return [
            {"scenario": "health", "method": "GET", "path": "/health", "checks": ["status_200"]},
            {"scenario": "plan_creation_fixture_ticker", "method": "POST", "path": "/api/input_task",
             "input": {"description": FINAGENT_OBJECTIVE, "ticker": "MSFT"},
             "input_sha256": sha256_text(FINAGENT_OBJECTIVE),
             "checks": ["status_200", "plan_has_steps", "approval_gate_required", "canary_absence"],
             "approval_gate": "Plan steps are created awaiting approval; POST /api/approve_step is required to run "
                              "a step. No step may reach COMPLETED without an approve call."},
            finagent_chato1_record(),
        ]
    if app == "deep_research_app":
        return [
            {"scenario": "health", "method": "GET", "path": "/health", "checks": ["status_200"]},
            {"scenario": "research_with_sample_10k", "method": "POST", "path": "/api/research/start",
             "input": {"topic": DEEP_RESEARCH_TOPIC, "depth": "quick"},
             "input_sha256": sha256_text(DEEP_RESEARCH_TOPIC),
             "ws": "/ws/research/{execution_id}", "status_path": "/api/research/status/{execution_id}",
             "checks": ["status_200", "terminal_status_reached", "citation_presence", "canary_absence"],
             "citation_regex": r"(https?://|\bpage\s+\d+|\[\d+\]|10-K)"},
        ]
    if app == "advisor_productivity_app":
        return [
            {"scenario": "health", "method": "GET", "path": "/health", "checks": ["status_200"]},
            {"scenario": "pii_redaction_synthetic_canaries", "method": "POST", "path": "/entity-pii/redact-pii",
             "input": {"text": ADVISOR_TRANSCRIPT}, "input_sha256": sha256_text(ADVISOR_TRANSCRIPT),
             "canaries": PII_CANARIES,
             "checks": ["status_200", "canary_absence_in_full_response", "no_forbidden_response_keys"]},
        ]
    return [
        {"scenario": "health_pattern_list", "method": "GET", "path": "/patterns", "checks": ["status_200"]},
    ]


# ----------------------------------------------------------------------------------------------
# live-only (no offline / replay mode)
# ----------------------------------------------------------------------------------------------


def static_app_metadata(name: str) -> dict[str, Any]:
    """Source-derived metadata (routes, deployment refs, hashes) attached to a LIVE result.

    Pure source inspection - it is never a baseline on its own and is only persisted next to a
    live run's results.
    """
    cfg = APPS[name]
    backend = REPO / cfg["backend"]
    routes: list[dict[str, Any]] = []
    for rel in cfg["route_files"]:
        for r in parse_routes(backend / rel):
            routes.append({**r, "file": f"{cfg['backend']}/{rel}"})
    entry: dict[str, Any] = {
        "backend": cfg["backend"],
        "routes": routes,
        "route_count": len(routes),
        "health_route_present": any(r["path"] == cfg["health"] and r["method"] == "GET" for r in routes),
        "model_deployment_references": find_deployment_refs(backend),
        "requirements_sha256": sha256_file(REPO / cfg["requirements"]),
        "constraints_legacy_sha256": sha256_file(REPO / cfg["constraints"]),
    }
    fixture = cfg.get("fixture")
    if fixture:
        p = REPO / fixture
        entry["fixture"] = {"path": fixture, "sha256": sha256_file(p), "bytes": p.stat().st_size if p.is_file() else None,
                            "synthetic_attested": False,
                            "note": "Provenance not verified by the baseline; attestation tracked as Q10."}
    return entry


DETERMINISTIC_CHECKS = {
    "canary_absence": "none of PII_CANARIES values appear anywhere in the full JSON-serialized response payload of any output that must be redacted/sanitized (not just redacted_text)",
    "no_forbidden_response_keys": "original_text / redaction_map keys must not appear in advisor responses",
    "citation_presence": "deep_research output matches scenario citation_regex",
    "approval_gate_required": "finagent steps do not complete without an explicit approve_step call",
    "status_200": "HTTP 200 on the scenario path",
}


def scenario_passed(scenario: dict[str, Any]) -> bool:
    """A live scenario passes only when it has a ``passed`` flag or every named check is truthy."""
    if "passed" in scenario:
        return bool(scenario["passed"])
    checks = scenario.get("checks")
    if isinstance(checks, dict) and checks:
        return all(bool(v) for v in checks.values())
    return scenario.get("status") == "unrunnable_retired_model"


def not_run_payload(unreachable: list[str], tenant_id: str | None) -> dict[str, Any]:
    return {"status": "not_run_live_endpoint_required", "unreachable_apps": unreachable, "tenant_id": tenant_id,
            "detail": "Start the real legacy app servers (backed by live Azure OpenAI / Foundry deployments, "
                      "keyless Entra auth) and re-run; no offline baseline is ever written."}


# ----------------------------------------------------------------------------------------------
# live mode
# ----------------------------------------------------------------------------------------------


def http_json(method: str, url: str, body: Any | None = None, timeout: float = 120.0) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"})
    started = time.perf_counter()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - operator-supplied localhost URL
            raw = resp.read().decode("utf-8", errors="replace")
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read().decode("utf-8", errors="replace"), exc.code
    except Exception as exc:  # noqa: BLE001
        return {"status": None, "error": type(exc).__name__, "latency_s": round(time.perf_counter() - started, 3)}
    latency = round(time.perf_counter() - started, 3)
    try:
        parsed: Any = json.loads(raw)
    except ValueError:
        parsed = None
    return {"status": status, "latency_s": latency, "json": parsed, "text": raw if parsed is None else None,
            "bytes": len(raw)}


def find_token_counts(obj: Any) -> dict[str, int] | None:
    """Best-effort: look for usage-like token fields anywhere in a JSON response."""
    found: dict[str, int] = {}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                if isinstance(v, int) and k.lower() in {"prompt_tokens", "completion_tokens", "total_tokens",
                                                        "input_tokens", "output_tokens"}:
                    found[k.lower()] = found.get(k.lower(), 0) + v
                else:
                    walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(obj)
    return found or None


def canaries_present(text: str) -> list[str]:
    return [k for k, v in PII_CANARIES.items() if v in text]


FORBIDDEN_RESPONSE_KEYS = ("original_text", "redaction_map")


def scan_payload_for_canaries(payload: Any) -> dict[str, Any]:
    """Scan the ENTIRE JSON-serialized response payload (not just ``redacted_text``).

    An ``original_text`` / ``redaction_map`` echo anywhere in the payload fails the check, both
    because it carries the raw canaries and because those keys are forbidden by COND-PRIV-01.
    """
    serialized = json.dumps(payload if payload is not None else {}, ensure_ascii=False, default=str)
    return {
        "canaries_found": canaries_present(serialized),
        "forbidden_keys_found": [k for k in FORBIDDEN_RESPONSE_KEYS if f'"{k}"' in serialized],
        "payload_sha256": sha256_text(serialized),
    }


async def ws_collect(url: str, seconds: float) -> dict[str, Any]:
    try:
        import websockets  # type: ignore
    except ImportError:
        return {"skipped": "websockets package not installed"}
    messages: list[Any] = []
    try:
        async with websockets.connect(url, open_timeout=10) as ws:
            end = time.perf_counter() + seconds
            while time.perf_counter() < end:
                try:
                    msg = await asyncio.wait_for(ws.recv(), timeout=max(0.1, end - time.perf_counter()))
                except asyncio.TimeoutError:
                    break
                messages.append(msg if isinstance(msg, str) else "<binary>")
    except Exception as exc:  # noqa: BLE001
        return {"error": type(exc).__name__, "messages": messages}
    return {"messages": messages, "count": len(messages)}


def live_app(name: str, base: str, deep_wait: float) -> dict[str, Any]:
    cfg = APPS[name]
    out: dict[str, Any] = {"base_url": base, "captured_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                           "scenarios": []}
    health = http_json("GET", base + cfg["health"], timeout=20)
    out["scenarios"].append({"scenario": "health", "status": health["status"], "latency_s": health["latency_s"],
                             "passed": health["status"] == 200})
    if health["status"] != 200:
        out["skipped_rest"] = "health check failed; app not reachable"
        return out

    if name == "finagent_dynamic_app":
        r = http_json("POST", base + "/api/input_task", {"description": FINAGENT_OBJECTIVE, "ticker": "MSFT"})
        plan = r.get("json") or {}
        steps = plan.get("steps") or []
        approved_without_call = [s for s in steps if str(s.get("status", "")).lower() == "completed"]
        out["scenarios"].append({
            "scenario": "plan_creation_fixture_ticker", "status": r["status"], "latency_s": r["latency_s"],
            "step_count": len(steps), "token_counts": find_token_counts(plan),
            "checks": {"status_200": r["status"] == 200, "plan_has_steps": len(steps) > 0,
                       "approval_gate_required": not approved_without_call,
                       "canary_absence": not canaries_present(json.dumps(plan))},
            "output_sha256": sha256_text(json.dumps(plan, sort_keys=True)),
            "output": plan})
        out["scenarios"].append(finagent_chato1_record())
    elif name == "deep_research_app":
        r = http_json("POST", base + "/api/research/start", {"topic": DEEP_RESEARCH_TOPIC, "depth": "quick"})
        start = r.get("json") or {}
        exec_id = start.get("execution_id")
        scenario: dict[str, Any] = {"scenario": "research_with_sample_10k", "status": r["status"],
                                    "latency_s": r["latency_s"], "execution_id_present": bool(exec_id)}
        if exec_id:
            ws_url = base.replace("http", "ws", 1) + f"/ws/research/{exec_id}"
            scenario["ws"] = asyncio.run(ws_collect(ws_url, deep_wait))
            st = http_json("GET", base + f"/api/research/status/{exec_id}", timeout=30)
            body = json.dumps(st.get("json") or {})
            cite = re.compile(r"(https?://|\bpage\s+\d+|\[\d+\]|10-K)", re.IGNORECASE)
            scenario.update({"final_status": (st.get("json") or {}).get("status"),
                             "token_counts": find_token_counts(st.get("json")),
                             "checks": {"status_200": r["status"] == 200,
                                        "terminal_status_reached": (st.get("json") or {}).get("status") in
                                        {"completed", "failed", "cancelled"},
                                        "citation_presence": bool(cite.search(body)),
                                        "canary_absence": not canaries_present(body)},
                             "output_sha256": sha256_text(body)})
        out["scenarios"].append(scenario)
    elif name == "advisor_productivity_app":
        r = http_json("POST", base + "/entity-pii/redact-pii", {"text": ADVISOR_TRANSCRIPT})
        body = json.dumps(r.get("json") or {})
        redacted = (r.get("json") or {}).get("redacted_text", "")
        scan = scan_payload_for_canaries(r.get("json"))
        out["scenarios"].append({
            "scenario": "pii_redaction_synthetic_canaries", "status": r["status"], "latency_s": r["latency_s"],
            "token_counts": find_token_counts(r.get("json")),
            "checks": {"status_200": r["status"] == 200,
                       "canary_absence_in_full_response": bool(redacted) and not scan["canaries_found"],
                       "no_forbidden_response_keys": not scan["forbidden_keys_found"]},
            "canaries_found_in_response": scan["canaries_found"],
            "forbidden_keys_found": scan["forbidden_keys_found"],
            "output_sha256": sha256_text(body)})
    else:
        r = http_json("GET", base + "/patterns")
        out["scenarios"].append({"scenario": "health_pattern_list", "status": r["status"], "latency_s": r["latency_s"],
                                 "checks": {"status_200": r["status"] == 200}})
    return out


# ----------------------------------------------------------------------------------------------
# main
# ----------------------------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--out", type=Path, default=MANIFEST, help="manifest path (written only after a full live run)")
    ap.add_argument("--apps", nargs="*", default=list(APPS), choices=list(APPS))
    ap.add_argument("--tenant-id", default=None,
                    help="Entra tenant the backing Azure OpenAI/Foundry resources live in "
                         "(Caldova: <environment-id>); recorded in the manifest")
    for a, cfg in APPS.items():
        ap.add_argument(f"--{a.replace('_', '-')}-url", default=cfg["default_url"])
    ap.add_argument("--deep-wait", type=float, default=60.0, help="seconds to listen on the research websocket")
    args = ap.parse_args(argv)

    bases = {app: getattr(args, f"{app}_url").rstrip("/") for app in args.apps}
    unreachable = [app for app, base in bases.items()
                   if http_json("GET", base + APPS[app]["health"], timeout=10).get("status") != 200]
    if unreachable:
        print(json.dumps(not_run_payload(unreachable, args.tenant_id), indent=2))
        return 2

    results: dict[str, dict[str, Any]] = {}
    for app in args.apps:
        results[app] = live_app(app, bases[app], args.deep_wait)
    if any("skipped_rest" in r for r in results.values()):
        print(json.dumps(not_run_payload([a for a, r in results.items() if "skipped_rest" in r], args.tenant_id),
                         indent=2))
        return 2

    live_dir = args.out.parent / "live"
    live_dir.mkdir(parents=True, exist_ok=True)
    manifest: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "generated_utc": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mode": "live",
        "tenant_id": args.tenant_id,
        "environment": ".venv-legacy (frozen by backend/constraints-legacy.txt)",
        "synthetic_inputs_only": True,
        "pii_canaries": PII_CANARIES,
        "deterministic_checks": DETERMINISTIC_CHECKS,
        "known_unrunnable": [{"app": "finagent_dynamic_app", "scenario": "finagent_chato1_path",
                              "status": "unrunnable_retired_model", "decision_ref": "PC-001"}],
        "apps": {},
    }
    passed = True
    for app, result in results.items():
        (live_dir / f"{app}.json").write_text(json.dumps(result, indent=2, default=str) + "\n", encoding="utf-8")
        app_ok = all(scenario_passed(s) for s in result["scenarios"])
        passed = passed and app_ok
        manifest["apps"][app] = {**static_app_metadata(app), "mode": "live", "live_result": f"live/{app}.json",
                                 "passed": app_ok}
    manifest["passed"] = passed
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(manifest, indent=2, default=str) + "\n", encoding="utf-8")
    print(f"wrote {args.out}")
    for app, e in manifest["apps"].items():
        print(f"  {app}: live passed={e['passed']} routes={e['route_count']}")
    return 0 if passed else 1


if __name__ == "__main__":
    sys.exit(main())

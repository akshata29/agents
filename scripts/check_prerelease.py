#!/usr/bin/env python
"""Fail when an unexpected pre-release package is installed in the current environment.

Intended for a *base* install of ``accelerator_common`` (no preview extras). Run inside
``.venv-maf128``::

    python scripts/check_prerelease.py --allow azure-core-tracing-opentelemetry==1.0.0b13

Allowance model
---------------
* ``--allow name==version`` (repeatable): exact, explicitly approved pre-release.
* Documented built-in allowances (disable with ``--strict``):
  - ``opentelemetry-*`` packages whose version is the upstream contrib "0.NNbN" scheme
    (the OpenTelemetry project publishes instrumentation / semantic-conventions only as
    beta; pulled by ``opentelemetry-instrumentation-fastapi`` / ``-httpx``).
  - ``azure-monitor-opentelemetry-exporter`` (every published version is ``1.0.0bNN``;
    pulled by ``azure-monitor-opentelemetry``).
  - ``azure-core-tracing-opentelemetry`` is NOT built in; it must be passed with ``--allow``.
* ``--extra-preview``: skip the check (use only when a preview extra was installed on purpose).

Exit code 0 = clean, 1 = unexpected pre-release found, 2 = usage error.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from importlib import metadata

PRERELEASE_RE = re.compile(r"(?:^|[0-9.])(?:a|b|rc|alpha|beta|c|pre|preview|dev)[0-9]*(?:[.+-]|$)", re.IGNORECASE)
OTEL_CONTRIB_BETA_RE = re.compile(r"^0\.\d+b\d+$")

# Packages that are part of this repository, never flagged.
IGNORED = {"accelerator-common", "accelerator_common"}


def normalize(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def is_prerelease(version: str) -> bool:
    return bool(PRERELEASE_RE.search(version))


def builtin_allowance(name: str, version: str) -> str | None:
    if name.startswith("opentelemetry-") and OTEL_CONTRIB_BETA_RE.match(version):
        return "opentelemetry-contrib upstream beta versioning (0.NNbN)"
    if name == "azure-monitor-opentelemetry-exporter":
        return "azure-monitor-opentelemetry-exporter is beta-only upstream (1.0.0bNN)"
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--allow", action="append", default=[], metavar="NAME==VERSION",
                        help="exact pre-release explicitly approved (repeatable)")
    parser.add_argument("--strict", action="store_true", help="disable documented built-in OTel allowances")
    parser.add_argument("--extra-preview", action="store_true", help="a preview extra was installed on purpose; skip")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    args = parser.parse_args(argv)

    allowed: dict[str, str] = {}
    for item in args.allow:
        if "==" not in item:
            print(f"error: --allow expects NAME==VERSION, got {item!r}", file=sys.stderr)
            return 2
        n, v = item.split("==", 1)
        allowed[normalize(n)] = v.strip()

    unexpected: list[dict[str, str]] = []
    permitted: list[dict[str, str]] = []
    total = 0
    for dist in metadata.distributions():
        name = normalize(dist.metadata["Name"] or "")
        version = dist.version or ""
        if not name or name in {normalize(i) for i in IGNORED}:
            continue
        total += 1
        if not is_prerelease(version):
            continue
        if allowed.get(name) == version:
            permitted.append({"name": name, "version": version, "reason": "--allow"})
        elif not args.strict and (reason := builtin_allowance(name, version)):
            permitted.append({"name": name, "version": version, "reason": reason})
        else:
            unexpected.append({"name": name, "version": version})

    report = {"packages_checked": total, "permitted_prerelease": sorted(permitted, key=lambda r: r["name"]),
              "unexpected_prerelease": sorted(unexpected, key=lambda r: r["name"])}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        print(f"checked {total} installed distributions")
        for p in report["permitted_prerelease"]:
            print(f"  allowed pre-release: {p['name']}=={p['version']}  ({p['reason']})")
        for u in report["unexpected_prerelease"]:
            print(f"  UNEXPECTED pre-release: {u['name']}=={u['version']}")

    if args.extra_preview:
        print("skipped: --extra-preview given")
        return 0
    if unexpected:
        print(f"FAIL: {len(unexpected)} unexpected pre-release package(s)", file=sys.stderr)
        return 1
    print("OK: no unexpected pre-release packages")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

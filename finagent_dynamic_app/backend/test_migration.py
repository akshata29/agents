"""Manual live probe for the GA FinAgent stack (``python test_migration.py [--with-data]``).

This is NOT a pytest module: nothing here is collected (the probes are ``probe_*`` coroutines) and
every probe that reaches a model makes a REAL call through the configured keyless route
(``APIM_GATEWAY_URL`` + ``APIM_AUDIENCE_SCOPE``, or ``AZURE_AI_PROJECT_ENDPOINT``) using the caller's
Microsoft Entra identity (``az login`` locally, managed identity when deployed). No API key is read.

Honest statuses only:

* ``PASS``    the call returned a non-empty model answer through the production code path.
* ``FAIL``    configuration, auth, transport or an explicit ``AgentExecutionError`` (never swallowed).
* ``SKIPPED`` the probe needs a credential or service that is not configured; nothing is simulated.

Limits: a PASS here proves routing and basic behaviour for ONE run with the operator's identity. It is
not workload managed-identity evidence, not an evaluation, and not Council/SME acceptance. The lexical
"rating terms" observation on forecaster/report output is informational only, never an acceptance test.
The synthetic inputs below are probe inputs, not research.

Exit code: 0 when nothing failed and at least one probe passed, otherwise 1.
"""

from __future__ import annotations

import argparse
import asyncio
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

BACKEND_DIR = Path(__file__).resolve().parent
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

import structlog
from dotenv import load_dotenv

load_dotenv()

logger = structlog.get_logger("finagent.live_probe")

PASS, FAIL, SKIPPED = "PASS", "FAIL", "SKIPPED"
_RATING_TERMS = re.compile(r"\b(strong buy|buy|hold|sell|overweight|underweight|price target)\b", re.IGNORECASE)


@dataclass
class ProbeResult:
    status: str
    detail: str = ""
    observations: List[str] = field(default_factory=list)
    elapsed_s: float = 0.0


def _short_error(exc: BaseException) -> str:
    """Error class plus a bounded message (never a token: credentials are not part of the text)."""
    return f"{type(exc).__name__}: {str(exc)[:160]}"


class LiveProbe:
    """Runs the probes against one ``MAFAgentFactory`` and keeps their results."""

    def __init__(self, *, with_data: bool) -> None:
        from app.infra.settings import Settings

        self.settings = Settings()
        self.with_data = with_data
        self.factory: Any = None
        self.results: Dict[str, ProbeResult] = {}

    async def _run(self, name: str, probe: Callable[[], Awaitable[ProbeResult]]) -> None:
        started = time.perf_counter()
        try:
            result = await probe()
        except Exception as exc:  # noqa: BLE001 - a probe failure is a reportable outcome
            result = ProbeResult(FAIL, _short_error(exc))
        result.elapsed_s = round(time.perf_counter() - started, 2)
        self.results[name] = result
        logger.info("probe finished", probe=name, status=result.status, seconds=result.elapsed_s)

    # -- probes ------------------------------------------------------------------------------
    async def probe_imports(self) -> ProbeResult:
        from agent_framework import Agent, AgentResponse, MCPStreamableHTTPTool, Message  # noqa: F401

        from app.maf import MAF_MCP_AVAILABLE, MAFAgentFactory  # noqa: F401

        return ProbeResult(PASS if MAF_MCP_AVAILABLE else FAIL, "GA Agent/Message/AgentResponse + MCP tool import")

    async def probe_factory(self) -> ProbeResult:
        from app.maf.agent_factory import MAFAgentFactory

        self.factory = MAFAgentFactory(self.settings)
        await self.factory.prepare()
        route = "APIM gateway" if self.factory.via_apim else "Foundry project endpoint"
        models = {t: self.factory.get_agent_model(t) for t in ("planner", "summarizer", "forecaster", "report")}
        return ProbeResult(PASS, f"route={route}; configured aliases={models}")

    async def probe_planner(self) -> ProbeResult:
        from app.maf.planning import MAFDynamicPlanner

        planner = MAFDynamicPlanner(self.factory.create_chat_agent("planner"))
        plan = await planner.generate_plan(
            objective="Analyze MSFT with focus on fundamentals and recent earnings",
            ticker="MSFT",
            summary_type="executive",
            persona="investment",
        )
        steps = ", ".join(f"{s.order}:{s.agent}" for s in plan)
        return ProbeResult(PASS if plan else FAIL, f"{len(plan)} plan steps ({steps})")

    async def _specialist(
        self,
        agent_type: str,
        factory_kwargs: Dict[str, Any],
        task: str,
        context: Dict[str, Any],
        *,
        needs: Optional[Tuple[str, Optional[str]]] = None,
        rating_observation: bool = False,
    ) -> ProbeResult:
        from app.agents import (
            CompanyAgent,
            EarningsAgent,
            ForecasterAgent,
            FundamentalsAgent,
            ReportAgent,
            SECAgent,
            SummarizerAgent,
            TechnicalsAgent,
        )

        if needs is not None and not needs[1]:
            return ProbeResult(SKIPPED, f"{needs[0]} is not configured")
        classes = {
            "summarizer": SummarizerAgent,
            "forecaster": ForecasterAgent,
            "report": ReportAgent,
            "technicals": TechnicalsAgent,
            "fundamentals": FundamentalsAgent,
            "company": CompanyAgent,
            "sec": SECAgent,
            "earnings": EarningsAgent,
        }
        agent = classes[agent_type](
            chat_client=self.factory.get_agent_client(agent_type),
            model=self.factory.get_agent_model(agent_type),
            **factory_kwargs,
        )
        answer = await agent.process(task, context=context)
        if not (answer or "").strip():
            return ProbeResult(FAIL, "empty answer")
        result = ProbeResult(PASS, f"{len(answer)} chars")
        if rating_observation:
            found = sorted({m.group(0).lower() for m in _RATING_TERMS.finditer(answer)})
            result.observations.append(
                f"rating terms present (informational, NOT an evaluation): {found or 'none'}"
            )
        return result

    async def run_all(self) -> bool:
        await self._run("imports", self.probe_imports)
        await self._run("factory", self.probe_factory)
        if self.results["factory"].status != PASS:
            return self.summarize()

        await self._run("planner", self.probe_planner)
        await self._run(
            "summarizer",
            lambda: self._specialist(
                "summarizer",
                {},
                "Summarize (synthetic probe input): Contoso reported Q4 revenue growth of 15% year over year.",
                {"ticker": "CTSO"},
            ),
        )
        await self._run(
            "forecaster",
            lambda: self._specialist(
                "forecaster",
                {},
                "Describe scenario ranges given the synthetic probe input: steady revenue growth and stable margins.",
                {"ticker": "CTSO", "analysis_data": {"news": "synthetic probe input", "recommendations": "n/a"}},
                rating_observation=True,
            ),
        )
        await self._run(
            "report",
            lambda: self._specialist(
                "report",
                {},
                "Generate a short research brief from the synthetic probe artifacts.",
                {
                    "ticker": "CTSO",
                    "artifacts": [
                        {"type": "company_profile", "ticker": "CTSO", "content": "synthetic probe input"},
                        {"type": "technical_analysis", "ticker": "CTSO", "content": "synthetic probe input"},
                    ],
                },
                rating_observation=True,
            ),
        )

        if self.with_data:
            fmp = (self.settings.fmp_api_key or "").strip() or None
            await self._run(
                "technicals",
                lambda: self._specialist("technicals", {}, "Analyze technical indicators for AAPL", {"ticker": "AAPL", "days": 90}),
            )
            await self._run(
                "fundamentals",
                lambda: self._specialist(
                    "fundamentals", {"fmp_api_key": fmp}, "Analyze fundamental financial ratios for GOOGL",
                    {"ticker": "GOOGL", "years": 3}, needs=("FMP_API_KEY", fmp),
                ),
            )
            await self._run(
                "sec",
                lambda: self._specialist(
                    "sec", {"fmp_api_key": fmp}, "Analyze 10-K filing highlights for TSLA",
                    {"ticker": "TSLA", "year": "latest", "report_type": "10-K"}, needs=("FMP_API_KEY", fmp),
                ),
            )
            await self._run(
                "earnings",
                lambda: self._specialist(
                    "earnings", {"fmp_api_key": fmp}, "Summarize latest earnings call for META",
                    {"ticker": "META", "year": "latest"}, needs=("FMP_API_KEY", fmp),
                ),
            )
            await self._run(
                "company",
                lambda: self._specialist(
                    "company",
                    {"fmp_api_key": fmp, "mcp_server_url": self.settings.yahoo_finance_mcp_url},
                    "Get company profile and stock info for NVDA",
                    {"ticker": "NVDA"},
                    needs=("FMP_API_KEY", fmp),
                ),
            )
        else:
            logger.info("data-provider probes not run; pass --with-data to include them")

        if self.factory is not None:
            await self.factory.close()
        return self.summarize()

    def summarize(self) -> bool:
        print("\n" + "=" * 72)
        print("FINAGENT GA LIVE PROBE SUMMARY (single run, operator identity; not an evaluation)")
        print("=" * 72)
        for name, result in self.results.items():
            print(f"{name:14s} {result.status:8s} {result.elapsed_s:6.2f}s  {result.detail}")
            for note in result.observations:
                print(f"{'':14s} note: {note}")
        failed = [n for n, r in self.results.items() if r.status == FAIL]
        passed = [n for n, r in self.results.items() if r.status == PASS]
        skipped = [n for n, r in self.results.items() if r.status == SKIPPED]
        print("=" * 72)
        print(f"PASS={len(passed)} FAIL={len(failed)} SKIPPED={len(skipped)}")
        return not failed and bool(passed)


async def main(argv: Optional[List[str]] = None) -> bool:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--with-data", action="store_true", help="also run data-provider-backed specialists")
    args = parser.parse_args(argv)

    structlog.configure(
        processors=[
            structlog.processors.TimeStamper(fmt="iso"),
            structlog.processors.add_log_level,
            structlog.dev.ConsoleRenderer(),
        ]
    )
    return await LiveProbe(with_data=args.with_data).run_all()


if __name__ == "__main__":
    sys.exit(0 if asyncio.run(main()) else 1)

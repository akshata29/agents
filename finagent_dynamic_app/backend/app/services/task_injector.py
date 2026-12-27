"""
Task Injection Module

Handles intelligent task injection into existing plans with:
- Duplicate detection
- Capability validation
- Smart positioning (beginning, middle, end)
- Dependency resolution
"""

import json
import re
import uuid
import structlog
from typing import Dict, Any, List, Optional, Tuple
from datetime import datetime

from agent_framework import Message

from app.maf.agent_factory import AgentDefinition, MAFAgentFactory
from app.models.task_models import Step, StepStatus, AgentType
from app.infra.settings import Settings
from app.agents.tool_parameters import resolve_sec_report_type, validate_tool_parameters

logger = structlog.get_logger(__name__)

# Initialize settings
settings = Settings()

_PARAMETERS = {
    "get_historical_stock_prices": {"period", "interval"},
    "get_financial_metrics": {"years"},
    "get_recommendations": {"recommendation_type"},
    "sec_filings": {"year", "quarter", "report_type"},
    "form_10k": {"year", "quarter", "report_type"},
    "form_10q": {"year", "quarter", "report_type"},
    "price_data": {"days"},
    "indicators": {"days"},
    "chart_patterns": {"days"},
}
_NUMBERS = {
    "one": 1, "two": 2, "three": 3, "four": 4, "five": 5,
    "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
    "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14, "fifteen": 15,
    "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19, "twenty": 20,
}
_NUMBER_PATTERN = r"(?:\d+|" + "|".join(sorted(_NUMBERS, key=len, reverse=True)) + r")"
_PERIOD_HORIZON = re.compile(
    rf"(?<![A-Za-z0-9_.\-‐‑–—])({_NUMBER_PATTERN})\s*[-‐‑–—]?\s*(day|week|month|year)s?\b",
    re.I,
)
_PERIOD_UNITS = {"day": "d", "week": "wk", "month": "mo", "year": "y"}
_DAY_HORIZON = re.compile(
    rf"(?<![A-Za-z0-9_.\-‐‑–—])({_NUMBER_PATTERN})\s*[-‐‑–—]?\s*(?:days?|d)\b",
    re.I,
)
_TECHNICAL_TOOLS = frozenset({"price_data", "indicators", "chart_patterns"})
_TIME_UNIT = re.compile(
    r"\b(?:days?|weeks?|months?|years?|hrs?|hours?|yrs?|wks?|mos?|sessions?|"
    r"quarters?|periods?|bars?|candles?|minutes?|mins?|fortnights?|decades?)\b",
    re.I,
)
_COMPACT_DURATION = re.compile(
    r"(?<![A-Za-z0-9])(?:\d+(?:\.\d+)?|\.\d+)\s*[-‐‑–—]?\s*"
    r"(?:mins?|mos?|wks?|yrs?|d|w|m|h|y|s)\b",
    re.I,
)
_REPORT_PERIOD = re.compile(r"\b(?:annual|annually|yearly|quarterly)\b", re.I)
_REPORT_DOCUMENT = re.compile(r"\b(?:reports?|filings?|statements?|disclosures?|documents?)\b", re.I)
_QUARTER_REPORT = re.compile(r"\b(?:reports?|statements?|disclosures?|documents?)\b", re.I)
_YEAR_HORIZON = re.compile(
    r"(?<![A-Za-z0-9.])(\d+|one|two|three|four|five|six|seven|eight|nine|ten|"
    r"eleven|twelve|thirteen|fourteen|fifteen|sixteen|seventeen|eighteen|nineteen|twenty)"
    r"\s*[-‐‑–—]?\s*(?:(?:fiscal|calendar|financial)\s+)?(?:years?|yrs?|y)\b",
    re.I,
)
_FILING_FORM = re.compile(
    r"(?<![A-Za-z0-9])(?:form[\s_]*)?10\s*[-‐‑–—]?\s*([KQ])(?![A-Za-z0-9_])",
    re.I,
)
_SEC_TOOLS = frozenset({"sec_filings", "form_10k", "form_10q"})


def _requested_forms(text: str) -> set[str]:
    return {f"10-{match.group(1).upper()}" for match in _FILING_FORM.finditer(text)}


def _requested_year_horizons(text: str) -> set[int]:
    years = {int(_NUMBERS.get(match[1].lower(), match[1])) for match in _YEAR_HORIZON.finditer(text)}
    if re.search(r"\b(?:last|previous|latest|past)\s+(?:(?:fiscal|calendar|financial)\s+)?year\b", text, re.I):
        years.add(1)
    if re.search(r"\b(?:half[- ](?:a[- ])?decade)\b", text, re.I):
        years.add(5)
    elif re.search(r"\b(?:last|past|previous)\s+decade\b", text, re.I):
        years.add(10)
    return years


def _validate_explicit_request(tool: str, parameters: Dict[str, Any], text: str) -> None:
    if tool in _TECHNICAL_TOOLS | {"get_historical_stock_prices", "get_financial_metrics"} and re.search(
        r"(?<![A-Za-z0-9])[-−]\s*\d+(?:\.\d+)?\s*[-‐‑–—]?\s*"
        r"(?:days?|d|weeks?|months?|years?|yrs?|y)\b"
        r"|(?<!\d)\d{1,3}(?:,\d{3})+\s*[-‐‑–—]?\s*(?:days?|d|weeks?|months?|years?|yrs?|y)\b",
        text, re.I,
    ):
        raise ValueError("The requested horizon requires clarification")
    if tool == "get_historical_stock_prices":
        requested_periods = {
            f"{_NUMBERS.get(match[1].lower(), match[1])}{_PERIOD_UNITS[match[2].lower()]}"
            for match in _PERIOD_HORIZON.finditer(text)
        }
        code = re.search(r"\b(1d|5d|1mo|3mo|6mo|1y|2y|5y|10y|ytd|max)\b", text, re.I)
        if requested_periods:
            if len(requested_periods) > 1 or parameters.get("period") not in requested_periods:
                raise ValueError("The requested historical period was not preserved")
        elif code and parameters.get("period") != code[1].lower():
            raise ValueError("The requested historical period was not preserved")
        remainder = _PERIOD_HORIZON.sub(" ", text)
        remainder = re.sub(r"\b(?:1d|5d|1mo|3mo|6mo|1y|2y|5y|10y|1wk|1h|ytd|max)\b", " ", remainder, flags=re.I)
        remainder = re.sub(r"\b(?:period|frequency|interval)\b", " ", remainder, flags=re.I)
        if _TIME_UNIT.search(remainder) or _COMPACT_DURATION.search(remainder):
            raise ValueError("The requested historical horizon requires clarification")
        interval = re.search(
            r"\b(?:interval|frequency)\s*[:=]?\s*(1m|2m|5m|15m|30m|60m|90m|1h|1d|5d|1wk|1mo|3mo)\b"
            r"|\b(1m|2m|5m|15m|30m|60m|90m|1h|1d|5d|1wk|1mo|3mo)\s+(?:interval|frequency)\b",
            text, re.I,
        )
        if interval and parameters.get("interval") != (interval[1] or interval[2]).lower():
            raise ValueError("The requested historical interval was not preserved")
        for word, expected in (("weekly", "1wk"), ("daily", "1d"), ("monthly", "1mo"), ("hourly", "1h")):
            if re.search(rf"\b{word}\b", text, re.I) and parameters.get("interval") != expected:
                raise ValueError("The requested historical interval was not preserved")
    if tool == "get_financial_metrics":
        years = _requested_year_horizons(text)
        if len(years) > 1 or (years and parameters.get("years") not in years):
            raise ValueError("The requested financial horizon was not preserved")
        if re.search(r"(?<!\d)\d+\.\d+\s*[-‐‑–—]?\s*(?:years?|yrs?)\b", text, re.I):
            raise ValueError("The requested financial horizon requires clarification")
        if re.search(r"\b(?:19|20)\d{2}\b", text):
            raise ValueError("The requested fiscal year requires clarification")
        if not years and re.search(r"\b(?:years?|yrs?|decade)\b", text, re.I):
            raise ValueError("The requested financial horizon requires clarification")
        remainder = _YEAR_HORIZON.sub(" ", text)
        remainder = re.sub(
            r"\b(?:last|previous|latest|past)\s+(?:(?:fiscal|calendar|financial)\s+)?year\b"
            r"|\b(?:half[- ](?:a[- ])?decade|(?:last|past|previous)\s+decade)\b",
            " ", remainder, flags=re.I,
        )
        if re.search(
            rf"(?<![A-Za-z0-9.])(?:{_NUMBER_PATTERN}|thirty|forty|fifty|sixty|seventy|eighty|ninety|hundred)"
            r"(?![A-Za-z0-9])", remainder, re.I,
        ):
            raise ValueError("The requested financial horizon requires clarification")
    if tool in _TECHNICAL_TOOLS:
        days = {int(_NUMBERS.get(match[1].lower(), match[1])) for match in _DAY_HORIZON.finditer(text)}
        if len(days) > 1 or (days and parameters.get("days") not in days):
            raise ValueError("The requested technical horizon was not preserved")
        remainder = _DAY_HORIZON.sub(" ", text)
        if _TIME_UNIT.search(remainder) or _COMPACT_DURATION.search(remainder) or re.search(
            rf"(?<![A-Za-z0-9.])(?:{_NUMBER_PATTERN}|thirty|forty|fifty|sixty|seventy|eighty|ninety|"
            r"hundred|thousand|few|several|multiple|half)(?![A-Za-z0-9])", remainder, re.I
        ):
            raise ValueError("The requested technical horizon requires clarification")
    if tool == "get_recommendations" and re.search(r"\b(upgrades?|downgrades?)\b", text, re.I):
        if parameters.get("recommendation_type") != "upgrades_downgrades":
            raise ValueError("The requested recommendation type was not preserved")
    if tool in _SEC_TOOLS:
        if re.search(rf"\b{_NUMBER_PATTERN}\s+quarters?\s+ago\b", text, re.I):
            raise ValueError("The requested filing period requires clarification")
        forms = _requested_forms(text)
        if re.search(r"\bquarterly\s+(?:sec\s+)?report\b", text, re.I):
            forms.add("10-Q")
        if len(forms) > 1 or (forms and resolve_sec_report_type(tool, parameters) not in forms):
            raise ValueError("The requested filing form was not preserved")
        years = set(re.findall(r"\b(?:19|20)\d{2}\b", text))
        latest = bool(re.search(r"\b(?:latest|most\s+recent|current)\b", text, re.I))
        quarter_matches = re.finditer(
            r"\b(?:Q([1-4])|quarter\s*([1-4])|(first|second|third|fourth)\s+quarter)\b", text, re.I
        )
        if len(years) > 1 or (years and str(parameters.get("year")) not in years):
            raise ValueError("The requested filing year was not preserved")
        if (years and latest) or (latest and parameters.get("year", "latest") != "latest"):
            raise ValueError("The requested filing recency was not preserved")
        quarters = {
            match[1] or match[2] or {"first": "1", "second": "2", "third": "3", "fourth": "4"}[match[3].lower()]
            for match in quarter_matches
        }
        if len(quarters) > 1 or (
            quarters and str(parameters.get("quarter", "")).upper().removeprefix("Q") not in quarters
        ):
            raise ValueError("The requested filing quarter was not preserved")


class TaskInjector:
    """
    Intelligent task injection service.
    
    Analyzes user requests and determines:
    1. If task already exists (duplicate)
    2. If we have capabilities (agents/tools)
    3. Where to insert (beginning, middle, end)
    4. What dependencies to set
    """
    
    def __init__(self, *, agent_capabilities: Dict[str, Dict[str, Any]]):
        logger.info("TaskInjector: Initializing GA agent factory")
        if not settings.apim_gateway_url and not settings.azure_ai_project_endpoint:
            raise ValueError(
                "TaskInjector requires Foundry configuration. Set APIM_GATEWAY_URL (+ APIM_AUDIENCE_SCOPE) "
                "or AZURE_AI_PROJECT_ENDPOINT"
            )
        # Keyless, stateless GA agent built by the shared Foundry/APIM factory (no remote agent creation).
        self._factory = MAFAgentFactory(settings)
        self._factory.register_agent_type(
            AgentDefinition(
                type_name="task_injector",
                description="Analyzes plan injection requests",
                system_prompt=(
                    "You are a task planning assistant. Analyze user requests for adding tasks to existing plans. "
                    "Output structured analysis including the action to take, reasoning, agents involved, "
                    "and dependencies."
                ),
                azure_name="financial_task_injector",
                model_role="specialist",
            )
        )
        self._agent = None
        self._prepared = False

        self.agent_capabilities = {
            name: {
                "tools": [tool for tool in info["tools"] if not tool.startswith("iq_")],
                "description": info["description"],
            }
            for name, info in agent_capabilities.items()
        }
    
    async def analyze_injection_request(
        self,
        task_request: str,
        objective: str,
        current_steps: List[Dict[str, Any]]
    ) -> Dict[str, Any]:
        """
        Analyze the task injection request using LLM.
        
        Args:
            task_request: User's request to add a task
            objective: Original plan objective
            current_steps: List of current steps in the plan
            
        Returns:
            Analysis result with action, message, position, etc.
        """
        logger.info("TaskInjector: Starting analysis", task_length=len(task_request), step_count=len(current_steps))
        
        # Build the analysis prompt
        logger.info("TaskInjector: Building analysis prompt")
        analysis_prompt = self._build_analysis_prompt(task_request, objective, current_steps)
        logger.info("TaskInjector: Prompt built", prompt_length=len(analysis_prompt))
        
        try:
            await self._ensure_agent_ready()
            logger.info("TaskInjector: Calling GA agent")
            response = await self._agent.run([Message("user", [analysis_prompt])])
            logger.info("TaskInjector: LLM response received", response_type=type(response).__name__)

            analysis_text = response.text
            logger.info("LLM analysis completed", analysis_length=len(analysis_text))
            
            # Parse the analysis
            logger.info("TaskInjector: Parsing LLM response")
            result = self._parse_analysis(analysis_text, current_steps)
            logger.info("TaskInjector: Parse complete", result_type=type(result).__name__, action=result.get('action'))
            return result
            
        except Exception as e:
            logger.error("Error in LLM analysis", error_type=type(e).__name__)
            return {
                "action": "unsupported",
                "message": "Unable to analyze the request. Check model access and backend logs.",
                "success": False
            }

    async def close(self) -> None:
        """Release the factory's clients and credential."""
        await self._factory.close()

    async def _ensure_agent_ready(self) -> None:
        """Build the stateless GA agent once."""
        if self._prepared:
            return
        await self._factory.prepare()
        self._agent = self._factory.create_chat_agent("task_injector", overrides={"temperature": 0.3, "max_tokens": 1000})
        self._prepared = True

    def _build_analysis_prompt(
        self,
        task_request: str,
        objective: str,
        current_steps: List[Dict[str, Any]]
    ) -> str:
        """Build the LLM prompt for task analysis."""
        # Format current steps
        steps_text = "\n".join([
            f"Step {step['order']}: {step['action']} (Agent: {step['agent']}, Status: {step['status']})"
            for step in sorted(current_steps, key=lambda x: x['order'])
        ])
        
        # Format available capabilities
        capabilities_text = "\n".join([
            f"- {agent}: {info['description']} (Tools: {', '.join(info['tools'])})"
            for agent, info in self.agent_capabilities.items()
        ])
        
        return f"""
OBJECTIVE: {objective}

CURRENT PLAN:
{steps_text}

AVAILABLE CAPABILITIES:
{capabilities_text}

USER REQUEST: "{task_request}"

ANALYSIS TASK:
Analyze if the user's request can be added to the plan. Provide your analysis in this EXACT format:

ACTION: [one of: DUPLICATE, UNSUPPORTED, ADD_BEGINNING, ADD_MIDDLE, ADD_END, CLARIFICATION]

REASONING: [Your reasoning for the action]

NEW_TASK: [If ACTION is ADD_*, describe the exact task to add]

AGENT: [If ACTION is ADD_*, specify which agent should handle it]

FUNCTION: [If ACTION is ADD_*, specify which tool/function to use]

PARAMETERS: [JSON object of the exact requested tool parameters; use a JSON array of objects for multiple agents]

INSERT_AFTER: [If ACTION is ADD_MIDDLE, specify the step number to insert after]

DEPENDENCIES: [If ACTION is ADD_*, list step numbers this task depends on, comma-separated, or "none"]

MESSAGE: [User-friendly message explaining the action]

RULES:
1. If the request is already covered in current steps, use ACTION: DUPLICATE
2. If we don't have the agent/tool for it, use ACTION: UNSUPPORTED
3. If it's a data gathering task, use ACTION: ADD_BEGINNING
4. If it's an analysis/synthesis task that needs previous data, use ACTION: ADD_MIDDLE or ADD_END
5. If request is unclear, use ACTION: CLARIFICATION

EXAMPLES:
- "get latest news" when news step exists → ACTION: DUPLICATE
- "execute a trade" when no trading agent → ACTION: UNSUPPORTED  
- "add stock prediction" when news exists → ACTION: ADD_END (depends on news)
- "get analyst recommendations" when no such step → ACTION: ADD_BEGINNING (data gathering)
"""
    
    def _parse_analysis(self, analysis_text: str, current_steps: List[Dict[str, Any]]) -> Dict[str, Any]:
        """Parse the LLM analysis response."""
        lines = analysis_text.strip().split('\n')
        result: Dict[str, Any] = {}
        
        for line in lines:
            if ':' in line:
                key, value = line.split(':', 1)
                key = key.strip().upper()
                value = value.strip()
                
                if key == 'ACTION':
                    placement = value.lower()
                    result['placement'] = placement
                    result['action'] = placement.replace('add_', '')
                elif key == 'REASONING':
                    result['reasoning'] = value
                elif key == 'NEW_TASK':
                    result['new_task'] = value
                elif key == 'AGENT':
                    result['agent'] = value
                elif key == 'FUNCTION':
                    result['function'] = value
                elif key == 'PARAMETERS':
                    try:
                        result['parameters'] = json.loads(value)
                    except (TypeError, ValueError):
                        raise ValueError("Injected parameters must be valid JSON") from None
                elif key == 'INSERT_AFTER':
                    try:
                        result['insert_after'] = int(value) if value.lower() != 'none' else None
                    except:
                        result['insert_after'] = None
                elif key == 'DEPENDENCIES':
                    if value.lower() == 'none':
                        result['dependencies'] = []
                    else:
                        try:
                            result['dependencies'] = [int(d.strip()) for d in value.split(',')]
                        except:
                            result['dependencies'] = []
                elif key == 'MESSAGE':
                    result['message'] = value
        
        # Map action to success/failure
        action = result.get('action', 'unsupported')
        if action in ['beginning', 'middle', 'end']:
            result['success'] = True
            result['action'] = 'added'
            result['placement'] = result.get('placement')
        elif action == 'duplicate':
            result['success'] = False
            result['message'] = result.get('message', 'This task is already in your plan.')
        elif action == 'unsupported':
            result['success'] = False
            result['message'] = result.get('message', 'This capability is not currently supported.')
        elif action == 'clarification':
            result['success'] = False
            result['action'] = 'clarification_needed'
            result['message'] = result.get('message', 'Could you provide more details about what you want?')
        
        logger.info("Parsed analysis", action=result.get('action'), success=result.get('success'))
        return result
    
    def create_new_step(
        self,
        analysis: Dict[str, Any],
        current_steps: List[Step],
        plan_id: str,
        session_id: str,
        user_id: str
    ) -> Tuple[List[Step], int]:
        """Create one or more new steps based on analysis output.

        Returns a tuple containing the list of new steps (ordered as inserted)
        and the position at which the first step should be inserted.
        """
        insert_position = self._determine_insert_position(analysis, current_steps)
        
        # Map dependencies from step numbers to step IDs
        dependency_ids = self._map_dependencies(analysis, current_steps)

        agents = self._normalize_agents(analysis.get('agent'))
        if not agents:
            raise ValueError("An injected step requires a reviewed agent and tool")
        tasks = self._normalize_tasks(analysis.get('new_task'), len(agents))
        functions = self._normalize_functions(analysis.get('function'), len(agents))
        request_text = str(analysis.get("request_text") or "")
        canonical_tools = {
            tool for info in self.agent_capabilities.values() for tool in info["tools"] if "_" in tool
        }
        named_tools = {
            tool for tool in canonical_tools
            if re.search(rf"(?<!\w){re.escape(tool)}(?!\w)", request_text, re.I)
        }
        named_tools.update(
            match.group(1).lower() for match in re.finditer(
                r"\b(?:use|using|call|invoke|tool|function)\s+(?:the\s+)?[`'\"]?"
                r"([a-z][a-z0-9]*(?:_[a-z0-9]+)+)(?!\w)",
                request_text, re.I,
            )
        )
        named_tools.update(
            match.group(1).lower() for match in re.finditer(
                r"(?<!\w)((?:get|form)_[a-z0-9_]+)(?!\w)", request_text, re.I
            )
        )
        if re.search(r"(?<!\w)iq_[a-z0-9_]+(?!\w)", request_text, re.I):
            raise ValueError("The requested IQ tool requires a reviewed source plan")
        if named_tools and not named_tools.issubset(set(functions)):
            raise ValueError("The requested tool selection was not preserved")
        forms = _requested_forms(request_text)
        for report_text in [request_text, *tasks]:
            if (
                (
                    (_REPORT_PERIOD.search(report_text) and _REPORT_DOCUMENT.search(report_text))
                    or (re.search(r"\bq[1-4]\b", report_text, re.I) and _QUARTER_REPORT.search(report_text))
                )
                and not _FILING_FORM.search(request_text)
                and not _FILING_FORM.search(report_text)
                and re.search(
                    r"\b(?:analy[sz]e|review|retrieve|read|fetch|get|examine|summari[sz]e|"
                    r"what|tell|describe|explain|inspect|investigate|find|show)\b",
                    report_text, re.I,
                )
            ):
                raise ValueError("The requested report source requires clarification")
        if forms and (len(forms) > 1 or not any(tool in _SEC_TOOLS for tool in functions)):
            raise ValueError("The requested filing form was not preserved")
        technical_request = re.search(r"\b(?:technical|indicators?|chart\s+patterns?)\b", request_text, re.I)
        if technical_request and (
            _TIME_UNIT.search(request_text) or _DAY_HORIZON.search(request_text)
            or _COMPACT_DURATION.search(request_text)
        ):
            if not any(tool in _TECHNICAL_TOOLS for tool in functions):
                raise ValueError("The requested technical horizon was not preserved")
        years = _requested_year_horizons(request_text)
        if years and not any(tool in {"get_financial_metrics", "get_historical_stock_prices"} for tool in functions):
            raise ValueError("The requested horizon was not preserved")
        financial_horizon = re.search(r"\b(financial|metrics|ratios)\b", request_text, re.I) and (
            years or re.search(r"\b(?:years?|yrs?|decade)\b", request_text, re.I)
        )
        if financial_horizon:
            if len(years) > 1 or "get_financial_metrics" not in functions:
                raise ValueError("The requested financial horizon was not preserved")
        raw_parameters = analysis.get("parameters", {})
        parameter_sets = raw_parameters if isinstance(raw_parameters, list) else [raw_parameters]
        if len(parameter_sets) != len(agents) or any(not isinstance(item, dict) for item in parameter_sets):
            raise ValueError("Each injected tool needs its own parameter object")

        new_steps: List[Step] = []
        previous_step_id: Optional[str] = None

        for index, agent_name in enumerate(agents):
            resolved_agent = self._resolve_agent(agent_name)
            capabilities = self.agent_capabilities.get(resolved_agent.value)
            if (
                not capabilities
                or not tasks[index].strip()
                or not functions[index]
                or functions[index] not in capabilities["tools"]
            ):
                raise ValueError("Injected step requires a known agent and its exact supported tool")
            if functions[index].startswith("iq_"):
                raise ValueError("IQ research requires a plan with explicitly reviewed source parameters")
            parameters = dict(parameter_sets[index])
            if set(parameters) - _PARAMETERS.get(functions[index], set()):
                raise ValueError("Injected tool has unsupported parameters")
            if functions[index] == "get_historical_stock_prices":
                parameters.setdefault("period", "1y")
                parameters.setdefault("interval", "1d")
            elif functions[index] == "get_financial_metrics":
                parameters.setdefault("years", 4)
            elif functions[index] == "get_recommendations":
                parameters.setdefault("recommendation_type", "recommendations")
            elif functions[index] in {"sec_filings", "form_10k", "form_10q"}:
                parameters.setdefault("year", "latest")
                parameters.setdefault("report_type", "10-Q" if functions[index] == "form_10q" else "10-K")
            validate_tool_parameters(functions[index], parameters)
            _validate_explicit_request(
                functions[index], parameters, f"{analysis.get('request_text', '')} {tasks[index]}"
            )
            step_dependencies = list(dependency_ids)
            if index > 0 and previous_step_id:
                step_dependencies.append(previous_step_id)

            step = Step(
                id=str(uuid.uuid4()),
                plan_id=plan_id,
                session_id=session_id,
                user_id=user_id,
                order=insert_position + index,
                action=tasks[index] if index < len(tasks) else tasks[-1],
                agent=resolved_agent,
                status=StepStatus.PLANNED,
                dependencies=step_dependencies,
                tools=[functions[index]],
                parameters=parameters,
                manually_injected=True,
                timestamp=datetime.utcnow(),
                data_type="step",
            )

            logger.info(
                "Created new step via injection",
                step_id=step.id,
                order=step.order,
                agent=step.agent.value,
                dependencies=len(step_dependencies),
                manually_injected=True,
            )

            new_steps.append(step)
            previous_step_id = step.id

        return new_steps, insert_position

    def _determine_insert_position(self, analysis: Dict[str, Any], current_steps: List[Step]) -> int:
        if analysis.get('insert_after') is not None:
            return analysis['insert_after'] + 1

        placement = (analysis.get('placement') or '').lower()
        if 'beginning' in placement:
            return 1

        if 'middle' in placement:
            midpoint = max(1, len(current_steps) // 2)
            return midpoint + 1

        if 'end' in placement:
            return len(current_steps) + 1

        if analysis.get('action') == 'added' and not current_steps:
            return 1

        return len(current_steps) + 1

    def _map_dependencies(self, analysis: Dict[str, Any], current_steps: List[Step]) -> List[str]:
        dependency_ids: List[str] = []
        if analysis.get('dependencies'):
            for dep_order in analysis['dependencies']:
                dep_step = next((s for s in current_steps if s.order == dep_order), None)
                if dep_step:
                    dependency_ids.append(dep_step.id)
        return dependency_ids

    def _normalize_agents(self, agent_field: Any) -> List[str]:
        if not agent_field:
            return []

        if isinstance(agent_field, list):
            raw_agents = agent_field
        else:
            cleaned = re.sub(r"\band\b", ",", str(agent_field), flags=re.IGNORECASE)
            raw_agents = re.split(r",|;|\n", cleaned)

        agents = [agent.strip() for agent in raw_agents if agent and agent.strip()]
        return agents

    def _normalize_tasks(self, task_field: Any, count: int) -> List[str]:
        if not task_field:
            return [""] * max(count, 1)

        if isinstance(task_field, list):
            tasks = [str(item).strip() for item in task_field if str(item).strip()]
        else:
            parts = re.split(r";|\n|\||\d+\.", str(task_field))
            tasks = [part.strip(" -") for part in parts if part.strip(" -")]

        if not tasks:
            tasks = [str(task_field).strip()]

        if len(tasks) == 1 and count > 1:
            and_splits = [segment.strip(" -") for segment in re.split(r"\band\b", tasks[0], flags=re.IGNORECASE) if segment.strip(" -")]
            if len(and_splits) >= count:
                tasks = and_splits

        while len(tasks) < count:
            tasks.append(tasks[-1])

        if len(tasks) > count:
            tasks = tasks[:count]

        return tasks

    def _normalize_functions(self, function_field: Any, count: int) -> List[str]:
        if not function_field:
            return [""] * count

        if isinstance(function_field, list):
            functions = [str(item).strip() for item in function_field if str(item).strip()]
        else:
            functions = [token.strip() for token in re.split(r",|;|\n", str(function_field)) if token.strip()]

        if not functions:
            functions = [""] * count

        while len(functions) < count:
            functions.append("")

        if len(functions) > count:
            functions = functions[:count]

        return functions

    def _resolve_agent(self, agent_name: str) -> AgentType:
        normalized = (agent_name or '').strip()
        if not normalized:
            return AgentType.GENERIC

        normalized = normalized.replace(" ", "_")
        if not normalized.endswith("_Agent"):
            normalized = f"{normalized}_Agent"

        for agent in AgentType:
            if agent.value.lower() == normalized.lower():
                return agent

        logger.warning("TaskInjector: Unknown agent, defaulting to Generic", agent_name=agent_name)
        return AgentType.GENERIC

"""HTTP routes of the Deep Research API - UNIT-TEST DOUBLES (see ``app_harness`` for what is real and what is not)."""

# Pytest fixtures (env, task_env, account) are imported by name from the shared harness and re-declared as test
# parameters; that is the intended pytest idiom, so ruff's F811 is suppressed for this module.
# ruff: noqa: F811

from __future__ import annotations

from datetime import datetime

import pytest
from app_harness import DEV_USER_ID, now_iso, put_execution, start_body, store_document, wire  # noqa: F401
from app_harness import env, task_env  # noqa: F401
from test_research_repository import account, run_doc, session_doc, STATE  # noqa: F401

from app import main as main_module


# --------------------------------------------------------------------------- authentication

PROTECTED = [
    ("get", "/api/documents/available"),
    ("get", "/api/research/status/x"),
    ("get", "/api/research/list"),
    ("get", "/api/sessions"),
    ("get", "/api/files/documents"),
]


@pytest.mark.parametrize(("method", "path"), PROTECTED)
def test_protected_routes_demand_a_bearer_token(env, method, path):
    response = getattr(env.client, method)(path)
    assert response.status_code == 401
    assert response.json()["detail"] == "Authentication required (missing_bearer_token)"


def test_start_and_export_demand_a_bearer_token(env):
    assert env.client.post("/api/research/start", json=start_body()).status_code == 401
    assert env.client.post("/api/export/markdown", json={"execution_id": "x"}).status_code == 401


@pytest.mark.parametrize("path", ["/health", "/api", "/api/models/deployments", "/api/models/config", "/api/models/for-depth/quick"])
def test_public_routes_need_no_token(env, path):
    assert env.client.get(path).status_code == 200


# --------------------------------------------------------------------------- service routes


def test_health_reports_component_state(env, dev_auth):
    body = env.client.get("/health").json()
    assert body["status"] == "healthy"
    assert body["workflow_engine"] == "ready"
    assert body["components"] == {
        "model_runtime": "ready",
        "persistence": "configured",
        "web_search": "disabled",
        "document_upload": "configured",
    }


def test_health_reports_unavailable_components(env, monkeypatch):
    monkeypatch.setattr(main_module, "research_runtime", None)
    monkeypatch.setattr(main_module, "repository", None)
    monkeypatch.setattr(main_module, "file_handler", None)
    body = env.client.get("/health").json()
    assert body["workflow_engine"] == "initializing"
    assert body["components"]["model_runtime"] == "unavailable"
    assert body["components"]["persistence"] == "unavailable"
    assert body["components"]["document_upload"] == "unavailable"


def test_root_api_banner(env):
    body = env.client.get("/api").json()
    assert body["version"] == "2.0.0"
    assert body["framework"] == "Microsoft Agent Framework (GA)"


def test_workflow_info_describes_the_ga_graph_without_enforced_timeouts(env):
    info = env.client.get("/api/workflow/info").json()
    assert info["total_tasks"] == 7
    assert info["timeout"] == 0
    assert set(info["execution_modes"]) == {"workflow", "code", "maf-workflow"}
    ids = [task["id"] for task in info["tasks"]]
    assert ids == ["planner", "researcher_0", "researcher_1", "researcher_2", "synthesizer", "reviewer", "summarizer"]
    assert all(task["timeout"] == 0 for task in info["tasks"])
    assert "yaml" not in str(info).lower()


def test_workflow_info_503_when_services_are_missing(env, monkeypatch):
    monkeypatch.setattr(main_module, "research_runtime", None)
    response = env.client.get("/api/workflow/info")
    assert response.status_code == 503
    assert response.json()["detail"] == "Research services are not initialized"


def test_model_routes_serve_the_alias_catalog(env):
    deployments = env.client.get("/api/models/deployments").json()
    names = {m["deployment_name"] for m in deployments["chat_models"]}
    assert "gpt-5.4-mini" in names
    assert deployments["total_deployments"] == len(deployments["chat_models"])
    assert deployments["account_info"]["source"] == "accelerator model-role aliases"
    assert deployments["embedding_models"] == []

    config = env.client.get("/api/models/config").json()
    assert set(config["depth_configs"]) == {"quick", "standard", "comprehensive", "exhaustive"}
    assert config["available_chat_models"] == deployments["chat_models"]

    depth = env.client.get("/api/models/for-depth/quick").json()
    assert depth["depth"] == "quick"
    assert depth["deployment_name"]
    assert "max_tokens" in depth


def test_model_routes_503_without_a_runtime_and_invalid_depth_is_checked_first(env, monkeypatch):
    monkeypatch.setattr(main_module, "research_runtime", None)
    assert env.client.get("/api/models/deployments").status_code == 503
    assert env.client.get("/api/models/config").status_code == 503
    assert env.client.get("/api/models/for-depth/quick").status_code == 503
    assert env.client.get("/api/models/for-depth/nope").status_code == 400


# --------------------------------------------------------------------------- documents


def test_available_documents_lists_only_the_callers_processed_documents(env, dev_auth):
    env.call(store_document, env, file_id="doc-mine", user=DEV_USER_ID, filename="mine.txt")
    env.call(store_document, env, file_id="doc-theirs", user="someone-else", session="s-other", filename="theirs.txt")
    body = env.client.get("/api/documents/available").json()
    assert body["success"] is True
    assert body["count"] == 1
    assert [d["id"] for d in body["documents"]] == ["doc-mine"]
    assert "file_path" not in body["documents"][0]


def test_available_documents_503_without_the_service(env, dev_auth, monkeypatch):
    monkeypatch.setattr(main_module, "doc_research_service", None)
    response = env.client.get("/api/documents/available")
    assert response.status_code == 503
    assert response.json()["detail"] == "Document research service not initialized"


# --------------------------------------------------------------------------- start


def test_start_validates_the_request_before_anything_runs(env, dev_auth):
    post = env.client.post
    cases = [
        (start_body(execution_mode="yaml"), "Unknown execution_mode (expected workflow, maf-workflow or code)"),
        (start_body(depth="deepest"), "Unknown depth (expected quick, standard, comprehensive or exhaustive)"),
        (start_body(topic="   "), "A research topic is required"),
        (start_body(session_id="bad session id!"), "Invalid session_id"),
        (start_body(model_deployment="not-a-model"), "Unknown model_deployment (see /api/models/deployments for the available models)"),
        (start_body(document_ids=["missing-doc"]), "1 of 1 selected documents are not available"),
    ]
    for body, detail in cases:
        response = post("/api/research/start", json=body)
        assert response.status_code == 400, body
        assert response.json()["detail"] == detail
    assert env.scheduled.graph == [] and env.scheduled.code == []
    assert main_module.active_executions == {}
    assert env.state_docs("research_run") == []


def test_start_503_when_the_model_runtime_is_missing(env, dev_auth, monkeypatch):
    monkeypatch.setattr(main_module, "research_runtime", None)
    response = env.client.post("/api/research/start", json=start_body())
    assert response.status_code == 503
    assert response.json()["detail"] == "Research model access is not configured"


def test_start_graph_mode_records_the_execution_and_a_pending_run(env, dev_auth):
    response = env.client.post("/api/research/start", json=start_body(execution_mode="workflow"))
    assert response.status_code == 200
    body = response.json()
    execution_id = body["execution_id"]
    assert body["status"] == "running"
    assert body["execution_mode"] == "workflow"
    assert body["orchestration_pattern"].startswith("Graph-based")
    # The topic is never echoed back in the message.
    assert "grid-scale" not in body["message"].lower()

    record = main_module.active_executions[execution_id]
    assert record["user_id"] == DEV_USER_ID
    assert record["metadata"]["framework"] == "Microsoft Agent Framework (GA)"
    assert record["metadata"]["execution_mode"] == "workflow"

    # The background task received the graph arguments, with the depth-derived source budget.
    assert env.scheduled.code == []
    (args,) = env.scheduled.graph
    assert args[0] == execution_id
    assert args[1] == "Market structure of grid-scale storage"
    assert args[2] == main_module.DEPTH_CONFIGS["quick"]["max_sources"]

    (run,) = env.state_docs("research_run")
    assert run["run_id"] == execution_id
    assert run["status"] == "pending"
    assert run["user_id"] == DEV_USER_ID
    assert run["execution_mode"] == "workflow"
    # A session was created for the caller.
    assert [d["session_id"] for d in env.state_docs("session")] == [run["session_id"]]


def test_start_code_mode_schedules_the_code_pipeline(env, dev_auth):
    response = env.client.post("/api/research/start", json=start_body(execution_mode="code", max_sources=3))
    assert response.status_code == 200
    body = response.json()
    assert body["orchestration_pattern"] == "Hybrid (Sequential → Concurrent → Sequential)"
    assert env.scheduled.graph == []
    (args,) = env.scheduled.code
    assert len(args) == 9
    assert args[0] == body["execution_id"]
    assert args[1] is env.registry and args[2] is env.orchestrator
    # topic, depth, the request's own max_sources, include_citations
    assert args[3:7] == ("Market structure of grid-scale storage", "quick", 3, True)
    assert args[7] is None and args[8] is None  # no documents, no model override


def test_start_accepts_a_known_model_deployment_case_insensitively(env, dev_auth):
    response = env.client.post("/api/research/start", json=start_body(model_deployment="GPT-5.4-MINI"))
    assert response.status_code == 200
    # Passed through as typed; the runtime maps it to a role case-insensitively.
    assert env.scheduled.graph[0][4] == "GPT-5.4-MINI"
    assert env.runtime.role_for_deployment("GPT-5.4-MINI").value == "fast"


def test_start_refuses_a_foreign_session(env, dev_auth):
    env.account.seed(STATE, session_doc("s-foreign", user="someone-else"))
    response = env.client.post("/api/research/start", json=start_body(session_id="s-foreign"))
    assert response.status_code == 403
    assert response.json()["detail"] == "Access denied"
    assert env.scheduled.graph == []
    assert main_module.active_executions == {}


def test_start_reuses_the_callers_own_session_and_selected_documents(env, dev_auth):
    env.account.seed(STATE, session_doc("s-mine", user=DEV_USER_ID))
    env.call(store_document, env, file_id="doc-a", user=DEV_USER_ID)
    response = env.client.post(
        "/api/research/start",
        json=start_body(session_id="s-mine", document_ids=["doc-a", "doc-a"], execution_mode="maf-workflow"),
    )
    assert response.status_code == 200, response.text
    (args,) = env.scheduled.graph
    context = args[3]
    assert context["documents_requested"] == 1 and context["documents_loaded"] == 1
    assert context["document_sources"][0]["file_id"] == "doc-a"
    (run,) = env.state_docs("research_run")
    assert run["session_id"] == "s-mine"


def test_start_without_persistence_still_runs_but_records_no_run(env, dev_auth, monkeypatch):
    monkeypatch.setattr(main_module, "repository", None)
    response = env.client.post("/api/research/start", json=start_body())
    assert response.status_code == 200
    record = main_module.active_executions[response.json()["execution_id"]]
    assert record["run_id"] is None
    assert env.state_docs("research_run") == []


# --------------------------------------------------------------------------- status / list ownership


def test_status_of_an_active_execution_belongs_to_its_owner(env, dev_auth):
    put_execution("exec-mine", status="completed", results={"final_report": "# R"}, progress=100.0)
    put_execution("exec-theirs", user="someone-else")
    mine = env.client.get("/api/research/status/exec-mine").json()
    assert mine["status"] == "completed"
    assert mine["result"] == {"final_report": "# R"}
    assert env.client.get("/api/research/status/exec-theirs").status_code == 404
    assert env.client.get("/api/research/status/never-heard-of").status_code == 404


def test_status_of_an_execution_without_an_owner_is_not_served(env, dev_auth):
    put_execution("exec-ownerless", user=None)
    assert env.client.get("/api/research/status/exec-ownerless").status_code == 404


def test_status_rehydrates_a_persisted_run(env, dev_auth):
    env.account.seed(
        STATE,
        run_doc(
            "run-1", session="s1", user=DEV_USER_ID, topic="Persisted topic", status="completed",
            research_report="# Final", summary="Short summary", orchestration_pattern="Graph-based",
            framework="Microsoft Agent Framework (GA)", progress=100.0,
        ),
    )
    body = env.client.get("/api/research/status/run-1").json()
    assert body["status"] == "completed"
    assert body["result"]["final_report"] == "# Final"
    assert body["result"]["executive_summary"] == "Short summary"
    assert body["metadata"]["orchestration_pattern"] == "Graph-based"


def test_status_of_a_persisted_failed_run_has_the_error_and_no_result(env, dev_auth):
    env.account.seed(
        STATE,
        run_doc("run-f", session="s1", user=DEV_USER_ID, status="failed", error_message="The workflow produced no report"),
    )
    body = env.client.get("/api/research/status/run-f").json()
    assert body["status"] == "failed"
    assert body["result"] is None
    assert body["error"] == "The workflow produced no report"


def test_status_of_a_foreign_persisted_run_is_404(env, dev_auth):
    env.account.seed(STATE, run_doc("run-x", session="s9", user="someone-else"))
    assert env.client.get("/api/research/status/run-x").status_code == 404


def test_status_503_when_history_cannot_be_read(env, dev_auth, monkeypatch):
    async def broken(*args, **kwargs):
        raise main_module.PersistenceUnavailableError("down")

    monkeypatch.setattr(main_module.repository, "get_run", broken)
    response = env.client.get("/api/research/status/run-1")
    assert response.status_code == 503
    assert response.json()["detail"] == "Research history is temporarily unavailable"


def test_list_returns_the_callers_recent_runs_only(env, dev_auth):
    put_execution("exec-live", topic="Live topic")
    put_execution("exec-theirs", user="someone-else", topic="Hidden topic")
    put_execution("run-recent", topic="Active copy")
    env.account.seed(STATE, run_doc("run-recent", user=DEV_USER_ID, topic="Persisted copy", started_at=now_iso()))
    env.account.seed(STATE, run_doc("run-other", user=DEV_USER_ID, topic="Persisted topic", started_at=now_iso()))
    env.account.seed(STATE, run_doc("run-old", user=DEV_USER_ID, topic="Old topic"))  # started long ago
    env.account.seed(STATE, run_doc("run-foreign", user="someone-else", topic="Foreign topic", started_at=now_iso()))
    body = env.client.get("/api/research/list").json()
    by_id = {item["execution_id"]: item for item in body["executions"]}
    # Active runs of the caller, plus the caller's persisted runs of the last 24 hours (an active run once).
    assert set(by_id) == {"exec-live", "run-recent", "run-other"}
    assert len(body["executions"]) == 3
    assert by_id["run-recent"]["topic"] == "Active copy"
    assert by_id["run-other"]["topic"] == "Persisted topic"
    assert by_id["run-other"]["status"] == "completed"
    datetime.fromisoformat(by_id["run-other"]["start_time"])  # serialised as an ISO-8601 string


def test_list_survives_a_persistence_failure(env, dev_auth, monkeypatch):
    put_execution("exec-live", topic="Live topic")

    async def broken(*args, **kwargs):
        raise RuntimeError("secret provider text")

    monkeypatch.setattr(main_module.repository, "get_recent_runs", broken)
    body = env.client.get("/api/research/list").json()
    assert [item["execution_id"] for item in body["executions"]] == ["exec-live"]


# --------------------------------------------------------------------------- export


def test_export_validates_the_format_and_ownership(env, dev_auth):
    put_execution("exec-theirs", user="someone-else", results={"final_report": "# Secret"})
    put_execution("exec-empty")
    post = env.client.post
    response = post("/api/export/docx", json={"execution_id": "exec-empty"})
    assert response.status_code == 400
    assert response.json()["detail"] == "Invalid format. Must be one of: markdown, pdf, html"
    assert post("/api/export/markdown", json={"execution_id": "exec-theirs"}).status_code == 404
    assert post("/api/export/markdown", json={"execution_id": "never-heard-of"}).status_code == 404
    response = post("/api/export/markdown", json={"execution_id": "exec-empty"})
    assert response.status_code == 404
    assert response.json()["detail"] == "No report content found for this execution"


@pytest.mark.parametrize(("fmt", "media", "suffix"), [("markdown", "text/markdown", ".md"), ("html", "text/html", ".html"), ("pdf", "application/pdf", ".pdf")])
def test_export_sends_the_report_with_a_safe_filename_and_cleans_up(env, dev_auth, fmt, media, suffix):
    topic = 'Quarterly "outlook" / <script>alert(1)</script>\nsecond line ' + "x" * 200
    put_execution(
        "exec-ok", topic=topic, status="completed",
        results={"final_report": "# Title\n\nBody with [1] cited.\n\n## Sources\n\n[1] Report\n"},
    )
    service = main_module.get_export_service()
    before = set(service.export_dir.iterdir())
    response = env.client.post(f"/api/export/{fmt}", json={"execution_id": "exec-ok", "include_metadata": True})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith(media)
    disposition = response.headers["content-disposition"]
    filename = disposition.split("filename=")[1].strip('"')
    assert filename.endswith(suffix)
    assert all(ch.isalnum() or ch in "_-." for ch in filename)
    assert len(filename) <= 85
    assert response.content
    # The temporary file is removed once it has been sent.
    assert set(service.export_dir.iterdir()) == before


def test_export_of_a_persisted_run_uses_its_stored_report(env, dev_auth):
    env.account.seed(
        STATE, run_doc("run-e", user=DEV_USER_ID, topic="Stored topic", research_report="# Stored report\n\nText.")
    )
    response = env.client.post("/api/export/markdown", json={"execution_id": "run-e"})
    assert response.status_code == 200
    assert b"Stored report" in response.content


def test_export_failure_is_content_free(env, dev_auth, monkeypatch):
    put_execution("exec-ok", results={"final_report": "# R"})

    class Boom:
        async def export_markdown(self, **kwargs):
            raise RuntimeError("provider says: internal path C:/secret")

    monkeypatch.setattr(main_module, "get_export_service", lambda: Boom())
    response = env.client.post("/api/export/markdown", json={"execution_id": "exec-ok"})
    assert response.status_code == 500
    assert response.json()["detail"] == "Export failed"

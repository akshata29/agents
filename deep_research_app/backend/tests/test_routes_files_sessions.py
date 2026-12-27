"""File-upload and session-history routers - UNIT-TEST DOUBLES (see ``app_harness``).

Real here: the routers, the shared authentication dependency, ``FileHandler`` and ``ResearchRepository``.
Doubles: Cosmos (in-memory fake store), Blob Storage (in-memory) and Document Intelligence (never reached by a
``.txt`` upload, which is decoded locally). Nothing here exercises an Azure service.
"""

# Pytest fixtures (env, task_env, account) are imported by name from the shared harness and re-declared as test
# parameters; that is the intended pytest idiom, so ruff's F811 is suppressed for this module.
# ruff: noqa: F811

from __future__ import annotations

import pytest
from app_harness import DEV_USER_ID, store_document
from app_harness import env, task_env  # noqa: F401 - fixtures
from azure.core.exceptions import ServiceRequestError
from test_file_services import CONTAINER
from test_research_repository import STATE, account, file_doc, run_doc, session_doc  # noqa: F401

from app import main as main_module
from app.routers import files as files_router
from app.services.file_handler import FileHandler

SESSION = "s-upload"


def _files(*items):
    """``files=`` argument of the multipart client: ``(name, bytes)`` pairs."""
    return [("files", (name, data, "text/plain")) for name, data in items]


def _upload_ok(env, name="notes.txt", text="Grid storage revenue grew 12% [source: uploaded]", session=SESSION, **form):
    response = env.client.post(
        "/api/files/upload", files=_files((name, text.encode("utf-8"))), data={"session_id": session, **form}
    )
    assert response.status_code == 201, response.text
    return response.json()


# =========================================================================== uploads


def test_upload_stores_the_document_and_processes_it_in_the_background(env, dev_auth):
    body = _upload_ok(env)
    assert body["success"] is True
    assert body["message"] == "Successfully uploaded 1 file(s). Processing in background."
    (uploaded,) = body["files"]
    # Storage internals are not part of the client contract.
    assert "file_path" not in uploaded and "markdown_path" not in uploaded
    assert uploaded["filename"] == "notes.txt"
    assert uploaded["user_id"] == DEV_USER_ID and uploaded["session_id"] == SESSION
    file_id = uploaded["id"]
    assert file_id.startswith("doc-")

    # The (real) background task has run by the time the response returned: original + extracted markdown stored.
    assert (CONTAINER, f"{SESSION}/{file_id}.txt") in env.blobs.blobs
    assert (CONTAINER, f"{SESSION}/{file_id}.extracted.md") in env.blobs.blobs
    (stored,) = env.state_docs("document")
    assert stored["processing_status"] == "completed"
    assert stored["user_id"] == DEV_USER_ID

    listed = env.client.get("/api/files/documents", params={"session_id": SESSION}).json()
    assert [d["id"] for d in listed] == [file_id]
    assert "file_path" not in listed[0] and "markdown_path" not in listed[0]
    one = env.client.get(f"/api/files/documents/{file_id}")
    assert one.status_code == 200 and one.json()["processing_status"] == "completed"
    assert "file_path" not in one.json() and "markdown_path" not in one.json()
    content = env.client.get(f"/api/files/documents/{file_id}/content").json()
    assert content == {"file_id": file_id, "content": "Grid storage revenue grew 12% [source: uploaded]"}


def test_upload_owner_is_the_principal_and_not_the_client_supplied_user(env, dev_auth):
    body = _upload_ok(env, user_id="someone-else")
    assert body["files"][0]["user_id"] == DEV_USER_ID
    # The client-supplied user id cannot be used to read another user's documents either.
    assert len(env.client.get("/api/files/documents", params={"user_id": "someone-else"}).json()) == 1


def test_upload_into_a_foreign_session_is_refused_and_stores_nothing(env, dev_auth):
    env.account.seed(STATE, session_doc("s-foreign", user="someone-else"))
    response = env.client.post(
        "/api/files/upload", files=_files(("a.txt", b"hello")), data={"session_id": "s-foreign"}
    )
    assert response.status_code == 403
    assert response.json()["detail"] == "Access denied"
    assert env.blobs.blobs == {}
    assert env.state_docs("document") == []


def test_upload_rejects_bad_input_before_storing_anything(env, dev_auth):
    post = env.client.post

    response = post("/api/files/upload", files=_files(("a.txt", b"x")), data={"session_id": "bad session!"})
    assert response.status_code == 422
    assert response.json()["detail"] == "Invalid session id"

    many = _files(*((f"f{n}.txt", b"x") for n in range(11)))
    response = post("/api/files/upload", files=many, data={"session_id": SESSION})
    assert response.status_code == 400
    assert response.json()["detail"] == "Maximum 10 files allowed per upload"

    # One unsupported file fails the whole request, so the supported one is not stored either.
    response = post("/api/files/upload", files=_files(("ok.txt", b"x"), ("bad.exe", b"x")), data={"session_id": SESSION})
    assert response.status_code == 400
    assert response.json()["detail"] == "Unsupported file type: .exe"

    assert post("/api/files/upload", data={"session_id": SESSION}).status_code == 422  # no files at all

    assert env.blobs.blobs == {}
    assert env.state_docs("document") == []


def test_upload_errors_never_echo_the_file_name(env, dev_auth):
    secret_name = "Q3-acquisition-of-ACME-confidential.exe"
    response = env.client.post(
        "/api/files/upload", files=_files((secret_name, b"x")), data={"session_id": SESSION}
    )
    assert response.status_code == 400
    assert "ACME" not in response.text and "confidential" not in response.text


def test_upload_503_when_storage_is_not_configured(env, dev_auth, monkeypatch):
    unconfigured = FileHandler(repository=env.repository, azure_blob_storage_name=None, azure_storage_container=CONTAINER)
    monkeypatch.setattr(files_router, "_file_handler", unconfigured)
    response = env.client.post("/api/files/upload", files=_files(("a.txt", b"x")), data={"session_id": SESSION})
    assert response.status_code == 503
    assert response.json()["detail"] == "Document storage is not configured"

    monkeypatch.setattr(files_router, "_file_handler", None)
    response = env.client.get("/api/files/documents")
    assert response.status_code == 503
    assert response.json()["detail"] == "File handler not initialized"


def test_failed_extraction_is_recorded_without_provider_text(env, dev_auth, monkeypatch):
    async def explode(metadata, content):
        raise RuntimeError("provider says SECRET-DETAIL for my-private-file")

    monkeypatch.setattr(env.doc_intelligence, "process_document", explode)
    body = _upload_ok(env)
    file_id = body["files"][0]["id"]
    stored = env.client.get(f"/api/files/documents/{file_id}").json()
    assert stored["processing_status"] == "failed"
    assert stored["error_message"] == "Document processing failed (RuntimeError)"
    assert "SECRET-DETAIL" not in str(stored) and "private-file" not in str(stored)
    # A failed document is not offered for research.
    assert env.client.get("/api/files/documents").json() == []
    assert env.client.get("/api/documents/available").json()["count"] == 0


def test_a_document_without_extractable_text_fails_with_a_clear_message(env, dev_auth):
    body = _upload_ok(env, name="blank.txt", text="   \n  ")
    stored = env.client.get(f"/api/files/documents/{body['files'][0]['id']}").json()
    assert stored["processing_status"] == "failed"
    assert stored["error_message"] == "No text could be extracted from the document"
    content = env.client.get(f"/api/files/documents/{body['files'][0]['id']}/content")
    assert content.status_code == 404
    assert content.json()["detail"] == "Document content not found or not yet processed"


@pytest.mark.asyncio
async def test_background_processing_of_a_vanished_document_is_a_logged_no_op(task_env):
    await files_router.process_document_background("doc-gone", task_env.file_handler, task_env.doc_intelligence)
    assert task_env.state_docs("document") == []


# =========================================================================== document ownership


def test_documents_are_scoped_to_their_owner(env, dev_auth):
    env.call(store_document, env, file_id="doc-mine", user=DEV_USER_ID, session="s-mine")
    env.call(store_document, env, file_id="doc-theirs", user="someone-else", session="s-theirs")
    get = env.client.get
    assert [d["id"] for d in get("/api/files/documents").json()] == ["doc-mine"]
    assert get("/api/files/documents/doc-mine").status_code == 200
    for path in ("/api/files/documents/doc-theirs", "/api/files/documents/doc-theirs/content"):
        response = get(path)
        assert response.status_code == 403
        assert response.json()["detail"] == "Access denied"
    missing = get("/api/files/documents/doc-missing")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Document not found"
    assert get("/api/files/documents", params={"session_id": "bad session!"}).status_code == 422


def test_document_routes_demand_a_token(env):
    assert env.client.get("/api/files/documents/anything").status_code == 401
    assert env.client.get("/api/files/documents/anything/content").status_code == 401
    response = env.client.post("/api/files/upload", files=_files(("a.txt", b"x")), data={"session_id": SESSION})
    assert response.status_code == 401


# =========================================================================== sessions


def test_sessions_routes_demand_a_token(env):
    assert env.client.post("/api/sessions/create").status_code == 401
    assert env.client.get("/api/sessions/s1").status_code == 401
    assert env.client.delete("/api/sessions/s1").status_code == 401


def test_create_session_belongs_to_the_caller(env, dev_auth):
    response = env.client.post("/api/sessions/create")
    assert response.status_code == 200
    body = response.json()
    assert body["user_id"] == DEV_USER_ID
    assert body["id"] == f"session:{body['session_id']}"
    (stored,) = env.state_docs("session")
    assert stored["session_id"] == body["session_id"] and stored["user_id"] == DEV_USER_ID
    assert env.client.get(f"/api/sessions/{body['session_id']}").status_code == 200


def test_list_sessions_is_enriched_and_scoped(env, dev_auth):
    env.account.seed(STATE, session_doc("s-mine", user=DEV_USER_ID, t=1), session_doc("s-theirs", user="someone-else"))
    env.account.seed(
        STATE,
        run_doc("r-old", session="s-mine", user=DEV_USER_ID, t=2, topic="Older topic", execution_time=10.0,
                sources_analyzed=3),
        run_doc("r-new", session="s-mine", user=DEV_USER_ID, t=5, topic="Newer topic", execution_time=20.5,
                sources_analyzed=4, depth="quick", execution_mode="maf-workflow"),
    )
    body = env.client.get("/api/sessions").json()
    assert [s["session_id"] for s in body] == ["s-mine"]
    (mine,) = body
    assert mine["latest_topic"] == "Newer topic"
    assert mine["latest_depth"] == "quick" and mine["latest_execution_mode"] == "maf-workflow"
    assert mine["run_count"] == 2
    assert mine["total_execution_time"] == 30.5
    assert mine["total_sources_analyzed"] == 7
    assert env.client.get("/api/sessions", params={"limit": 0}).status_code == 422
    assert env.client.get("/api/sessions", params={"limit": 201}).status_code == 422


def test_static_history_routes_are_not_shadowed_by_the_session_id_routes(env, dev_auth):
    env.account.seed(
        STATE,
        session_doc("s-mine", user=DEV_USER_ID),
        run_doc("r1", session="s-mine", user=DEV_USER_ID, topic="runs", t=1, research_report="# R"),
        run_doc("r2", session="s-mine", user="someone-else", topic="runs", t=2),
    )
    by_topic = env.client.get("/api/sessions/topic/runs").json()
    assert [r["run_id"] for r in by_topic] == ["r1"]
    assert by_topic[0]["has_report"] is True
    history = env.client.get("/api/sessions/user/history").json()
    assert [r["run_id"] for r in history] == ["r1"]
    datetime_text = history[0]["started_at"]
    assert "T" in datetime_text  # ISO-8601
    # ``runs`` is just a (missing) session id here.
    missing = env.client.get("/api/sessions/runs")
    assert missing.status_code == 404
    assert missing.json()["detail"] == "Session not found"


def test_session_detail_ownership(env, dev_auth):
    env.account.seed(STATE, session_doc("s-mine", user=DEV_USER_ID), session_doc("s-theirs", user="someone-else"))
    get = env.client.get
    assert get("/api/sessions/s-mine").json()["session_id"] == "s-mine"
    foreign = get("/api/sessions/s-theirs")
    assert foreign.status_code == 403 and foreign.json()["detail"] == "Access denied"
    assert get("/api/sessions/s-theirs/runs").status_code == 403
    assert get("/api/sessions/s-nobody").status_code == 404


def test_run_details_are_checked_against_session_and_owner(env, dev_auth):
    env.account.seed(
        STATE,
        session_doc("s-mine", user=DEV_USER_ID),
        session_doc("s-other", user=DEV_USER_ID),
        run_doc("r-mine", session="s-mine", user=DEV_USER_ID, research_report="# Report"),
        run_doc("r-foreign-owner", session="s-mine", user="someone-else"),
    )
    get = env.client.get
    ok = get("/api/sessions/s-mine/runs/r-mine")
    assert ok.status_code == 200 and ok.json()["research_report"] == "# Report"
    assert "r-mine" in {r["run_id"] for r in get("/api/sessions/s-mine/runs").json()}
    wrong_session = get("/api/sessions/s-other/runs/r-mine")
    assert wrong_session.status_code == 404
    assert wrong_session.json()["detail"] == "Run not found in this session"
    missing = get("/api/sessions/s-mine/runs/r-none")
    assert missing.status_code == 404 and missing.json()["detail"] == "Run not found"
    foreign = get("/api/sessions/s-mine/runs/r-foreign-owner")
    assert foreign.status_code == 403 and foreign.json()["detail"] == "Access denied"


def test_delete_session_removes_runs_documents_and_stored_files(env, dev_auth):
    env.account.seed(
        STATE,
        session_doc("s-del", user=DEV_USER_ID),
        run_doc("r1", session="s-del", user=DEV_USER_ID),
        session_doc("s-keep", user=DEV_USER_ID),
        run_doc("r-keep", session="s-keep", user=DEV_USER_ID),
    )
    env.call(store_document, env, file_id="doc-del", user=DEV_USER_ID, session="s-del")
    env.call(store_document, env, file_id="doc-keep", user=DEV_USER_ID, session="s-keep")
    assert any(name.startswith("s-del/") for _, name in env.blobs.blobs)

    response = env.client.delete("/api/sessions/s-del")
    assert response.status_code == 200
    assert response.json() == {"message": "Session s-del deleted successfully"}

    remaining = {(d["data_type"], d.get("session_id")) for d in env.state_docs()}
    assert all(session != "s-del" for _, session in remaining)
    assert ("research_run", "s-keep") in remaining and ("session", "s-keep") in remaining
    assert not any(name.startswith("s-del/") for _, name in env.blobs.blobs)
    assert any(name.startswith("s-keep/") for _, name in env.blobs.blobs)
    assert env.client.get("/api/sessions/s-del").status_code == 404


def test_delete_of_a_foreign_session_changes_nothing(env, dev_auth):
    env.account.seed(
        STATE, session_doc("s-theirs", user="someone-else"), run_doc("r1", session="s-theirs", user="someone-else")
    )
    before = list(env.state_docs())
    response = env.client.delete("/api/sessions/s-theirs")
    assert response.status_code == 403
    assert env.state_docs() == before
    assert env.client.delete("/api/sessions/s-nobody").status_code == 404


def test_session_routes_503_without_persistence(env, dev_auth):
    main_module.app.state.research_repository = None
    for method, path in (("get", "/api/sessions"), ("post", "/api/sessions/create"), ("get", "/api/sessions/s1")):
        response = getattr(env.client, method)(path)
        assert response.status_code == 503
        assert response.json()["detail"] == "Persistence is not configured"


def test_session_failures_are_translated_to_fixed_content_free_errors(env, dev_auth, monkeypatch):
    async def azure_down(*args, **kwargs):
        raise ServiceRequestError("cosmos at private-host unreachable")

    async def explode(*args, **kwargs):
        raise RuntimeError("topic text: acquisition of ACME")

    monkeypatch.setattr(env.repository, "get_session", azure_down)
    response = env.client.get("/api/sessions/s1")
    assert response.status_code == 503
    assert response.json()["detail"] == "Persistence is temporarily unavailable"
    assert "private-host" not in response.text

    monkeypatch.setattr(env.repository, "get_session", explode)
    response = env.client.get("/api/sessions/s1")
    assert response.status_code == 500
    assert response.json()["detail"] == "Failed to retrieve session"
    assert "ACME" not in response.text

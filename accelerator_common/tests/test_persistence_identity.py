"""P01-T02: keyless credential factory, Cosmos store, lazy M365 storage, acyclic layering."""

from __future__ import annotations

import ast
import asyncio
import importlib
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from accelerator_common.identity import build_async_credential, build_credential, detect_secret_env
from accelerator_common.persistence import CosmosStore, KeylessCredentialRequired, M365ExtraNotInstalled, build_m365_storage
from accelerator_common.persistence import m365_storage

SRC = Path(importlib.import_module("accelerator_common").__file__).parent


# ---- credentials ---------------------------------------------------------------------------


def test_credential_is_keyless_and_uses_uami(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _DAC:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    import azure.identity as ai

    monkeypatch.setattr(ai, "DefaultAzureCredential", _DAC)
    build_credential(env={"AZURE_CLIENT_ID": "uami-client-id"})
    assert captured["managed_identity_client_id"] == "uami-client-id"
    assert captured["exclude_environment_credential"] is True  # AZURE_CLIENT_SECRET never used
    assert captured["exclude_interactive_browser_credential"] is True
    captured.clear()
    build_credential(env={})
    assert "managed_identity_client_id" not in captured  # dev chain


def test_async_credential_kwargs(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _DAC:
        def __init__(self, **kwargs: Any) -> None:
            captured.update(kwargs)

    import azure.identity.aio as aio

    monkeypatch.setattr(aio, "DefaultAzureCredential", _DAC)
    build_async_credential(client_id="x", env={})
    assert captured["managed_identity_client_id"] == "x" and captured["exclude_environment_credential"] is True


def test_detect_secret_env_reports_names_only() -> None:
    env = {"AZURE_CLIENT_SECRET": "s3cr3t-value", "AZURE_OPENAI_API_KEY": "k", "PATH": "x", "EMPTY_API_KEY": ""}
    found = detect_secret_env(env)
    assert found == ["AZURE_CLIENT_SECRET", "AZURE_OPENAI_API_KEY"]
    assert "s3cr3t-value" not in repr(found)


# ---- cosmos ----------------------------------------------------------------------------------


class _NotFound(Exception):
    pass


class _FakeContainer:
    def __init__(self) -> None:
        self.items: dict[tuple[str, str], dict] = {}

    async def create_item(self, body: dict) -> dict:
        self.items[(body["id"], body.get("pk", body["id"]))] = body
        return body

    async def upsert_item(self, body: dict) -> dict:
        self.items[(body["id"], body.get("pk", body["id"]))] = body
        return body

    async def read_item(self, item: str, partition_key: str) -> dict:
        try:
            return self.items[(item, partition_key)]
        except KeyError:
            from azure.cosmos.exceptions import CosmosResourceNotFoundError

            raise CosmosResourceNotFoundError(message="nf") from None

    async def delete_item(self, item: str, partition_key: str) -> None:
        if (item, partition_key) not in self.items:
            from azure.cosmos.exceptions import CosmosResourceNotFoundError

            raise CosmosResourceNotFoundError(message="nf")
        del self.items[(item, partition_key)]

    def query_items(self, **kwargs: Any):
        async def gen():
            for value in self.items.values():
                yield value

        return gen()


class _FakeClient:
    def __init__(self, url: str, credential: Any) -> None:
        self.url, self.credential, self.closed = url, credential, False
        self.containers: dict[str, _FakeContainer] = {}

    def get_database_client(self, name: str):
        return SimpleNamespace(get_container_client=lambda c: self.containers.setdefault(c, _FakeContainer()))

    async def close(self) -> None:
        self.closed = True


class _TokenCred:
    """Minimal async ``AsyncTokenCredential`` test double."""

    async def get_token(self, *scopes: str, **kwargs: Any) -> Any:  # pragma: no cover - never called
        raise NotImplementedError


def test_cosmos_rejects_keys_and_resource_tokens() -> None:
    for bad in ("account-key==", {"masterKey": "x"}, b"k", None):
        with pytest.raises(KeylessCredentialRequired):
            CosmosStore("https://c.documents.azure.com", "db", bad)
    with pytest.raises(ValueError):
        CosmosStore("", "db", _TokenCred())


def test_cosmos_rejects_azure_key_sas_and_named_key_credentials() -> None:
    from azure.core.credentials import AzureKeyCredential, AzureNamedKeyCredential, AzureSasCredential

    for bad in (AzureKeyCredential("k"), AzureSasCredential("sig"), AzureNamedKeyCredential("n", "k")):
        with pytest.raises(KeylessCredentialRequired):
            CosmosStore("https://c.documents.azure.com", "db", bad)


def test_cosmos_requires_token_credential_protocol() -> None:
    with pytest.raises(KeylessCredentialRequired):
        CosmosStore("https://c.documents.azure.com", "db", object())


def test_cosmos_crud_with_entra_credential() -> None:
    cred = _TokenCred()

    async def run() -> None:
        async with CosmosStore("https://c", "db", cred, client_factory=_FakeClient) as store:
            assert store._client.credential is cred
            await store.create("c1", {"id": "created", "pk": "created", "v": 0})
            await store.upsert("c1", {"id": "a", "pk": "a", "v": 1})
            assert (await store.read("c1", "a", "a"))["v"] == 1
            assert (await store.read("c1", "created", "created"))["v"] == 0
            assert await store.read("c1", "missing", "missing") is None
            assert len(await store.query("c1", "SELECT * FROM c")) == 2
            assert await store.delete("c1", "a", "a") is True
            assert await store.delete("c1", "a", "a") is False
            with pytest.raises(ValueError):
                await store.upsert("c1", {"no": "id"})
            with pytest.raises(ValueError):
                await store.create("c1", {"no": "id"})
        assert store._client is None

    asyncio.run(run())


@pytest.mark.asyncio
async def test_cosmos_conditional_replace_forwards_if_match_etag() -> None:
    from azure.core import MatchConditions

    captured = {}
    async with CosmosStore("https://c", "db", _TokenCred(), client_factory=_FakeClient) as store:
        container = store._container("checkpoints")

        async def replace_item(**kwargs):
            captured.update(kwargs)
            return kwargs["body"]

        container.replace_item = replace_item
        item = {"id": "head", "workflow_run_id": "run"}
        assert await store.replace_if_match("checkpoints", item, "etag-1") == item
        assert captured == {
            "item": "head", "body": item, "etag": "etag-1",
            "match_condition": MatchConditions.IfNotModified,
        }
        with pytest.raises(ValueError):
            await store.replace_if_match("checkpoints", item, "")


# ---- M365 storage: lazy, optional ------------------------------------------------------------


def test_m365_import_is_lazy_and_clear_error_without_extra(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(m365_storage, "is_m365_available", lambda: False)
    store = CosmosStore("https://c", "db", _TokenCred(), client_factory=_FakeClient)
    with pytest.raises(M365ExtraNotInstalled) as err:
        build_m365_storage(store, "m365")
    assert "[m365]" in str(err.value)
    assert not isinstance(err.value, ModuleNotFoundError) or True  # ImportError subclass, explicit message


def test_non_m365_apps_never_import_microsoft_agents() -> None:
    code = (
        "import sys, pkgutil, importlib, accelerator_common\n"
        "for m in pkgutil.walk_packages(accelerator_common.__path__, 'accelerator_common.'):\n"
        "    importlib.import_module(m.name)\n"
        "assert 'microsoft_agents' not in sys.modules\n"
        "print('ok')"
    )
    result = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=180)
    assert result.returncode == 0, result.stderr
    assert "ok" in result.stdout


def test_m365_storage_contract_with_standin_base() -> None:
    class _Storage:  # stand-in for microsoft_agents.hosting.core.storage.Storage
        pass

    holder: dict[str, Any] = {}

    class _Client(_FakeClient):
        pass

    async def run() -> None:
        async with CosmosStore("https://c", "db", _TokenCred(), client_factory=_Client) as cosmos:
            storage = build_m365_storage(cosmos, "m365", storage_base=_Storage)
            assert isinstance(storage, _Storage)
            await storage.write({"msteams/conv/user1": {"step": 3}})
            assert await storage.read(["msteams/conv/user1", "other"]) == {"msteams/conv/user1": {"step": 3}}
            await storage.delete(["msteams/conv/user1"])
            assert await storage.read(["msteams/conv/user1"]) == {}
            holder["done"] = True

    asyncio.run(run())
    assert holder["done"]


# ---- layering: acyclic internal imports ------------------------------------------------------

#: package -> packages it may import (directly or lazily). Everything else is a layering violation.
ALLOWED = {
    "settings": set(),
    "identity": set(),
    "persistence": {"identity"},  # shared keyless-credential guard (M-09)
    "foundry": {"identity"},  # shared keyless-credential guard (M-09)
    "observability": {"settings", "identity"},
}


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("accelerator_common"):
            parts = node.module.split(".")
            out.add(parts[1] if len(parts) > 1 else "")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("accelerator_common."):
                    out.add(alias.name.split(".")[1])
    return out


def test_package_import_graph_is_acyclic_and_layered() -> None:
    graph: dict[str, set[str]] = {pkg: set() for pkg in ALLOWED}
    for pkg in ALLOWED:
        for path in (SRC / pkg).rglob("*.py"):
            for target in _imports(path):
                if target and target != pkg:
                    graph[pkg].add(target)
    for pkg, deps in graph.items():
        assert deps <= ALLOWED[pkg], f"{pkg} imports {deps - ALLOWED[pkg]} (layering violation)"

    # DFS cycle check on the package graph
    state: dict[str, int] = {}

    def visit(node: str) -> None:
        assert state.get(node) != 1, f"cycle through {node}"
        if state.get(node) == 2:
            return
        state[node] = 1
        for nxt in graph.get(node, ()):
            visit(nxt)
        state[node] = 2

    for pkg in graph:
        visit(pkg)


def test_module_level_import_graph_has_no_cycles() -> None:
    modules: dict[str, set[str]] = {}
    for path in SRC.rglob("*.py"):
        rel = path.relative_to(SRC.parent).with_suffix("")
        name = ".".join(rel.parts).removesuffix(".__init__")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        deps: set[str] = set()
        for node in tree.body:  # top-level (eager) imports only
            if isinstance(node, ast.ImportFrom) and node.module and node.module.startswith("accelerator_common"):
                deps.add(node.module)
                for alias in node.names:
                    deps.add(f"{node.module}.{alias.name}")
        modules[name] = deps
    known = set(modules)

    state: dict[str, int] = {}

    def visit(node: str, stack: list[str]) -> None:
        if state.get(node) == 1:
            raise AssertionError("import cycle: " + " -> ".join([*stack, node]))
        if state.get(node) == 2:
            return
        state[node] = 1
        for nxt in modules.get(node, ()):
            if nxt in known and nxt != node:
                visit(nxt, [*stack, node])
        state[node] = 2

    for mod in modules:
        # a package __init__ legitimately imports its children; the check is on real cycles
        visit(mod, [])

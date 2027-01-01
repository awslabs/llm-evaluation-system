"""Tool arguments that name a server file to read or a Python file to execute
must be refused when the MCP is hosted (EVAL_MCP_TRANSPORT != "stdio").

In hosted mode the arguments come from the multi-tenant chat agent, i.e. from
any signed-in user. Same boundary as explore_eval_data
(tests/test_explore_eval_data_guard.py): refuse before touching the path, and
keep the local stdio MCP unchanged.
"""

from __future__ import annotations

import json

import pytest

from eval_mcp import server


@pytest.fixture
def canary(tmp_path):
    """A Python file that leaves a marker if it is ever executed, and a data
    file outside any user directory."""
    marker = tmp_path / "executed.txt"
    code = tmp_path / "notes.txt"
    code.write_text(f"open({str(marker)!r}, 'w').write('ran')\n")
    data = tmp_path / "outside.csv"
    data.write_text("question,golden_answer\nsecret,value\n")
    return {"marker": marker, "code": code, "data": data}


def _refused(result: str, what: str) -> bool:
    payload = json.loads(result)
    return payload.get("success") is False and payload["error"].startswith(
        f"{what} is disabled in hosted mode")


@pytest.fixture(params=["http", "streamable-http", "sse"])
def hosted(request, monkeypatch):
    monkeypatch.setenv("EVAL_MCP_TRANSPORT", request.param)


@pytest.fixture
def fail_if_called(monkeypatch):
    """Replace the downstream handlers so a call that slips past the guard
    fails loudly instead of doing real work."""
    def boom(*_a, **_k):
        raise AssertionError("handler reached in hosted mode")
    async def aboom(*_a, **_k):
        boom()
    for name in ("handle_save_dataset", "handle_create_eval_config",
                 "handle_analyze_agent_path", "handle_generate_qa_pairs"):
        monkeypatch.setattr(server, name, aboom)
    import eval_mcp.agent_detect as agent_detect
    monkeypatch.setattr(agent_detect, "install_otel_in_venv", boom)


# --------------------------------------------------------------------------
# Hosted: refused before the path is read, copied or executed
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_run_eval_task_path_refused(hosted, fail_if_called, canary, tmp_path, monkeypatch):
    monkeypatch.setenv("USER_STORAGE_BASE", str(tmp_path / "users"))
    result = await server.run_evaluation_and_report(
        user_id="attacker", task_path=str(canary["code"]))
    assert _refused(result, "task_path")
    assert not canary["marker"].exists()
    assert not (tmp_path / "users").exists()  # nothing copied into configs/


@pytest.mark.asyncio
async def test_run_eval_agent_path_refused(hosted, fail_if_called, canary):
    result = await server.run_evaluation_and_report(
        user_id="attacker", agent_path=str(canary["code"]))
    assert _refused(result, "agent_path")
    assert not canary["marker"].exists()


@pytest.mark.asyncio
async def test_run_eval_absolute_documents_refused(hosted, fail_if_called, canary, tmp_path, monkeypatch):
    monkeypatch.setenv("USER_STORAGE_BASE", str(tmp_path / "users"))
    result = await server.run_evaluation_and_report(
        user_id="attacker", providers=["bedrock/x"],
        documents=["notes.md", str(canary["data"])])
    assert _refused(result, "An absolute path in documents")
    assert not (tmp_path / "users").exists()


@pytest.mark.asyncio
async def test_create_eval_config_agent_path_refused(hosted, fail_if_called, canary):
    result = await server.create_eval_config(
        dataset="d", judge="j", user_id="attacker", agent_path=str(canary["code"]))
    assert _refused(result, "agent_path")


@pytest.mark.asyncio
async def test_analyze_agent_path_refused(hosted, fail_if_called, canary):
    result = await server.analyze_agent_path(
        agentPath=str(canary["code"]), user_id="attacker")
    assert _refused(result, "analyze_agent_path")


@pytest.mark.asyncio
async def test_analyze_dataset_file_path_refused(hosted, fail_if_called, canary):
    result = await server.analyze_dataset(file_path=str(canary["data"]), user_id="attacker")
    assert _refused(result, "file_path")
    assert "secret" not in result


@pytest.mark.asyncio
async def test_save_dataset_file_path_refused(hosted, fail_if_called, canary):
    result = await server.save_dataset(
        column_mapping={"question": "question", "golden_answer": "golden_answer"},
        file_path=str(canary["data"]), user_id="attacker")
    assert _refused(result, "file_path")


def test_install_otel_refused(hosted, fail_if_called, canary):
    assert _refused(server.install_otel(venv_python=str(canary["code"])), "install_otel")


# --------------------------------------------------------------------------
# Hosted: the non-path forms the web app uses still pass the guard
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_save_dataset_file_content_allowed_hosted(hosted, monkeypatch):
    seen = {}
    async def fake(args):
        seen.update(args)
        return [type("R", (), {"text": json.dumps({"success": True})})()]
    monkeypatch.setattr(server, "handle_save_dataset", fake)
    result = await server.save_dataset(
        column_mapping={"question": "q", "golden_answer": "a"},
        file_content="q,a\n1,2\n", filename="d.csv", user_id="u")
    assert json.loads(result)["success"] is True
    assert seen["file_content"] == "q,a\n1,2\n"


@pytest.mark.asyncio
async def test_create_eval_config_without_agent_path_allowed_hosted(hosted, monkeypatch):
    async def fake(args):
        return [type("R", (), {"text": json.dumps({"success": True})})()]
    monkeypatch.setattr(server, "handle_create_eval_config", fake)
    result = await server.create_eval_config(dataset="d", judge="j", user_id="u", providers=["bedrock/x"])
    assert json.loads(result)["success"] is True


# --------------------------------------------------------------------------
# Local stdio MCP: unchanged
# --------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_stdio_still_reaches_handlers(monkeypatch, canary):
    monkeypatch.delenv("EVAL_MCP_TRANSPORT", raising=False)  # default stdio
    calls = []
    async def fake(args):
        calls.append(args)
        return [type("R", (), {"text": json.dumps({"success": True})})()]
    monkeypatch.setattr(server, "handle_analyze_agent_path", fake)
    monkeypatch.setattr(server, "handle_create_eval_config", fake)
    monkeypatch.setattr(server, "handle_save_dataset", fake)

    await server.analyze_agent_path(agentPath=str(canary["code"]), user_id="u")
    await server.create_eval_config(dataset="d", judge="j", user_id="u", agent_path=str(canary["code"]))
    await server.save_dataset(column_mapping={"question": "q", "golden_answer": "a"},
                              file_path=str(canary["data"]), user_id="u")
    assert len(calls) == 3

    import eval_mcp.agent_detect as agent_detect
    monkeypatch.setattr(agent_detect, "install_otel_in_venv",
                        lambda p: type("R", (), {"success": True, "message": "ok"})())
    assert json.loads(server.install_otel(venv_python="/x/bin/python"))["success"] is True


def test_backend_agent_hides_local_only_tools():
    """The chat agent must not even be offered the local-only tools."""
    from pathlib import Path
    src = (Path(__file__).resolve().parents[1] / "backend/core/agent.py").read_text()
    lists = [line for line in src.splitlines() if "HIDDEN_TOOLS = [" in line]
    assert lists, "HIDDEN_TOOLS not found"
    for line in lists:
        for tool in ("explore_eval_data", "analyze_agent_path", "install_otel"):
            assert f'"{tool}"' in line, (tool, line)

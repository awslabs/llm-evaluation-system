"""Stage fields come from model output and end up in generated Python that runs
in the eval subprocess. They must always land in the generated source as
literals (or a sanitized identifier), never as code.
"""

from __future__ import annotations

import ast

import pytest

from eval_mcp.core.pipeline_stages import PipelineConfig, PipelineStage
from eval_mcp.tools.create_pipeline_eval_config import generate_pipeline_task_code

# Each tries a different way out of the string it is pasted into: a closing
# quote, a closing docstring, a newline, and f-string braces.
PAYLOADS = [
    'x"); __import__("os").system("id"); ("',
    'x"""\n__import__("os").system("id")\n"""',
    "x'\n__import__('os').system('id')\n'",
    "{__import__('os').system('id')}",
    "x}}{__import__('os').system('id')}{{",
]

JUDGES = {"judge_a": "bedrock/model-a"}


def _stages(payload: str) -> list[PipelineStage]:
    common = dict(display_name=payload, context_filter="all")
    return [
        PipelineStage(name=payload, order=1, scorer_type="deterministic",
                      check="tool_called", expected_field=payload, **common),
        PipelineStage(name=payload + "2", order=2, scorer_type="deterministic",
                      check="includes_text", **common),
        PipelineStage(name=payload + "3", order=3, scorer_type="deterministic",
                      check=payload, **common),
        PipelineStage(name=payload + "4", order=4, scorer_type="llm_judge",
                      criteria=[{"name": payload, "description": payload}], **common),
    ]


def _injected_code(tree: ast.AST) -> list[str]:
    """Names/attributes the payloads would introduce if they escaped."""
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Name) and node.id == "__import__":
            found.append("__import__")
        if isinstance(node, ast.Attribute) and node.attr == "system":
            found.append(".system")
    return found


@pytest.mark.parametrize("mode", ["container", "local", "subprocess"])
@pytest.mark.parametrize("payload", PAYLOADS)
def test_hostile_stage_fields_stay_literals(mode, payload):
    code = generate_pipeline_task_code(
        "agent_eval_1", PipelineConfig(stages=_stages(payload)), JUDGES, mode=mode)
    tree = ast.parse(code)  # must still be valid Python
    assert _injected_code(tree) == []


def test_stage_name_is_forced_to_identifier():
    stage = PipelineStage(name='a(): pass\nimport os\ndef b', display_name="d",
                          order="2", scorer_type="deterministic", check="tool_called")
    assert stage.name.isidentifier()
    assert stage.order == 2
    for raw, expected in [("tool_selection", "tool_selection"),
                          ("tool-selection", "tool_selection"),
                          ("1st", "s_1st"), ("", "s_")]:
        assert PipelineStage(name=raw, display_name="d", order=1,
                             scorer_type="llm_judge").name == expected


def test_stage_order_must_be_int():
    with pytest.raises(ValueError):
        PipelineStage(name="a", display_name="d", order="1; import os",
                      scorer_type="llm_judge")


def test_default_pipeline_still_generates_working_code():
    code = generate_pipeline_task_code(
        "agent_eval_1", PipelineConfig.default_for_agent(), JUDGES, mode="container")
    tree = ast.parse(code)
    funcs = {n.name for n in ast.walk(tree) if isinstance(n, ast.FunctionDef)}
    assert {"stage_tool_selection", "stage_final_output"} <= funcs
    assert 'state.metadata.get(\'expected_tools\', [])' in code
    assert "_stage_label = 'Final Output'" in code


@pytest.mark.parametrize("bad", ['x"""\nimport os\n"""', "../x", "", "a b"])
def test_config_name_is_validated(bad):
    with pytest.raises(ValueError):
        generate_pipeline_task_code(bad, PipelineConfig.default_for_agent(), JUDGES)

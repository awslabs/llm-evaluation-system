"""Pin the upstream Inspect behavior that replaced our old runtime patches.

eval_mcp/inspect_patches.py used to patch four gaps in Inspect. inspect-ai
0.3.296/0.3.297 fixed each of them upstream and changed the patched signatures,
so the patches were removed (keeping them crashed every request). These tests
guard the upstream fixes we now rely on, so a regression fails here instead of
as a silent score of 0 in a live run.
"""

import asyncio

# Applied first, as in every eval subprocess: the guards must hold with our
# remaining patch in place (the removed ones broke exactly these calls).
import eval_mcp.inspect_patches  # noqa: F401
from inspect_ai.model import GenerateConfig
from inspect_ai.model._providers import bedrock as _bedrock
from inspect_ai.model._providers.anthropic import AnthropicAPI
from inspect_ai.model._providers.bedrock import BedrockAPI


def _bedrock_api(model_name: str) -> BedrockAPI:
    api = object.__new__(BedrockAPI)
    api.model_name = model_name
    api.read_timeout = None  # what __init__ sets when no read_timeout is passed
    return api


def _anthropic_api(model_name: str) -> AnthropicAPI:
    api = object.__new__(AnthropicAPI)
    api.model_name = model_name
    api.service = "bedrock"
    return api


# ----- reasoning effort reaches GPT-5.x on Converse -----


def test_gpt5_reasoning_effort_emitted_on_converse() -> None:
    """GPT-5.x takes the Responses-API shape via additionalModelRequestFields;
    supports_thinking_control() counts on it reaching the model."""
    api = _bedrock_api("global.openai.gpt-5.6-sol")
    assert api.reasoning_config(GenerateConfig(reasoning_effort="low")) == {
        "reasoning": {"effort": "low"}
    }
    assert api.reasoning_config(GenerateConfig()) == {}


def test_gpt_oss_keeps_its_own_reasoning_shape() -> None:
    api = _bedrock_api("openai.gpt-oss-120b-1:0")
    assert api.reasoning_config(GenerateConfig(reasoning_effort="low")) == {
        "reasoning_effort": "low"
    }


# ----- Claude output ceiling at max/xhigh effort -----


def test_max_effort_requests_model_ceiling() -> None:
    """At xhigh/max effort Claude 5 must get its 128k ceiling — 64k truncated
    max-effort thinking mid-reasoning (verified live: 4/10 AIME hard-tail)."""
    api = _anthropic_api("bedrock/global.anthropic.claude-sonnet-5")
    for effort in ("xhigh", "max"):
        assert api.max_tokens_for_config(GenerateConfig(reasoning_effort=effort)) == 128_000
    assert api.max_tokens_for_config(GenerateConfig(reasoning_effort="high")) < 128_000


def test_max_effort_ceiling_respects_smaller_models() -> None:
    api = _anthropic_api("bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0")
    assert api.max_tokens_for_config(GenerateConfig(reasoning_effort="max")) == 64_000


# ----- Bedrock read timeout -----


def test_bedrock_default_read_timeout_is_not_60s() -> None:
    """Converse is non-streaming: max-effort GPT-5.x reasons for minutes with
    zero bytes on the wire (5/10 AIME samples died at the old 60s default)."""
    assert _bedrock_api("global.openai.gpt-5.6-sol").resolved_read_timeout(GenerateConfig()) >= 1800
    assert _bedrock_api("openai.gpt-oss-120b-1:0").resolved_read_timeout(GenerateConfig()) >= 900


# ----- redacted (encrypted) reasoning on Converse -----

REDACTED_BLOB = b"\x01\x02encrypted-reasoning-blob"


def _response(*content: dict) -> _bedrock.ConverseResponse:
    return _bedrock.ConverseResponse(
        output=_bedrock.ConverseOutput(
            message=_bedrock.ConverseMessage(
                role="assistant",
                content=[_bedrock.ConverseMessageContent(**c) for c in content],
            )
        ),
        stopReason="end_turn",
        usage=_bedrock.ConverseUsage(inputTokens=1, outputTokens=1, totalTokens=2),
        metrics=_bedrock.ConverseMetrics(latencyMs=1),
    )


def _replay(model: str, response: _bedrock.ConverseResponse) -> list:
    out = _bedrock.model_output_from_response(model, response, [])
    return asyncio.run(_bedrock.converse_contents(out.choices[0].message.content))


def test_redacted_reasoning_is_replayed_verbatim() -> None:
    """GPT-5.x at xhigh/max returns redactedContent only. It must parse, and
    the next turn must send the same bytes back — never an empty
    reasoningText, which Converse answers with InternalServerException
    (verified live on gpt-5.6-luna via aiwf: 3/3 runs died at turn 3)."""
    replayed = _replay(
        "us.openai.gpt-5.6-luna",
        _response(
            {"reasoningContent": {"redactedContent": REDACTED_BLOB}},
            {"text": "Workshop day is Tuesday."},
        ),
    )
    reasoning = [b.reasoningContent for b in replayed if b.reasoningContent is not None]
    assert len(reasoning) == 1
    assert reasoning[0].redactedContent == REDACTED_BLOB
    assert reasoning[0].reasoningText is None
    assert any(b.text == "Workshop day is Tuesday." for b in replayed)


def test_readable_reasoning_round_trips() -> None:
    replayed = _replay(
        "us.anthropic.claude-sonnet-5",
        _response(
            {"reasoningContent": {"reasoningText": {"text": "thinking hard"}}},
            {"text": "Answer."},
        ),
    )
    reasoning = [b.reasoningContent for b in replayed if b.reasoningContent is not None]
    assert len(reasoning) == 1
    assert reasoning[0].reasoningText.text == "thinking hard"

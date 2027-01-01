#!/usr/bin/env python3
"""
Unified Eval MCP Server.

Single MCP server combining all evaluation tools: dataset management,
model discovery, evaluation creation/execution, and results exploration.

Supports both stdio (local Claude Code) and HTTP (deployed) transports.
"""

import json
import os
import sys
from pathlib import Path
from typing import Annotated

from pydantic import Field

from mcp.server import MCPServer
from mcp.types import ToolAnnotations

from eval_mcp.core.bedrock_client import BedrockClient
from eval_mcp.core.user_storage import list_user_document_paths
from eval_mcp.tools.agent import DatasetAgent
from eval_mcp.tools.save_dataset import handle_save_dataset
from eval_mcp.tools.generate_qa import handle_generate_qa_pairs
from eval_mcp.tools.generate_judge import handle_generate_judge
from eval_mcp.tools.create_config import handle_create_eval_config
from eval_mcp.tools.create_agent_eval_config import handle_create_agent_eval_config
from eval_mcp.tools.analyze_agent_image import handle_analyze_agent_image
from eval_mcp.tools.analyze_agent_path import handle_analyze_agent_path
from eval_mcp.tools.list_datasets import handle_list_datasets
from eval_mcp.tools.list_judges import handle_list_judges
from eval_mcp.tools.list_evaluations import handle_list_evaluations
from eval_mcp.tools.get_evaluation_details import handle_get_evaluation_details
from eval_mcp.tools.optimize_prompt import handle_optimize_prompt
from eval_mcp.tools.list_optimizations import handle_list_optimizations
from eval_mcp.tools.get_optimization_details import handle_get_optimization_details
from eval_mcp.tools.run_eval import (
    handle_run_evaluation,
    handle_retry_evaluation,
    cancel_user_evaluation,
    get_running_eval_info,
)
from eval_mcp.tools.generate_report import handle_generate_report
from eval_mcp.tools.benchmarks import (
    handle_list_benchmarks,
    handle_get_benchmark_details,
    handle_run_benchmark,
)
from eval_mcp.tools.multiturn_benchmarks import handle_list_multiturn_benchmarks

# Configuration
port = int(os.environ.get("EVAL_MCP_PORT", "8002"))
host = os.environ.get("HOST", "127.0.0.1")

# Default user for local/standalone mode (no multi-tenant)
DEFAULT_USER = os.environ.get("EVAL_MCP_USER", "local")

# Set default storage to ~/.eval-mcp if not explicitly configured
if "USER_STORAGE_BASE" not in os.environ:
    os.environ["USER_STORAGE_BASE"] = str(Path.home() / ".eval-mcp" / "users")


def _server_version() -> str:
    """Version reported in the MCP handshake's `serverInfo`.

    Read from installed package metadata because the version is derived
    from the git tag by setuptools-scm — there is no static version in
    pyproject.toml to import (see CLAUDE.md). Falls back to "" (what mcp
    itself defaults to) if the package isn't installed, e.g. when running
    straight from a source checkout.
    """
    try:
        from importlib.metadata import PackageNotFoundError, version
        return version("llm-evaluation-system")
    except PackageNotFoundError:
        return ""

# Initialize server.
#
# `port`/`host` are deliberately NOT passed here: mcp 2.x moved every
# transport-specific parameter off the constructor and onto the run/app
# methods. Our HTTP branch in main() builds `streamable_http_app()` and
# hands it to its own `uvicorn.run(host=..., port=...)`, so the values are
# applied there and the constructor never needed them.
#
# `version` IS passed explicitly: v1's FastMCP derived it, v2 defaults to
# "" and would report an empty `serverInfo.version` to every client.
mcp = MCPServer("eval-server", version=_server_version())

# Shared clients
bedrock = BedrockClient()


# Tool annotation presets. These are hints (not security boundaries) that
# help MCP clients reason about side effects and concurrency.
READ_LOCAL = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False
)
READ_REMOTE = ToolAnnotations(
    readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=True
)
CREATE_LOCAL = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=False
)
CREATE_REMOTE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)
RUN_REMOTE = ToolAnnotations(
    readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True
)


# Reusable Annotated types. Constraints turn into JSON-schema bounds the
# client sees during tool discovery; examples show up in the generated
# input_schema so agents get concrete shape hints.
LimitParam = Annotated[
    int,
    Field(ge=1, le=200, description="Page size (1-200).", examples=[20]),
]
OffsetParam = Annotated[
    int,
    Field(ge=0, description="Page start offset, 0-based.", examples=[0, 20]),
]
ResponseFormat = Annotated[
    str,
    Field(
        pattern="^(markdown|json)$",
        description="Output shape: 'markdown' for humans, 'json' for programmatic use.",
        examples=["markdown", "json"],
    ),
]
NumSamples = Annotated[
    int,
    Field(
        ge=1,
        description="How many QA samples / test cases to generate.",
        examples=[10, 15, 50],
    ),
]
NumPersonas = Annotated[
    int,
    Field(ge=1, le=50, description="Personas to synthesize from.", examples=[3, 5]),
]
MonthlyVolume = Annotated[
    int,
    Field(
        ge=1,
        description="Projected monthly call volume for cost projections.",
        examples=[1000, 10000, 100000],
    ),
]
ProvidersList = Annotated[
    list,
    Field(
        description=(
            "Target model IDs to evaluate. Use ids returned by list_available_models, "
            "e.g. ['bedrock/us.anthropic.claude-sonnet-4-6']."
        ),
        examples=[["bedrock/us.anthropic.claude-sonnet-4-6"]],
    ),
]
DatasetName = Annotated[
    str,
    Field(
        description="Dataset name from list_datasets.",
        examples=["dataset_qa_20260317_152233"],
    ),
]
JudgeName = Annotated[
    str,
    Field(
        description="Judge name from list_judges.",
        examples=["judge_general_20260317_152233"],
    ),
]
ConfigName = Annotated[
    str,
    Field(
        description="Eval config name from create_eval_config or analyze_agent_path.",
        examples=["eval_config_20260317_152233"],
    ),
]
AgentImageURI = Annotated[
    str,
    Field(
        description="Container image URI (ECR/DockerHub/GHCR).",
        examples=["123456.dkr.ecr.us-east-2.amazonaws.com/my-agent:latest"],
    ),
]
AgentPath = Annotated[
    str,
    Field(
        description="Absolute path to a local Python agent file.",
        examples=["/Users/me/my-agent/agent.py"],
    ),
]
EvalId = Annotated[
    str,
    Field(description="Evaluation run ID from list_evaluations.", examples=["run-abc123"]),
]
GroupId = Annotated[
    str,
    Field(description="Evaluation runId returned by run_evaluation.", examples=["run-abc123"]),
]
VenvPython = Annotated[
    str,
    Field(
        description="Absolute path to the agent venv's python binary.",
        examples=["/Users/me/my-agent/.venv/bin/python"],
    ),
]
SourceFilter = Annotated[
    str,
    Field(
        pattern="^(all|bedrock|external)$",
        description="Source filter for model listing.",
        examples=["all", "bedrock", "external"],
    ),
]
BenchmarkSearch = Annotated[
    str,
    Field(
        description="Substring filter over benchmark id/title/description/category.",
        examples=["reasoning", "math", "coding"],
    ),
]
BenchmarkCategory = Annotated[
    str,
    Field(
        description=(
            "Exact category filter. One of: Knowledge, Coding, Reasoning, "
            "Safeguards, Cybersecurity, Assistants, Mathematics, Scheming, "
            "Multimodal, Bias, Personality, Writing."
        ),
        examples=["Reasoning", "Coding"],
    ),
]
BenchmarkId = Annotated[
    str,
    Field(description="Benchmark id from list_benchmarks.", examples=["gsm8k", "mmlu"]),
]
BenchmarkTaskName = Annotated[
    str,
    Field(
        description="Runnable task name (or a benchmark id with a single task).",
        examples=["gsm8k", "mmlu_0_shot", "arc_easy"],
    ),
]


def _user(user_id: str = None) -> str:
    return user_id or DEFAULT_USER


def _hosted_mode() -> bool:
    """True when the MCP may be driven by an untrusted caller.

    Any transport other than the local, single-user stdio MCP counts. The
    hosted EKS deployment runs with EVAL_MCP_TRANSPORT=http (see
    helm/eval/templates/deployment.yaml), where tool arguments come from the
    multi-tenant chat agent, i.e. from any signed-in user.
    """
    return os.environ.get("EVAL_MCP_TRANSPORT", "stdio") != "stdio"


def _hosted_refusal(what: str) -> str:
    """Fail-closed response for an argument that is local-only.

    Used for arguments that name a file on the server to read or a Python file
    to execute. In hosted mode such a path is caller-controlled, and confining it
    to the caller's directory is not enough: anything executed would still run
    in this process's environment (pod secrets, the shared /data volume).
    """
    return json.dumps({
        "success": False,
        "error": f"{what} is disabled in hosted mode. It reads or runs files on "
                 "the server and is only available on the local stdio MCP.",
    }, indent=2)


def _auto_pull(user_id: str = None) -> None:
    """Pull missing files from S3 before serving a read. No-op if no bucket
    configured; debounced so back-to-back tool calls share one pull.
    """
    try:
        from eval_mcp.s3_sync import auto_pull
        auto_pull(user_id=_user(user_id))
    except Exception:
        pass


# ============================================================
# Dataset tools
# ============================================================

@mcp.tool(annotations=READ_REMOTE)
async def analyze_dataset(
    file_path: str = None,
    file_content: str = None,
    filename: str = None,
    user_id: str = None,
) -> str:
    """
    Analyze a CSV/JSON/JSONL dataset for structure and quality.

    Uses an intelligent agent to parse the file, detect structure,
    identify question/answer columns, and check for data quality issues.

    Prefer `file_path` — the tool reads the file from disk. Pass `file_content`
    only if the data isn't on the local filesystem.

    Args:
        file_path: Absolute path to the dataset file (recommended).
        file_content: Raw file content as a string (fallback).
        filename: Optional display name (inferred from file_path when omitted).

    Returns:
        JSON analysis report with validity, column mapping, issues, and summary.
    """
    if file_path and _hosted_mode():
        return _hosted_refusal("file_path")
    if file_path and not file_content:
        try:
            file_content = Path(file_path).read_text()
            if not filename:
                filename = Path(file_path).name
        except Exception as e:
            return json.dumps({"success": False, "error": f"Could not read file_path {file_path!r}: {e}"})
    if not filename:
        filename = "dataset.csv"
    if not file_content:
        return json.dumps({"success": False, "error": "Provide either file_path or file_content"})

    agent = DatasetAgent(bedrock)
    analysis = await agent.analyze(file_content, filename)
    return json.dumps({"success": True, "filename": filename, "analysis": analysis}, indent=2)


@mcp.tool(annotations=CREATE_LOCAL)
async def save_dataset(
    column_mapping: dict,
    file_path: str = None,
    file_content: str = None,
    filename: str = None,
    user_id: str = None,
) -> str:
    """
    Save a CSV/JSON/JSONL dataset for evaluation.

    Converts the file to the canonical {question, golden_answer} format and
    persists it. Prefer `file_path` — the tool reads from disk (cheap).
    Pass `file_content` only if the data isn't on the local filesystem.

    Two optional columns unlock specialised modes:

    - ``retrieval_context`` (RAG mode) — a list of retrieved chunks
      per sample, in retriever rank order (chunk 1 = most relevant).
      JSON/JSONL datasets carry it as a native array; CSV cells must
      be a JSON-encoded list like ``["chunk1", "chunk2"]`` (or chunks
      joined with ``|||``). Required by the faithfulness /
      answer_relevancy / contextual_* scorers.
    - ``actual_output`` (score-only mode) — a pre-generated answer
      per sample. When every sample has actual_output populated,
      create_eval_config switches into score-only mode automatically:
      no candidate model is invoked, and scorers grade the static
      answers against ``golden_answer`` (and the retrieved chunks if
      ``retrieval_context`` is also present — that's the pure DeepEval
      workflow).

    Args:
        column_mapping: dict mapping canonical names to source column names.
            Required: ``"question"`` and ``"golden_answer"``.
            Optional: ``"retrieval_context"`` (enables RAG scorers) and
            ``"actual_output"`` (opts into score-only mode). The two
            are independent and may be combined on the same dataset.
        file_path: Absolute path to the dataset file (recommended).
        file_content: Raw file content as a string (fallback).
        filename: Optional display name (inferred from file_path when omitted).

    Returns:
        JSON with success status, generated dataset name, and rows saved.
        Includes ``retrieval_context_rows`` when retrieval_context was
        mapped, and ``actual_output_rows`` when actual_output was mapped.
    """
    if file_path and _hosted_mode():
        return _hosted_refusal("file_path")
    args = {
        "file_path": file_path,
        "file_content": file_content,
        "filename": filename,
        "column_mapping": column_mapping,
        "user_id": _user(user_id),
    }
    result = await handle_save_dataset(args)
    return result[0].text


# ============================================================
# Provider/model discovery tools
# ============================================================

from eval_mcp.tools.bedrock_models import (
    list_bedrock_models as _list_bedrock_models,
    list_available_models as _list_available_models,
)


@mcp.tool(annotations=READ_REMOTE)
def list_bedrock_models(
    provider: str = "all",
    limit: Annotated[
        int,
        Field(
            ge=0,
            description="Max models to return; 0 = unlimited.",
            examples=[0, 20, 50],
        ),
    ] = 0,
    text_only: bool = True,
) -> str:
    """
    Get list of AWS Bedrock models available for evaluations.

    Queries inference profiles (paginated) and foundation models, dedupes, and
    returns entries in bedrock/* form ready to pass to eval configs.

    Args:
        provider: Filter by provider name (case-insensitive): "all", "anthropic",
            "meta", "mistral", "amazon", "deepseek", "nvidia", etc.
        limit: Max models to return (0 = unlimited).
        text_only: If True (default), exclude image/embedding models.
    """
    return json.dumps(
        _list_bedrock_models(provider=provider, limit=limit, text_only=text_only),
        indent=2,
    )


@mcp.tool(annotations=READ_REMOTE)
def list_available_models(
    provider: str = "all",
    source: SourceFilter = "all",
) -> str:
    """
    List all models available for evaluations, across Bedrock and external providers.

    External providers appear only when their API key env var is set
    (OPENAI_API_KEY, ANTHROPIC_API_KEY, GOOGLE_API_KEY).

    Args:
        provider: Filter by provider name (case-insensitive).
        source: "all" | "bedrock" | "external".
    """
    return json.dumps(
        _list_available_models(provider=provider, source=source),
        indent=2,
    )


# ============================================================
# Evaluation tools
# ============================================================


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
def install_otel(venv_python: VenvPython) -> str:
    """
    Install the 3 OpenTelemetry packages eval-mcp needs into the user's
    agent venv. Called after run_evaluation_and_report returns
    `needs_action: "install_otel"` — that response includes the
    `venv_python` path to pass here.

    Idempotent: safe to call multiple times. Re-installing on an
    already-present version is a pip no-op.

    Args:
        venv_python: Absolute path to the agent's venv python binary,
            e.g. /path/to/their/.venv/bin/python.

    Returns:
        JSON: {success: bool, message: str}
    """
    if _hosted_mode():
        return _hosted_refusal("install_otel")
    from eval_mcp.agent_detect import install_otel_in_venv

    result = install_otel_in_venv(venv_python)
    return json.dumps({"success": result.success, "message": result.message})


@mcp.tool(annotations=CREATE_REMOTE)
async def generate_qa_pairs(
    user_id: str = None,
    prompt: str = None,
    documents: list = None,
    instructions: str = None,
    numSamples: NumSamples = 10,
    numPersonas: NumPersonas = 5,
    attachSourceContext: bool = False,
) -> str:
    """
    Generate question-answer pairs with golden answers for LLM-as-judge evaluation.

    Supports three modes:
    1. Agent mode: Provide .py file to analyze agent code, generate QA pairs, and create eval wrapper
    2. Document mode: Provide 'documents' list to generate QA from uploaded files (PDFs, images, text)
    3. Persona mode: Provide 'prompt' to generate synthetic QA from diverse personas

    Args:
        prompt: AI system purpose/description (required for persona mode, optional context for others)
        documents: List of document paths from user's documents folder
        instructions: Additional instructions for QA generation
        numSamples: Number of QA pairs to generate (default: 10)
        numPersonas: Number of personas for synthetic generation (default: 5, persona mode only)
        attachSourceContext: Synthetic-RAG mode (document mode only). When True, each
            QA pair gets a 'retrieval_context' column set to the source chunk it was
            generated from — enough to run the RAG scorers 'faithfulness' and
            'answer_relevancy' in create_eval_config WITHOUT a real retriever. The
            source chunk IS the retrieved context, so the retriever-side scorers
            (contextual_precision/recall/relevancy) are NOT meaningful here — don't
            select them. For a true RAG eval, instead upload your retriever's actual
            chunks via save_dataset's retrieval_context column. Ignored in persona/
            agent mode (no source document). Default False.

    Returns:
        JSON with dataset name and summary. Use with generate_judge and create_eval_config.
    """
    args = {
        "prompt": prompt or "",
        "user_id": _user(user_id),
        "documents": documents or [],
        "instructions": instructions,
        "numSamples": numSamples,
        "numPersonas": numPersonas,
        "attachSourceContext": attachSourceContext,
    }
    result = await handle_generate_qa_pairs(bedrock, args)
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def list_documents(
    user_id: str = None,
    limit: LimitParam = 50,
    offset: OffsetParam = 0,
    response_format: ResponseFormat = "json",
    shared_scopes: list = None,
) -> str:
    """
    List uploaded documents available for the user.

    Use this to discover existing documents that can be used with generate_qa_pairs.
    Returns document paths that can be passed to generate_qa_pairs(documents=[...]).

    Args:
        limit: Page size (default 50).
        offset: Page start (default 0).
        response_format: "json" (default) or "markdown".

    Returns:
        JSON or markdown listing with pagination metadata.
    """
    try:
        all_paths = list_user_document_paths(_user(user_id))
        # Append documents shared with the caller (share-all is the unit for
        # docs — see backend route). shared_scopes is backend-injected.
        for s in (shared_scopes or []):
            owner = s.get("ownerId")
            if owner and owner != _user(user_id):
                try:
                    for p in list_user_document_paths(owner):
                        # Prefix with owner so the path is unambiguous and the
                        # consumer knows whose tree it lives in.
                        all_paths.append(f"@{owner}/{p}")
                except Exception:
                    continue
        total = len(all_paths)
        limit = max(1, int(limit or 50))
        offset = max(0, int(offset or 0))
        page = all_paths[offset : offset + limit]
        has_more = offset + len(page) < total
        next_offset = offset + len(page) if has_more else None

        if (response_format or "json").lower() == "markdown":
            if total == 0:
                return "No documents uploaded. Place files under the user's documents/ directory."
            lines = [f"Found {total} document(s) — showing {offset + 1}-{offset + len(page)}:\n"]
            lines += [f"- {p}" for p in page]
            if has_more:
                lines.append(f"\nMore available — pass offset={next_offset} to see the next page.")
            lines.append(
                "\nHint: pass any of these paths to generate_qa_pairs(documents=[...])."
            )
            return "\n".join(lines)

        return json.dumps({
            "success": True,
            "total": total,
            "count": len(page),
            "offset": offset,
            "has_more": has_more,
            "next_offset": next_offset,
            "documents": page,
            "hint": "Pass these paths to generate_qa_pairs(documents=[...]).",
        })
    except Exception as e:
        return json.dumps({"success": False, "error": str(e)})


@mcp.tool(annotations=CREATE_REMOTE)
async def generate_judge(
    dataset: DatasetName,
    user_id: str = None,
    domain: Annotated[
        str,
        Field(
            description="Domain hint guiding criterion selection.",
            examples=["general", "medical", "legal", "technical", "customer-support"],
        ),
    ] = "general",
) -> str:
    """
    Generate an LLM judge configuration tailored to your dataset.

    Analyzes QA pairs to determine appropriate evaluation criteria and
    creates a judge configuration ready for use in evaluations.

    Args:
        dataset: Name of dataset from list_datasets
        domain: Domain hint (e.g., "medical", "legal", "technical"). Default: "general"

    Returns:
        JSON with judge name and criteria summary
    """
    args = {
        "dataset": dataset,
        "user_id": _user(user_id),
        "domain": domain,
    }
    result = await handle_generate_judge(bedrock, args)
    return result[0].text


@mcp.tool(annotations=CREATE_LOCAL)
async def create_eval_config(
    dataset: DatasetName,
    judge: JudgeName,
    providers: list = None,
    user_id: str = None,
    prompts: str | list = "{question}",
    description: str = None,
    judge_models: list = None,
    agent_path: str = None,
    agent_entry: str = None,
    scorers: list = None,
    thinking: str | int | list = None,
) -> str:
    """
    Create an Inspect AI evaluation configuration.

    By default uses a multi-judge LLM jury (binary per criterion, majority
    vote) — best for open-ended QA where rubric-style grading is required.
    Pass ``scorers`` to opt into Inspect AI's built-in deterministic
    scorers alone or composed with the jury. The config name is
    auto-generated from a timestamp — you do NOT pick it.

    For agent evaluations: pass agent_path to evaluate a local Python agent
    with full Bedrock call tracing. The agent code is not modified.

    Score-only mode: when the named dataset has actual_output populated
    on every sample (see save_dataset's actual_output column),
    create_eval_config automatically switches into score-only mode —
    no candidate model is invoked, providers becomes optional, and the
    scorers grade the pre-generated outputs against golden_answer. This
    is the right mode when you have already run your RAG / agent /
    chatbot in production and just want to score the captured outputs.

    Args:
        dataset: Name of dataset from list_datasets
        judge: Name of judge from list_judges (REQUIRED - criteria adapted to QA pairs)
        providers: List of target models to evaluate (used for jury judges routing).
            For agent evals, the agent calls Bedrock directly. Optional in
            score-only mode (the dataset already carries actual_output).
        prompts: Single prompt string OR list of prompts for comparison.
            Use {question} or {prompt} as the placeholder for the
            sample's input. For RAG evals you may ALSO include
            {context} — the retrieved chunks will be substituted there
            so you keep full control of where they land in your
            production prompt. If {context} is absent in a RAG eval,
            the chunks are wrapped around your prompt with a generic
            "Answer using ONLY the provided context" template.
        description: Optional description of the evaluation
        judge_models: Optional list of model IDs to use as judges
        agent_path: Path to a Python agent file to evaluate. The agent must have a callable entry function.
        agent_entry: Name of the entry function in the agent file (default: "run_agent")
        scorers: Optional list of scorers. Default: ["jury"]. Accepted names:
            - "jury": the default LLM-as-judge jury with criteria-based binary scoring
            - "f1": Inspect's token-overlap F1 (deterministic, no LLM calls)
            - "exact": Inspect's normalized exact-match
            - "includes": Inspect's substring containment check
            - "match": Inspect's location-aware string match (end/begin/any/exact)
            - "faithfulness": fraction of answer claims that agree with retrieved chunks (RAG)
            - "answer_relevancy": fraction of answer statements that address the question (RAG)
            - "contextual_precision": precision-at-k of retrieved chunks vs golden answer (RAG)
            - "contextual_recall": fraction of golden-answer sentences backed by retrieved chunks (RAG)
            - "contextual_relevancy": fraction of chunk statements relevant to the question (RAG)
            Compose by passing several names, e.g. ["jury", "f1"] runs both
            and stores both scores in the eval log. Pure deterministic runs
            (no "jury") skip judge LLM calls entirely — fast and free.

            The five RAG scorers (faithfulness, answer_relevancy,
            contextual_precision, contextual_recall, contextual_relevancy)
            are faithful ports of DeepEval's RAG-triad metrics and REQUIRE
            a retrieval_context column on every sample. Save the dataset
            with retrieval_context first, then pass e.g.
            scorers=["faithfulness", "answer_relevancy",
            "contextual_precision", "contextual_recall"]. Each RAG metric
            makes multiple LLM-judge calls per sample (extract → verdict),
            so opt into the specific ones you need. For answer correctness
            against the golden answer, use the jury with a "correctness"
            criterion rather than a RAG scorer.
        thinking: Compare thinking (reasoning) levels for the SAME providers.
            A single value or a list; each entry is either an adaptive-effort
            string — "none", "low", "medium", "high", "xhigh", "max" (Claude
            4.6+ / Claude 5, via Inspect's reasoning_effort) — or an integer
            thinking-token budget >= 1024 (Claude 4.0/4.5 family, via
            reasoning_tokens). A list generates one task per level, so e.g.
            thinking=["none", "high"] evaluates every provider with thinking
            off AND at high effort on identical inputs in one run. Crossed
            with `prompts` when both are lists. Not valid with score-only
            datasets. Non-Claude / non-thinking models ignore the setting.

    Returns:
        JSON with the auto-generated configName and summary. Pass that configName
        straight to run_evaluation / run_evaluation_and_report.
    """
    if agent_path and _hosted_mode():
        return _hosted_refusal("agent_path")
    args = {
        "dataset": dataset,
        "providers": providers,
        "judge": judge,
        "user_id": _user(user_id),
        "prompts": prompts,
        "description": description,
        "judge_models": judge_models,
        "agent_path": agent_path,
        "agent_entry": agent_entry,
        "scorers": scorers,
        "thinking": thinking,
    }
    result = await handle_create_eval_config(args)
    return result[0].text


@mcp.tool(annotations=CREATE_LOCAL)
async def create_agent_eval_config(
    dataset: DatasetName,
    judge: JudgeName,
    agentImage: AgentImageURI,
    user_id: str = None,
    agentCmd: list = None,
    model: str = None,
    description: str = None,
    judge_models: list = None,
    scorers: list = None,
) -> str:
    """
    Create an evaluation config for testing an agent running in a container.

    The config name is auto-generated (timestamp). Returned configName should
    be passed straight to run_evaluation.

    The agent runs in a Docker container with LLM calls intercepted via proxy.
    All model calls, tool usage, and token consumption are captured automatically.

    Agent contract:
    - Agent must use OpenAI or Anthropic SDK format
    - Agent reads OPENAI_BASE_URL or ANTHROPIC_BASE_URL from environment
    - Agent accepts a prompt as the last CLI argument
    - Agent prints its response to stdout

    Args:
        dataset: Name of dataset from list_datasets
        judge: Name of judge from list_judges
        agentImage: Container image URI (e.g., "123456.dkr.ecr.us-east-2.amazonaws.com/my-agent:latest")
        agentCmd: Command to run the agent (default: ["python", "agent.py"])
        model: Model to route agent LLM requests through (only needed if agent uses model="inspect")
        description: Optional description of the evaluation
        judge_models: Optional list of model IDs to use as judges
        scorers: Optional list of scorers. Default: ["jury"]. Accepted names:
            "jury", "f1", "exact", "includes", "match", plus the RAG
            family — "faithfulness", "answer_relevancy",
            "contextual_precision", "contextual_recall",
            "contextual_relevancy". RAG scorers require
            a retrieval_context column on every sample. Compose for both
            deterministic and rubric signal on the same agent run.
            See create_eval_config for full details.

    Returns:
        JSON with the auto-generated configName and summary.
    """
    args = {
        "dataset": dataset,
        "judge": judge,
        "agentImage": agentImage,
        "user_id": _user(user_id),
        "agentCmd": agentCmd or ["python", "agent.py"],
        "model": model,
        "description": description,
        "judge_models": judge_models,
        "scorers": scorers,
    }
    result = await handle_create_agent_eval_config(args)
    return result[0].text


@mcp.tool(annotations=CREATE_REMOTE)
async def analyze_agent_image(
    agentImage: AgentImageURI,
    user_id: str = None,
    numSamples: NumSamples = 15,
    agentCmd: list = None,
    model: str = None,
    context: str = None,
) -> str:
    """
    Analyze an agent container image and generate a complete evaluation automatically.

    Extracts code from the image, analyzes tools/subagents/logic, generates
    test cases covering output correctness, tool usage, and trajectory,
    and creates the eval config ready to run.

    This is the ONE-STEP agent evaluation tool. User provides an image, gets
    a complete evaluation config with no other setup needed.

    Args:
        agentImage: Container image URI (ECR, DockerHub, GHCR, etc.)
        numSamples: Number of test cases to generate (default: 15)
        agentCmd: Command to run the agent (auto-detected if not provided)
        model: Model to route agent's LLM requests to
        context: Optional user description of what the agent should do

    Returns:
        JSON with eval config ready to run, including the auto-generated configName.
    """
    args = {
        "agentImage": agentImage,
        "user_id": _user(user_id),
        "numSamples": numSamples,
        "agentCmd": agentCmd,
        "model": model,
        "context": context,
    }
    result = await handle_analyze_agent_image(args)
    return result[0].text


@mcp.tool(annotations=CREATE_REMOTE)
async def analyze_agent_path(
    agentPath: AgentPath,
    user_id: str = None,
    agentEntry: str = "run_agent",
    numSamples: NumSamples = 15,
    context: str = None,
) -> str:
    """
    Analyze a local Python agent and generate a complete agentic evaluation.

    Reads the agent code from disk, has Claude analyze tools/sub-agents/logic,
    generates rich test cases (with expected tools and trajectory per case),
    designs a pipeline of evaluation stages tailored to THIS agent's
    architecture (e.g. routing → tool selection → argument quality → final
    output), and writes a runnable eval config.

    Bedrock calls made by the agent during evaluation are captured via
    OpenTelemetry — no Docker, no agent code modification required.

    Use this for fully agentic evals (multi-stage scoring with trajectory).
    For non-agentic prompt comparison, use create_eval_config.

    Args:
        agentPath: Path to the user's Python agent file (must define run_agent
            or another callable taking a prompt string and returning a string).
        agentEntry: Name of the entry function (default: "run_agent")
        numSamples: Number of test cases to generate (default: 15)
        context: Optional user description of what the agent should do

    Returns:
        JSON with eval config ready to run, including the auto-generated
        configName, analysis summary, and the pipeline stages designed for
        this agent.
    """
    if _hosted_mode():
        return _hosted_refusal("analyze_agent_path")
    args = {
        "agentPath": agentPath,
        "agentEntry": agentEntry,
        "user_id": _user(user_id),
        "numSamples": numSamples,
        "context": context,
    }
    result = await handle_analyze_agent_path(args)
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def list_datasets(
    user_id: str = None,
    searchTerm: str = None,
    limit: LimitParam = 20,
    offset: OffsetParam = 0,
    response_format: ResponseFormat = "markdown",
    shared_scopes: list = None,
) -> str:
    """
    List available datasets.

    Returns details about each dataset including number of samples and preview.
    Dataset names can be used with generate_judge and create_eval_config.

    Args:
        searchTerm: Optional case-insensitive filter on dataset name.
        limit: Page size (default 20).
        offset: Page start (default 0).
        response_format: "markdown" (default) for humans, "json" for programmatic use.

    Returns:
        Formatted list with pagination metadata.
    """
    _auto_pull(user_id)
    args = {
        "user_id": _user(user_id),
        "searchTerm": searchTerm,
        "limit": limit,
        "offset": offset,
        "response_format": response_format,
        "shared_scopes": shared_scopes or [],
    }
    result = await handle_list_datasets(args)
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def list_judges(
    user_id: str = None,
    searchTerm: str = None,
    limit: LimitParam = 20,
    offset: OffsetParam = 0,
    response_format: ResponseFormat = "markdown",
    shared_scopes: list = None,
) -> str:
    """
    List available LLM judges.

    Returns details about each judge including domain and evaluation criteria.
    Judge names can be used with create_eval_config.

    Args:
        searchTerm: Optional case-insensitive filter on judge name.
        limit: Page size (default 20).
        offset: Page start (default 0).
        response_format: "markdown" (default) for humans, "json" for programmatic use.

    Returns:
        Formatted list with pagination metadata.
    """
    _auto_pull(user_id)
    args = {
        "user_id": _user(user_id),
        "searchTerm": searchTerm,
        "limit": limit,
        "offset": offset,
        "response_format": response_format,
        "shared_scopes": shared_scopes or [],
    }
    result = await handle_list_judges(args)
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def list_evaluations(
    user_id: str = None,
    limit: LimitParam = 20,
    offset: OffsetParam = 0,
    response_format: ResponseFormat = "json",
    shared_scopes: list = None,
) -> str:
    """
    List completed evaluations.

    Each entry returns a `score` object with:
      - metrics.overall: the same 0.0-1.0 rubric average shown in the UI
        (mean of per-criterion scores, no pass/fail threshold)
      - byCriterion: per-criterion 0.0-1.0 breakdown (Core Claim, Terminology,
        Factual, Coverage, Reasoning — whatever the judge emitted)

    Args:
        limit: Page size (default 20).
        offset: Page start (default 0).
        response_format: "json" (default — eval payloads are heavy) or "markdown".

    Returns:
        JSON or markdown listing with pagination metadata (total, has_more, next_offset).
    """
    _auto_pull(user_id)
    args = {
        "user_id": _user(user_id),
        "limit": limit,
        "offset": offset,
        "response_format": response_format,
        "shared_scopes": shared_scopes or [],
    }
    result = await handle_list_evaluations(args)
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def get_evaluation_details(
    evalId: EvalId,
    user_id: str = None,
    shared_scopes: list = None,
) -> str:
    """
    Get detailed results for a specific evaluation.

    Returns full results including individual test outcomes, scores, and grading details.

    Args:
        evalId: The evaluation ID to retrieve (from list_evaluations)

    Returns:
        JSON with detailed evaluation results
    """
    _auto_pull(user_id)
    args = {
        "evalId": evalId,
        "user_id": _user(user_id),
        "shared_scopes": shared_scopes or [],
    }
    result = await handle_get_evaluation_details(args)
    return result[0].text


@mcp.tool(annotations=CREATE_REMOTE)
async def optimize_prompt(
    dataset: DatasetName,
    judge: JudgeName = None,
    initial_prompt: str = "{question}",
    providers: ProvidersList = None,
    max_iterations: int = 3,
    sample_size: int = 10,
    test_holdout: float = 0.4,
    scorers: list = None,
    user_id: str = None,
) -> str:
    """
    Iteratively improve a prompt template against a dataset using
    failure-driven LLM feedback. Analog of skill-creator's run_loop.py.

    Splits the dataset into train (60%) / test (40%). Each iteration:
      1. Score the current prompt on a random train sample.
      2. Show the optimizer LLM the failures + per-scorer improvement
         notes (jury criteria, or RAG/built-in scorer reasons).
      3. The optimizer proposes a new prompt — edits, not rewrites, when
         the current prompt is long and structured.
      4. Repeat up to `max_iterations` or until train converges.
    Finally evaluates every attempted prompt on the held-out test set;
    winner is the highest test score. Ties broken by earlier iter.

    Works with any scorer, not just the jury. When `scorers` names more than
    one, the objective is the MEAN across them — e.g. `["jury", "faithfulness"]`
    optimises rubric quality and groundedness together. RAG scorers require the
    dataset to carry a `retrieval_context` column (see generate_qa_pairs's
    attachSourceContext, or save_dataset).

    Args:
        dataset: Dataset name from list_datasets.
        judge: Judge name from list_judges (provides the jury criteria).
            Required only when `scorers` includes "jury" (the default);
            optional for pure RAG/built-in scorer runs.
        initial_prompt: Starting prompt template. MUST contain `{question}`.
            Defaults to `{question}` (pass-through, no wrapping).
        providers: Provider model IDs. Stored for reference; v1 scores
            in-process via the default Bedrock model singleton.
        max_iterations: Hard ceiling on refinement passes (default 3).
        sample_size: Train samples scored per iteration (default 10).
        test_holdout: Fraction of dataset held out for test scoring (default 0.4).
        scorers: Scorer names to optimise against (default ["jury"]). Any mix of
            "jury", RAG ("faithfulness", "answer_relevancy", "contextual_*"),
            and built-ins ("f1", "exact", ...). Objective = mean across them.

    Returns:
        JSON: optimization_id, winner_iter, winner_test_score, winner_prompt,
        per-iter train pass rates, status.
    """
    _auto_pull(user_id)
    args = {
        "user_id": _user(user_id),
        "dataset": dataset,
        "judge": judge,
        "initial_prompt": initial_prompt,
        "providers": providers or [],
        "max_iterations": max_iterations,
        "sample_size": sample_size,
        "test_holdout": test_holdout,
        "scorers": scorers,
    }
    result = await handle_optimize_prompt(bedrock, args)
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def list_optimizations(
    user_id: str = None,
    limit: LimitParam = 20,
    offset: OffsetParam = 0,
    search: str = "",
    response_format: ResponseFormat = "json",
    shared_scopes: list = None,
) -> str:
    """
    List prompt-optimization runs newest-first.

    Args:
        limit: Page size (default 20).
        offset: Page start (default 0).
        search: Optional substring filter on dataset / initial / winner prompt.
        response_format: "json" (default) or "markdown".

    Returns:
        JSON or markdown listing with pagination metadata.
    """
    _auto_pull(user_id)
    args = {
        "user_id": _user(user_id),
        "limit": limit,
        "offset": offset,
        "search": search,
        "response_format": response_format,
        "shared_scopes": shared_scopes or [],
    }
    result = await handle_list_optimizations(args)
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def get_optimization_details(
    optimization_id: str,
    user_id: str = None,
    shared_scopes: list = None,
) -> str:
    """
    Get the full record for a single optimization run.

    Returns: initial_prompt, winner_prompt, winner_iter, per-iteration
    history (prompt text + train pass rate), per-iteration test scores,
    rationales for each proposal, and metadata (dataset, judge,
    providers, status).

    Args:
        optimization_id: ID from list_optimizations.
    """
    _auto_pull(user_id)
    args = {
        "user_id": _user(user_id),
        "optimization_id": optimization_id,
        "shared_scopes": shared_scopes or [],
    }
    result = await handle_get_optimization_details(args)
    return result[0].text


@mcp.tool(annotations=RUN_REMOTE)
async def run_evaluation(
    configName: ConfigName,
    user_id: str = None,
    generateReport: bool = True,
) -> str:
    """
    Low-level runner for an already-built config. Most callers should use
    `run_evaluation_and_report` instead — that's the one-shot path that
    auto-generates dataset/judge/config and tailors the PDF report with
    caller-supplied context.

    Every successful run auto-generates a PDF report (downloadable from the
    viewer's REPORT button); pass generateReport=False to skip that step.

    Flow:
    1. Runs target model(s) via Inspect AI
    2. Each response evaluated by judges
    3. Results written to .eval log files for viewing

    Concurrency is auto-tuned by Inspect based on provider throttling.

    Args:
        configName: Name of an existing eval config (from create_eval_config).
        generateReport: Auto-generate the PDF report after the run (default True).

    Returns:
        JSON with evaluation results including scores (and report info when
        generateReport is enabled).
    """
    args = {
        "configName": configName,
        "user_id": _user(user_id),
        "generateReport": generateReport,
    }
    result = await handle_run_evaluation(args)
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def list_benchmarks(
    search: BenchmarkSearch = None,
    category: BenchmarkCategory = None,
    limit: LimitParam = 20,
    offset: OffsetParam = 0,
    user_id: str = None,
) -> str:
    """
    Discover every premade benchmark: the ones bundled with this package plus
    the UK AISI `inspect_evals` suite (MMLU, GPQA, GSM8K, ARC, HumanEval,
    TruthfulQA, and ~120 more).

    Bundled entries are flagged `bundled: true` and sort first — they ship with
    the package, so they need no HuggingFace download, no optional dependency
    group and no sandbox. Run anything listed here with `run_benchmark`.

    This is the entry point for running a STANDARD benchmark instead of a
    generated QA dataset. Returns a COMPACT, filtered, paginated list — call
    it with `search`/`category` to narrow rather than paging the whole catalog.
    Then call `get_benchmark_details` for one, and `run_benchmark` to run it.

    Each row includes `needsExtra` (requires an optional dependency group) and
    `needsSandbox` (runs untrusted code; needs Docker/k8s-sandbox) so you know
    what can be run as-is. The response also returns a `categories` histogram.

    Args:
        search: Substring over id/title/description/category (e.g. "reasoning").
        category: Exact category (e.g. "Coding", "Mathematics").
        limit: Page size (default 20).
        offset: Page start (default 0).

    Returns:
        JSON: {total, categories, benchmarks: [{id, title, category, tasks,
        sampleCount, needsExtra, needsSandbox}], hasMore, nextOffset}.
    """
    result = await handle_list_benchmarks({
        "search": search, "category": category, "limit": limit, "offset": offset,
    })
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def get_benchmark_details(
    benchmark_id: BenchmarkId,
    user_id: str = None,
) -> str:
    """
    Full detail for ONE benchmark: description, all runnable task variants
    (with sample counts), the HuggingFace dataset it uses, and whether it
    needs an optional dependency group or a sandbox.

    Use after `list_benchmarks` to pick the exact task name to pass to
    `run_benchmark` (e.g. MMLU exposes `mmlu_0_shot` and `mmlu_5_shot`).

    Args:
        benchmark_id: A benchmark id from list_benchmarks (e.g. "gsm8k").

    Returns:
        JSON with id, title, description, tasks, datasets, needsExtra/
        extraInstall, needsSandbox, and a runHint.
    """
    result = await handle_get_benchmark_details({"benchmark_id": benchmark_id})
    return result[0].text


@mcp.tool(annotations=RUN_REMOTE)
async def run_benchmark(
    task: BenchmarkTaskName,
    providers: ProvidersList,
    limit: int = None,
    task_args: dict = None,
    judge_model: str = None,
    judge_models: list = None,
    max_turns: int = None,
    reasoning_effort: str = None,
    user_id: str = None,
) -> str:
    """
    Run a premade benchmark against one or more models — bundled or `inspect_evals`.

    One entry point for both catalogs; pass any task name from
    `list_benchmarks` and this dispatches correctly. Same subprocess + viewer
    path as run_evaluation either way.

    `inspect_evals` datasets download from HuggingFace at run time, so those
    need outbound network to huggingface.co. Bundled benchmarks ship with the
    package and need nothing.

    `task` accepts a runnable task name (from get_benchmark_details) OR a
    benchmark id that has a single task. Multi-variant benchmarks must be run
    by an explicit task name. Use `limit` to cap samples for a quick smoke run.
    Benchmarks flagged needsExtra/needsSandbox in list_benchmarks return a clear
    error (with the fix) instead of running, unless the requirement is met.

    Args:
        task: Task name or single-task benchmark id (e.g. "gsm8k", "mmlu_0_shot",
            "aiwf_medium_context").
        providers: Model ids to evaluate (from list_available_models). Pass
            several to compare them on identical inputs in one run.
        limit: Optional cap on number of samples (`inspect_evals` only).
        task_args: Optional benchmark parameters, passed as `-T key=value`.
        judge_model: Judge override for judge-scored bundled benchmarks. Hold it
            fixed when comparing target models — the judge is part of the
            measurement.
        judge_models: Opt into a multi-judge jury for judge-scored bundled
            benchmarks: each judge scores the whole transcript independently
            and verdicts are majority-voted per turn (ties fail). Mutually
            exclusive with judge_model. Jury scores are NOT comparable to
            single-judge (upstream-fidelity) runs — hold the jury fixed when
            comparing target models.
        max_turns: Cap the conversation for a cheap smoke run of a multi-turn
            bundled benchmark. Those scores are NOT comparable to a full run.
        reasoning_effort: Run every provider at this reasoning-effort level
            (none|minimal|low|medium|high|xhigh|max). Global for the run —
            call run_benchmark once per level to compare levels on identical
            inputs. Providers whose route cannot honor effort are rejected.

    Returns:
        JSON with success, task, runId, viewerUrl, and a scores summary.
    """
    args = {
        "task": task,
        "providers": providers,
        "limit": limit,
        "task_args": task_args,
        "judge_model": judge_model,
        "judge_models": judge_models,
        "max_turns": max_turns,
        "reasoning_effort": reasoning_effort,
        "user_id": _user(user_id),
    }
    result = await handle_run_benchmark(args)
    return result[0].text


@mcp.tool(annotations=READ_LOCAL)
async def list_bundled_benchmarks(user_id: str = None) -> str:
    """
    Full metadata for the benchmarks bundled with this package.

    These also appear in `list_benchmarks` (flagged `bundled: true`) and run via
    `run_benchmark` like anything else — this tool is the drill-down that returns
    each one's complete `eval.yaml` without paging through ~130 `inspect_evals`
    entries.

    Per benchmark you get: every runnable task with its turn count and
    approximate input-token cost per model, every metric the scorer reports
    (first is the headline), the default judge, upstream provenance (repo,
    license, pinned commit), and caveats that affect how a score should be read.

    Returns:
        JSON: {total, benchmarks: [{id, title, tasks, metrics, judge, source,
        caveats, runHint}]}.
    """
    result = await handle_list_multiturn_benchmarks({"user_id": _user(user_id)})
    return result[0].text


@mcp.tool(annotations=RUN_REMOTE)
async def run_evaluation_and_report(
    user_id: str = None,
    # Standard / prompt-comparison eval inputs (all optional — missing pieces are generated)
    providers: list = None,
    dataset: str = None,
    judge: str = None,
    prompts: str | list = "{question}",
    thinking: str | int | list = None,
    description: str = None,
    judge_models: list = None,
    documents: list = None,
    # Agent eval inputs (alternative path)
    agent_path: str = None,
    agent_entry: str = "run_agent",
    num_samples: NumSamples = 15,
    # Expert mode: user-authored Inspect AI task.py
    task_path: str = None,
    # Shared
    context: str = None,
    monthly_volume: MonthlyVolume = 10000,
) -> str:
    """
    DEFAULT entry point for running an eval. One call, auto-generates missing
    pieces (dataset, judge, config), writes a PDF report.

    Modes — pick by which arg you set:
      • agent_path → agentic eval (everything generated from code)
      • task_path → expert mode: run a user-authored Inspect AI task.py
      • providers (+ optional prompts=[...]) → standard or prompt-comparison eval

    Minimal call:
        run_evaluation_and_report(providers=["bedrock/us.anthropic.claude-sonnet-4-6"])

    Args:
        providers: Target model IDs (required for non-agent modes).
        dataset: Existing dataset name; auto-generated from `documents`/`context` if omitted.
        judge: Existing judge name; auto-generated from the dataset if omitted.
        prompts: Prompt template or list of templates for comparison. Use `{question}`.
        thinking: Thinking-level comparison for the same providers: effort
            strings ("none"|"low"|"medium"|"high"|"xhigh"|"max", Claude 4.6+/5)
            or integer thinking-token budgets >= 1024 (Claude 4.0/4.5). A list
            runs every provider at each level on identical inputs, e.g.
            thinking=["none", "high"]. See create_eval_config for details.
        description: Optional description recorded in the eval.
        judge_models: Optional override list of judge model IDs.
        documents: Doc paths used to ground auto-generated datasets (PDFs/markdown).
        agent_path: Local Python agent file (agentic mode).
        agent_entry: Agent entry function (default: "run_agent").
        num_samples: Test cases when auto-generating (default: 15).
        task_path: Path to a user-authored Inspect AI task.py (expert mode).
        context: Brief description of what's being evaluated; tailors dataset/judge/report.
        monthly_volume: Projected monthly calls for cost projections (default: 10000).

    Returns:
        JSON with eval results, configName, autoGenerated dataset/judge, and report URL.
    """
    if _hosted_mode():
        # task_path / agent_path name a Python file that is executed, and an
        # absolute `documents` entry is copied from anywhere on the server.
        # Registered document names (relative, confined to the caller's
        # documents dir by get_document_content) stay allowed.
        if task_path:
            return _hosted_refusal("task_path")
        if agent_path:
            return _hosted_refusal("agent_path")
        if any(Path(str(doc)).is_absolute() for doc in (documents or [])):
            return _hosted_refusal("An absolute path in documents")

    uid = _user(user_id)
    generated: dict = {}  # track what was auto-created so the caller can see

    # Mode D: expert — run a user-authored Inspect AI task.py as-is.
    # We copy it into the user's configs/ dir so the standard run pipeline
    # (log dir, retry, S3 sync, viewer) picks it up without special-casing.
    if task_path:
        import shutil
        import time as _time
        from eval_mcp.core.user_storage import get_user_dir

        src = Path(task_path)
        if not src.exists() or not src.is_file():
            return json.dumps({
                "success": False,
                "error": f"task_path does not exist: {task_path}",
            }, indent=2)

        config_name = f"custom_task_{int(_time.time() * 1000)}"
        user_dir = get_user_dir(uid)
        configs_dir = user_dir / "configs"
        configs_dir.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, configs_dir / f"{config_name}.py")
        generated["task_path"] = str(src)

    # Mode A: agent eval — analyze_agent_path already auto-generates everything
    # from the agent code (dataset, judge, pipeline stages, config).
    elif agent_path:
        analyze_result = await handle_analyze_agent_path({
            "agentPath": agent_path,
            "agentEntry": agent_entry,
            "user_id": uid,
            "numSamples": num_samples,
            "context": context,
        })
        analyze_data = json.loads(analyze_result[0].text)
        if not analyze_data.get("success"):
            return analyze_result[0].text
        config_name = analyze_data["configName"]
    elif not task_path:
        # Modes B / C: standard or prompt-comparison eval.
        if not providers:
            return json.dumps({
                "success": False,
                "error": "providers is required (list of model IDs). "
                         "For an agent eval pass agent_path instead.",
            }, indent=2)

        # Auto-generate dataset if one wasn't named.
        if not dataset:
            qa_args = {
                "user_id": uid,
                "numSamples": num_samples,
                "prompt": context or description or "",
            }
            if documents:
                # `documents` may be either registered doc names (already under
                # the user's documents dir) OR absolute local paths to arbitrary
                # files. For the latter we copy into the user's documents dir so
                # generate_qa_pairs → get_document_content can find them.
                import shutil as _shutil
                from eval_mcp.core.user_storage import get_user_documents_dir
                docs_dir = get_user_documents_dir(uid)
                resolved_docs = []
                for doc in documents:
                    p = Path(doc)
                    if p.is_absolute() and p.is_file():
                        dest = docs_dir / p.name
                        if not dest.exists() or dest.stat().st_size != p.stat().st_size:
                            _shutil.copy2(p, dest)
                        resolved_docs.append(p.name)
                    else:
                        resolved_docs.append(doc)
                qa_args["documents"] = resolved_docs
            qa_result = await handle_generate_qa_pairs(bedrock, qa_args)
            qa_data = json.loads(qa_result[0].text)
            if not qa_data.get("success"):
                return qa_result[0].text
            dataset = qa_data["dataset"]
            generated["dataset"] = dataset

        # Auto-generate judge if one wasn't named.
        if not judge:
            j_args = {
                "user_id": uid,
                "dataset": dataset,
                "domain": context or description or "general",
            }
            j_result = await handle_generate_judge(bedrock, j_args)
            j_data = json.loads(j_result[0].text)
            if not j_data.get("success"):
                return j_result[0].text
            judge = j_data["name"]
            generated["judge"] = judge

        create_result = await handle_create_eval_config({
            "dataset": dataset,
            "providers": providers,
            "judge": judge,
            "user_id": uid,
            "prompts": prompts,
            "thinking": thinking,
            "description": description,
            "judge_models": judge_models,
        })
        create_data = json.loads(create_result[0].text)
        if not create_data.get("success"):
            return create_result[0].text

        config_name = create_data["configName"]

    # Suppress the eval's auto-open: the viewer would load before the PDF
    # is written and show "no report has been generated yet". We open it
    # ourselves once the report is on disk.
    eval_result = await handle_run_evaluation({
        "configName": config_name,
        "user_id": uid,
        "openViewer": False,
        # This path writes its own report below, tailored with the caller's
        # context and monthly_volume — skip the runner's generic auto-report.
        "generateReport": False,
    })
    eval_data = json.loads(eval_result[0].text)
    eval_data["configName"] = config_name
    if generated:
        eval_data["autoGenerated"] = generated

    if not eval_data.get("success"):
        return json.dumps(eval_data, indent=2)  # propagate eval failure as-is

    run_id = eval_data.get("runId")
    if not run_id:
        eval_data["reportStatus"] = "skipped: no runId returned from eval"
        return json.dumps(eval_data, indent=2)

    report_result = await handle_generate_report({
        "user_id": uid,
        "group_id": run_id,
        "context": context,
        "monthly_volume": monthly_volume,
    })
    report_data = json.loads(report_result[0].text)

    eval_data["report"] = report_data

    viewer_path = f"/results?group={run_id}"
    try:
        from eval_mcp.viewer import ensure_viewer_running
        info = ensure_viewer_running(port=4001, open_path=viewer_path)
        eval_data["viewerUrl"] = info["url"]
        if info.get("browserOpened"):
            eval_data["viewResults"] = (
                f"Viewer already running; opened {info['url']}"
                if info.get("alreadyRunning")
                else f"Started viewer and opened {info['url']}"
            )
        elif info.get("error"):
            eval_data["viewResults"] = (
                f"Could not auto-start viewer ({info['error']}). "
                f"Run `eval-mcp view` manually, then open {info['url']}"
            )
    except Exception as e:
        viewer_base = os.environ.get("EVAL_VIEWER_URL", "http://localhost:4001")
        eval_data["viewResults"] = (
            f"Run `eval-mcp view` in your terminal, then open "
            f"{viewer_base}{viewer_path} ({e})"
        )

    return json.dumps(eval_data, indent=2)


@mcp.tool(annotations=RUN_REMOTE)
async def retry_evaluation(
    user_id: str = None,
) -> str:
    """
    Retry failed or incomplete evaluations.

    Finds evaluations that failed or were interrupted and retries only
    the incomplete samples. Concurrency is auto-tuned by Inspect.

    Returns:
        JSON with retry results
    """
    args = {"user_id": _user(user_id)}
    result = await handle_retry_evaluation(args)
    return result[0].text


@mcp.tool(annotations=CREATE_REMOTE)
async def generate_report(
    group_id: GroupId,
    context: str = None,
    monthly_volume: MonthlyVolume = 10000,
    user_id: str = None,
    shared_scopes: list = None,
) -> str:
    """
    Generate a PDF report for a completed evaluation.

    Combines LLM-generated narrative (objective analysis) with programmatic
    data tables. The report is saved to disk and can be downloaded from
    the viewer at /api/compare/report/{group_id}.

    Call this right after an evaluation completes, optionally passing the
    conversation context so the narrative reflects what the user was
    trying to evaluate.

    Args:
        group_id: Evaluation run ID (runId from run_evaluation response)
        context: Optional brief description of what the user was evaluating
            and why, used to tailor the report narrative
        monthly_volume: Projected monthly call volume for cost projections (default: 10000)

    Returns:
        JSON with report path and download URL
    """
    args = {
        "user_id": _user(user_id),
        "group_id": group_id,
        "context": context,
        "monthly_volume": monthly_volume,
        "shared_scopes": shared_scopes or [],
    }
    result = await handle_generate_report(args)
    return result[0].text


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=False,
    )
)
async def explore_eval_data(
    user_id: str = None,
    code: str = "",
) -> str:
    """
    Explore evaluation data by running Python code against eval logs.

    You have access to these functions and the full Inspect AI log API:
    - list_logs() → list of {"file": path, "run_id": id, "task": name, "model": model, "status": status}
    - read_log(file, header_only=False) → EvalLog object
    - read_sample(file, sample_id) → EvalSample object

    Assign your result to the variable `result`.

    Args:
        code: Python code to execute. Assign result to `result` variable.

    Returns:
        The value of `result` as JSON string.
    """
    from inspect_ai.log import read_eval_log, read_eval_log_sample
    from inspect_ai._view.common import list_eval_logs_async
    from eval_mcp.core.user_storage import get_user_log_dir

    if not code:
        return json.dumps({"error": "code is required"})

    # Fail closed in any hosted/networked mode. This tool runs arbitrary
    # Python; a restricted-builtins exec is NOT a sandbox (attacker code can
    # climb the object graph through any passed-in function's __globals__ to
    # recover os/open), so the only sound boundary is refusing to run it when
    # the driver could be untrusted. It stays available for the local, single-
    # user stdio MCP — its actual purpose — where the operator already has a
    # shell. The hosted EKS deployment runs the MCP with
    # EVAL_MCP_TRANSPORT=http (see helm/eval/templates/deployment.yaml), and
    # the multi-tenant backend agent also hides this tool (backend/core/
    # agent.py HIDDEN_TOOLS) — this is the defense-in-depth second layer.
    if os.environ.get("EVAL_MCP_TRANSPORT", "stdio") != "stdio":
        return json.dumps({
            "error": "explore_eval_data is disabled in hosted mode. It "
                     "executes arbitrary code and is only available on the "
                     "local stdio MCP."
        })

    log_dir = get_user_log_dir(_user(user_id))

    async def _list_logs():
        from inspect_ai.log import read_eval_log_async
        infos = await list_eval_logs_async(log_dir)
        results = []
        for info in infos[:20]:
            try:
                header = await read_eval_log_async(info.name, header_only=True)
                results.append({
                    "file": info.name,
                    "run_id": header.eval.run_id,
                    "task": header.eval.task,
                    "model": header.eval.model,
                    "status": header.status,
                    "samples": header.eval.dataset.samples if header.eval.dataset else 0,
                })
            except Exception:
                pass
        return results

    import asyncio
    logs_list = await _list_logs()

    def list_logs():
        return logs_list

    def read_log(file, header_only=False):
        return read_eval_log(file, header_only=header_only)

    def read_sample(file, sample_id):
        return read_eval_log_sample(file, id=sample_id)

    try:
        local_vars = {
            "list_logs": list_logs,
            "read_log": read_log,
            "read_sample": read_sample,
            "json": json,
        }
        # Runs with full builtins on purpose: this path is reachable only on
        # the local stdio MCP (guarded above), where the operator already has
        # a shell. No pretense of sandboxing here — see the guard's comment.
        exec(code, {"__builtins__": __builtins__}, local_vars)
        result = local_vars.get("result", "No 'result' variable set")
        return json.dumps(result, indent=2, default=str)
    except Exception as e:
        return json.dumps({"error": str(e)})


# ============================================================
# Entrypoint
# ============================================================

def main():
    """Entry point for eval-mcp CLI."""
    transport = os.environ.get("EVAL_MCP_TRANSPORT", "stdio")

    if transport == "http":
        import uvicorn
        from starlette.routing import Route
        from starlette.responses import JSONResponse, Response
        from starlette.middleware.base import BaseHTTPMiddleware

        async def cancel_handler(request):
            user_id = request.path_params["user_id"]
            result = await cancel_user_evaluation(user_id)
            return JSONResponse(result)

        def eval_info_handler(request):
            user_id = request.path_params["user_id"]
            return JSONResponse(get_running_eval_info(user_id))

        # DNS-rebinding protection: reject browser requests whose Origin isn't
        # in our allowlist. Same-origin (no Origin header, or matching host)
        # is always allowed. Override with EVAL_MCP_ALLOWED_ORIGINS=a,b,c.
        default_allowed = {
            f"http://{host}:{port}",
            f"http://localhost:{port}",
            f"http://127.0.0.1:{port}",
        }
        env_allowed = os.environ.get("EVAL_MCP_ALLOWED_ORIGINS", "").strip()
        allowed_origins = (
            {o.strip() for o in env_allowed.split(",") if o.strip()}
            if env_allowed
            else default_allowed
        )

        class OriginValidationMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                origin = request.headers.get("origin")
                if origin and origin not in allowed_origins:
                    return Response(
                        f"Forbidden: Origin {origin!r} not in allowlist. "
                        f"Set EVAL_MCP_ALLOWED_ORIGINS to permit it.",
                        status_code=403,
                    )
                return await call_next(request)

        # mcp 2.x caps Streamable HTTP request bodies at 4 MiB (HTTP 413
        # past it); v1 had no cap. We keep the default deliberately: no
        # caller here sends a large body. The web app truncates to ~11
        # rows before calling analyze_dataset (see
        # _sample_content_for_analysis) and writes the full dataset
        # in-process via save_dataset_to_db, so the file itself never
        # crosses the wire. `save_dataset`'s inline `file_content`
        # parameter is an unused fallback for out-of-tree clients.
        #
        # If a client ever does need to POST something bigger, pass
        # max_request_body_size= here rather than removing the bound.
        app = mcp.streamable_http_app()
        app.add_middleware(OriginValidationMiddleware)
        app.routes.insert(0, Route("/eval-info/{user_id}", eval_info_handler, methods=["GET"]))
        app.routes.insert(0, Route("/cancel/{user_id}", cancel_handler, methods=["POST"]))

        print(f"Starting Eval MCP Server on http://{host}:{port}/mcp")
        uvicorn.run(app, host=host, port=port, log_level="info", timeout_graceful_shutdown=30)
    else:
        mcp.run(transport="stdio")


if __name__ == "__main__":
    main()

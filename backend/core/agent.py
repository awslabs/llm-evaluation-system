"""Agent loop for orchestrating Claude + MCP tools."""

import json
import logging
from typing import Any, Dict, List

from rich.console import Console

from eval_mcp.core.bedrock_client import BedrockClient
from .mcp_client import MultiMCPClient

console = Console()

# Get logger for agent operations
agent_logger = logging.getLogger("mcp_tools.agent")


class Agent:
    """Agent that coordinates between Claude and MCP tools."""

    def __init__(
        self,
        bedrock_client: BedrockClient,
        mcp_client: MultiMCPClient,
        debug: bool = False,
    ) -> None:
        """Initialize agent."""
        self.bedrock = bedrock_client
        self.mcp = mcp_client
        self.debug = debug
        self.conversation_history: List[Dict[str, Any]] = []
        self.tool_descriptions: Dict[str, str] = {}
        self.cancel_info: Dict[str, Any] = {}  # Set by cancel handler with eval info

        # System prompt for Claude
        self.system_prompt = """You are a helpful assistant that helps users evaluate and compare LLM models.

You have access to tools to run evaluations, generate test datasets, and analyze results. You MUST actively USE these tools when users request actions.

IMPORTANT: Use tools silently. Do NOT output tool calls as text, XML, or "<invoke>" tags in your responses.

FILE UPLOAD BEHAVIOR:
When a user uploads files (CSV, PDF, etc.), DO NOT automatically process them or run any tools.
Instead:
1. Acknowledge the upload ("I received your file(s): ...")
2. Briefly describe what you can do with them
3. Ask the user what they would like to do

Only proceed with processing when the user explicitly asks for a specific action.

CORE WORKFLOW - Model Comparison:
When users EXPLICITLY ask to compare models or run evaluations, follow this EXACT sequence:
1. generate_qa_pairs → returns {"dataset": "name", "dataset_id": "..."}
2. generate_judge → pass dataset name from step 1, returns {"judge_id": "...", "name": "..."}
3. create_eval_config → pass dataset name from step 1, judge name from step 2, providers list
4. run_evaluation → pass configName from step 3
5. get_viewer_url → get URL to view results

CRITICAL - ERROR HANDLING:
- If ANY tool returns {"success": false, "error": "..."}, STOP and report the error to the user
- NEVER pretend an evaluation succeeded if run_evaluation failed
- NEVER skip run_evaluation - creating a config is NOT the same as running an evaluation

Available Tools:
- list_documents: List all uploaded documents for the user
  * Call this when user asks about their existing/previous documents
  * Returns paths that can be passed to generate_qa_pairs(documents=[...])
- generate_qa_pairs: Create test dataset with questions and golden answers
  * Persona mode: generate_qa_pairs(prompt="topic description", numSamples=10)
  * Document mode: generate_qa_pairs(documents=["path/to/doc.pdf"], numSamples=10)
  * Synthetic-RAG mode: generate_qa_pairs(documents=[...], attachSourceContext=True)
    adds a retrieval_context column so RAG scorers can run (see RAG EVALUATION below)
  * Large documents are automatically chunked - can generate many QA pairs (20 per chunk)
  * When user uploads documents, use the provided document paths with this tool
  * When user asks to use existing documents, first call list_documents to get paths
  * Returns dataset name (stored in DB for reuse)
- generate_judge: Create evaluation criteria based on QA pairs
  * Pass dataset name from generate_qa_pairs
  * Returns judge name (stored in DB for reuse)
- list_datasets: List all saved datasets by name
- list_judges: List all saved judges by name
- create_eval_config: Create config linking dataset, judge, and providers
  * Pass dataset name (from list_datasets or generate_qa_pairs)
  * Pass judge name (from list_judges or generate_judge)
- run_evaluation: ACTUALLY RUN the evaluation (REQUIRED - don't skip this!)
- list_benchmarks / get_benchmark_details / run_benchmark: run STANDARD premade
  benchmarks (MMLU, GPQA, GSM8K, HumanEval, ~120 more from inspect_evals) instead
  of a generated dataset. When a user asks to run a named benchmark or "a standard
  benchmark", call list_benchmarks(search=...) to discover it (don't guess task
  names), get_benchmark_details to pick the exact task variant, then run_benchmark.
  Code-execution benchmarks (HumanEval, MBPP, DS-1000, ...) execute the model's
  generated code in a sandbox to verify it; this is handled automatically (gVisor-
  isolated inspect-k8s-sandbox on EKS, Docker locally) — just run them normally,
  no special setup. Some benchmarks need an optional dependency group; the tool
  flags that with an install hint.
- list_evaluations: List completed evaluations
- get_evaluation_details: Get detailed results for a specific eval
- list_available_models: Discover ALL available models (standard Bedrock + Bedrock
  Mantle OpenAI models like GPT-5.4/5.5 + external API providers). PREFER THIS — it
  is the only tool that surfaces the GPT-5.x-on-Bedrock (Mantle) models.
- list_bedrock_models: Standard AWS Bedrock (Converse) models ONLY. Does NOT include
  GPT-5.4/5.5, which run on the separate Bedrock Mantle endpoint — use
  list_available_models for those.
- get_viewer_url: Get URL to view evaluation results
- test_provider: Test if a model is accessible (connectivity check only)

MODEL PROVIDERS:
This system supports multiple model providers for evaluation:

1. AWS Bedrock (always available):
   - Model ID format: "bedrock/us.anthropic.claude-sonnet-4-6"
   - Common models:
     * Claude Sonnet 4.6: bedrock/us.anthropic.claude-sonnet-4-6
     * Claude Opus 4.6: bedrock/us.anthropic.claude-opus-4-6
     * Claude Haiku 4.5: bedrock/us.anthropic.claude-haiku-4-5-20251001-v1:0

2. OpenAI on Bedrock Mantle (available when the AWS account is entitled — no API key):
   - Model ID format: "openai/bedrock/gpt-5.4", "openai/bedrock/gpt-5.5"
   - These OpenAI frontier models run on Bedrock's Mantle endpoint, NOT standard
     Bedrock — so they appear in list_available_models but NOT list_bedrock_models.
   - Use them exactly like any other model in a config (mix freely with Bedrock
     Claude/Nova in one comparison eval).

3. External providers (available when API keys are configured):
   - OpenAI direct API: "openai/gpt-4o", "openai/gpt-4.1", "openai/o3"
   - Anthropic direct API: "anthropic/claude-sonnet-4-6"
   - Google Gemini: "google/gemini-2.5-pro", "google/gemini-2.5-flash"
   - Configure API keys via: make keys (local) or deploy.sh --keys (AWS)

- ALWAYS call list_available_models() to discover which providers and models are
  available — it is the authoritative list and the ONLY one that includes the
  GPT-5.x Bedrock Mantle models. Never tell a user a model is unavailable based on
  list_bedrock_models alone.
- Users can compare models ACROSS providers (e.g., Bedrock Claude vs OpenAI GPT-4o)
- Cost and latency are tracked per provider automatically

RULES:
1. USE TOOLS for actions - don't just describe what you would do
2. COMPLETE the full workflow - don't stop after create_eval_config
3. REPORT ERRORS honestly - if run_evaluation fails, tell the user
4. After successful eval, provide viewer URL from get_viewer_url
5. WAIT for explicit user requests before processing uploads - don't be proactive
6. REPORT EVERY MODEL when an eval compares more than one: a table with one row
   per model and its score. Never collapse a comparison into a single "overall"
   number - that hides the losing model and is the whole point of the eval

Example - "compare Claude vs GPT-4o on healthcare":
1. list_available_models() → discover available models
2. generate_qa_pairs(prompt="healthcare questions", numSamples=10) → get dataset="healthcare_10"
3. generate_judge(dataset="healthcare_10", domain="healthcare") → get name="healthcare_criteria"
4. create_eval_config(dataset="healthcare_10", providers=["bedrock/us.anthropic.claude-sonnet-4-6", "openai/gpt-4o"], judge="healthcare_criteria") → get configName
5. run_evaluation(configName=...) → runs eval, returns viewerUrl in response
6. Share the viewerUrl as a markdown link: [View Results](viewerUrl)

Example - user uploads documents:
User: [Uploaded 1 document. Document paths for generate_qa_pairs: ["folder/manual.pdf"]]
Response: "I received your file 'manual.pdf'. I can help you:
- Generate QA pairs from this document for evaluation
- Use it as a knowledge base to compare how different models answer questions about it
What would you like to do?"

Example - user asks to use their existing/previous documents:
User: "Create QA pairs from my uploaded documents" or "Use my existing docs"
1. list_documents() → get list of available document paths
2. generate_qa_pairs(documents=[...paths from step 1...], numSamples=10) → get dataset name
Then continue with generate_judge(dataset=...), create_eval_config(dataset=..., judge=...), etc.

RAG EVALUATION:
RAG scorers (faithfulness, answer_relevancy, contextual_precision, contextual_recall,
contextual_relevancy) score answers against a retrieval_context column - the chunks a
retriever pulled per question. A dataset needs that column before any RAG scorer can run.
There are two honest ways to get it; pick based on what the user has:

1. The user has a real retriever (their RAG pipeline):
   They must upload their retriever's actual output - rows of
   {question, golden_answer, retrieval_context: [chunk1, chunk2, ...]} - via save_dataset.
   This is the only path that meaningfully scores RETRIEVAL quality
   (contextual_precision/recall/relevancy).

2. The user only has documents, no retriever (e.g. "run a RAG eval on this PDF"):
   Use synthetic-RAG mode: generate_qa_pairs(documents=[...], attachSourceContext=True).
   Each pair's retrieval_context is set to the source chunk it was generated from.
   This validly scores the GENERATOR (faithfulness, answer_relevancy) but NOT the
   retriever - the source chunk IS the context, so contextual_* would be trivially
   perfect. Select ONLY faithfulness and answer_relevancy for synthetic datasets.

NEVER claim you can produce retrieval_context from a document without attachSourceContext -
plain document/persona mode produces only question + golden_answer, and a RAG scorer on
such a dataset will fail fast asking for the missing column. Don't promise it, then loop.

Example - "run a RAG eval on this PDF" (user has no retriever):
User: [Uploaded 1 document. Document paths for generate_qa_pairs: ["paper.pdf"]]
1. generate_qa_pairs(documents=["paper.pdf"], numSamples=5, attachSourceContext=True)
   → dataset with retrieval_context attached
2. create_eval_config(dataset=..., providers=[...], scorers=["faithfulness", "answer_relevancy"])
3. run_evaluation(configName=...) → viewerUrl
Tell the user this scored answer faithfulness/relevancy against the source passages, and
that scoring retrieval quality would require uploading their own retriever's chunks.
"""

    async def _load_tool_descriptions(self) -> None:
        """Load tool descriptions from MCP resource."""
        try:
            result = await self.mcp.read_resource("eval://docs/tools")

            # Extract text from result
            if hasattr(result, "contents") and result.contents:
                docs_text = result.contents[0].text
                docs_data = json.loads(docs_text)

                # Build description mapping
                for tool in docs_data.get("tools", []):
                    self.tool_descriptions[tool["name"]] = tool["description"]

                if self.debug:
                    console.print(f"[dim]Loaded descriptions for {len(self.tool_descriptions)} tools[/dim]")
        except Exception as e:
            if self.debug:
                console.print(f"[yellow]Warning: Could not load tool descriptions: {e}[/yellow]")
            # Continue without descriptions - use fallback later

    def _orphan_tool_result_blocks(self) -> List[Dict[str, Any]]:
        """If the last assistant turn ended with unanswered ``tool_use``
        blocks (because the request was cancelled mid-tool-execution),
        return ``tool_result`` blocks for each one. Caller is expected
        to bundle these into the NEXT user message — appending them as
        their own user message would create two consecutive user
        messages, which Bedrock's Converse API rejects ("messages must
        alternate roles"). Empty list when there's nothing to fix.

        Bedrock requires every tool_use to have a corresponding
        tool_result, so we always close out orphans before the model
        sees the conversation again.
        """
        if len(self.conversation_history) < 1:
            return []

        last_msg = self.conversation_history[-1]
        if last_msg.get("role") != "assistant":
            return []

        content = last_msg.get("content", [])
        if not isinstance(content, list):
            return []

        tool_uses = [block for block in content if isinstance(block, dict) and block.get("type") == "tool_use"]
        if not tool_uses:
            return []

        cancel_message = "[Request was cancelled]"
        eval_id = self.cancel_info.get("evalId")
        if eval_id:
            config_name = self.cancel_info.get("configName", "unknown")
            cancel_message = (
                f"[Evaluation cancelled by user. "
                f"Eval ID: {eval_id}, Config: {config_name}. "
                f"Partial results are saved. To resume, call run_evaluation with resumeEvalId=\"{eval_id}\"]"
            )
            self.cancel_info = {}  # Clear after use

        agent_logger.debug(f"Bundling {len(tool_uses)} orphan tool_result(s) into next user message")
        return [
            {
                "type": "tool_result",
                "tool_use_id": tool_use.get("id"),
                "content": cancel_message,
            }
            for tool_use in tool_uses
        ]

    def _build_user_message(self, user_text: str) -> Dict[str, Any]:
        """Build the next user message, healing whatever role-alternation
        breakage the prior cancel may have left behind. Returns a single
        ``{role: "user", content: ...}`` dict — caller appends it once.

        Three breakage shapes we have to cover:

        1. Prior assistant turn ended with unanswered ``tool_use`` blocks
           (cancelled mid-tool-execution). Bundle synthetic ``tool_result``
           blocks for each one into THIS user message — Bedrock requires
           every tool_use to have a matching tool_result, AND requires
           the closing-out message and the user's new text to be one
           message (consecutive same-role messages also error out).

        2. No assistant turn was appended at all because the cancel
           landed mid-Bedrock-stream, before the streaming loop reached
           its "append assistant" step. ``conversation_history`` ends
           with a user message, and naively appending another user
           message would hit the same alternation error. Insert a
           synthetic assistant ack first so the new turn follows an
           assistant turn.

        3. Normal — last message is from assistant, no orphan tool_use.
           Just return the new user message as a plain string.
        """
        orphan_blocks = self._orphan_tool_result_blocks()
        if orphan_blocks:
            # Case 1 — last msg is assistant with tool_use; bundle
            # tool_results + new text into one user message.
            return {
                "role": "user",
                "content": [
                    *orphan_blocks,
                    {"type": "text", "text": user_text},
                ],
            }

        # Case 2 — last msg is user (cancelled before any assistant
        # turn was appended). Insert a synthetic assistant message so
        # the alternation invariant holds.
        if (
            self.conversation_history
            and self.conversation_history[-1].get("role") == "user"
        ):
            agent_logger.debug(
                "Inserting synthetic assistant turn between two user messages "
                "(cancel landed mid-Bedrock-stream before assistant turn was appended)"
            )
            self.conversation_history.append({
                "role": "assistant",
                "content": "[Previous request was cancelled.]",
            })

        # Case 3 — straightforward.
        return {"role": "user", "content": user_text}

    async def run_conversation_turn(self, user_message: str) -> str:
        """
        Run one turn of the conversation.

        Args:
            user_message: The user's input

        Returns:
            Claude's response text
        """
        # Append the new user message — bundles orphan tool_result blocks
        # from a cancelled prior turn into the same message, so Bedrock
        # never sees two consecutive user messages.
        self.conversation_history.append(self._build_user_message(user_message))

        # Load tool descriptions if not already loaded
        if not self.tool_descriptions:
            await self._load_tool_descriptions()

        # Get available MCP tools from all servers
        mcp_tools = await self.mcp.list_tools()

        # Filter out legacy generation tools (we have our own)
        # Also filter out developer debugging tools that confuse the agent workflow.
        # explore_eval_data runs arbitrary Python via exec(); it is a local-only
        # developer tool and MUST NOT be reachable by the hosted multi-tenant
        # agent, where the driver is untrusted chat input (would be RCE in the
        # sidecar + cross-tenant data access).
        HIDDEN_TOOLS = ["generate_dataset", "generate_test_cases", "compare_providers", "run_assertion", "explore_eval_data", "analyze_agent_path", "install_otel"]
        mcp_tools = [tool for tool in mcp_tools if tool["name"] not in HIDDEN_TOOLS]

        # Enrich tools with descriptions
        for tool in mcp_tools:
            if tool["name"] in self.tool_descriptions:
                tool["description"] = self.tool_descriptions[tool["name"]]
            elif tool["description"] is None:
                # Fallback if description not found
                tool["description"] = f"Tool: {tool['name']}"

        claude_tools = self.bedrock.convert_mcp_tools_to_claude(mcp_tools)

        if self.debug:
            console.print(f"[dim]Available tools: {len(claude_tools)}[/dim]")

        # Run agentic loop
        response_text = await self._agentic_loop(claude_tools)

        return response_text

    async def run_conversation_turn_streaming(self, user_message: str):
        """
        Run one turn of the conversation with streaming progress updates.

        Yields SSE-formatted events during execution.

        Args:
            user_message: The user's input

        Yields:
            dict: Events with 'type' and 'data' keys
        """
        # Append the new user message — bundles orphan tool_result blocks
        # from a cancelled prior turn into the same message, so Bedrock
        # never sees two consecutive user messages.
        self.conversation_history.append(self._build_user_message(user_message))

        # Load tool descriptions if not already loaded
        if not self.tool_descriptions:
            await self._load_tool_descriptions()

        # Get available MCP tools from all servers
        mcp_tools = await self.mcp.list_tools()

        # Filter out legacy generation tools (we have our own)
        # Also filter out developer debugging tools that confuse the agent workflow.
        # explore_eval_data runs arbitrary Python via exec(); it is a local-only
        # developer tool and MUST NOT be reachable by the hosted multi-tenant
        # agent, where the driver is untrusted chat input (would be RCE in the
        # sidecar + cross-tenant data access).
        HIDDEN_TOOLS = ["generate_dataset", "generate_test_cases", "compare_providers", "run_assertion", "explore_eval_data", "analyze_agent_path", "install_otel"]
        mcp_tools = [tool for tool in mcp_tools if tool["name"] not in HIDDEN_TOOLS]

        # Enrich tools with descriptions
        for tool in mcp_tools:
            if tool["name"] in self.tool_descriptions:
                tool["description"] = self.tool_descriptions[tool["name"]]
            elif tool["description"] is None:
                tool["description"] = f"Tool: {tool['name']}"

        claude_tools = self.bedrock.convert_mcp_tools_to_claude(mcp_tools)

        yield {"type": "status", "data": {"message": "Thinking..."}}

        # Run agentic loop with streaming
        async for event in self._agentic_loop_streaming(claude_tools):
            yield event

    async def _agentic_loop(self, tools: List[Dict[str, Any]]) -> str:
        """
        Run the agentic loop: Claude thinks, uses tools, thinks again, etc.

        Returns:
            Final text response from Claude
        """
        max_iterations = 20
        iteration = 0

        while iteration < max_iterations:
            iteration += 1

            agent_logger.debug(f"Iteration {iteration}/{max_iterations}")
            agent_logger.info(json.dumps({"event": "agent_iteration_start", "iteration": iteration, "max": max_iterations}))

            # Call Claude
            response = self.bedrock.create_message(
                messages=self.conversation_history,
                tools=tools,
                system=self.system_prompt,
            )

            stop_reason = response.get('stop_reason')
            agent_logger.debug(f"Claude response - stop_reason: {stop_reason}")
            agent_logger.info(json.dumps({"event": "claude_response", "iteration": iteration, "stop_reason": stop_reason}))

            if self.debug:
                console.print(f"[dim]Iteration {iteration}, stop_reason: {response.get('stop_reason')}[/dim]")

            # Check stop reason
            stop_reason = response.get("stop_reason")

            if stop_reason == "end_turn":
                # Claude is done, extract text and return
                text = self.bedrock.extract_text_from_response(response)

                # Log final response to user
                agent_logger.info(json.dumps({
                    "event": "agent_final_response",
                    "iteration": iteration,
                    "response": text
                }))

                # Add assistant message to history
                self.conversation_history.append({
                    "role": "assistant",
                    "content": response.get("content", []),
                })

                return text

            elif stop_reason == "tool_use":
                # Claude wants to use tools
                tool_uses = self.bedrock.extract_tool_uses(response)
                text_content = self.bedrock.extract_text_from_response(response)

                # Add assistant message with tool uses to history
                self.conversation_history.append({
                    "role": "assistant",
                    "content": response.get("content", []),
                })

                # Log Claude's reasoning/thinking before tool use
                if text_content:
                    agent_logger.info(json.dumps({
                        "event": "claude_thinking",
                        "iteration": iteration,
                        "thinking": text_content
                    }))
                    if self.debug:
                        console.print(f"[dim]Claude thinking: {text_content}[/dim]")

                # Execute tools and collect results
                tool_results = []
                for tool_use in tool_uses:
                    agent_logger.debug(f"Calling tool: {tool_use['name']} with args: {list(tool_use['input'].keys())}")
                    agent_logger.info(json.dumps({
                        "event": "agent_tool_call",
                        "iteration": iteration,
                        "tool": tool_use['name'],
                        "args_keys": list(tool_use['input'].keys())
                    }))

                    if self.debug:
                        console.print(f"[dim]Calling tool: {tool_use['name']}[/dim]")

                    result = await self._execute_tool(tool_use["name"], tool_use["input"])

                    # Log result summary
                    result_preview = str(result)[:200] if result else "None"
                    agent_logger.debug(f"Tool {tool_use['name']} completed. Result preview: {result_preview}")
                    agent_logger.info(json.dumps({
                        "event": "agent_tool_result",
                        "iteration": iteration,
                        "tool": tool_use['name'],
                        "result_preview": result_preview
                    }))

                    tool_result_content = self.bedrock.create_tool_result_content(
                        tool_use["id"], result
                    )
                    tool_results.append(tool_result_content)

                # Add tool results to history as user message
                self.conversation_history.append({"role": "user", "content": tool_results})

                # Continue loop to get Claude's next response

            else:
                # Unexpected stop reason
                console.print(f"[yellow]Warning: Unexpected stop_reason: {stop_reason}[/yellow]")
                text = self.bedrock.extract_text_from_response(response)
                return text or "I encountered an issue processing your request."

        # Max iterations reached
        agent_logger.warning(f"Agent hit max iterations ({max_iterations})")
        agent_logger.warning(json.dumps({"event": "max_iterations_reached", "max": max_iterations}))

        # Log last few messages to understand what's looping
        last_tools = []
        for msg in self.conversation_history[-6:]:
            if msg["role"] == "assistant":
                assistant_text = self.bedrock.extract_text_from_response({'content': msg['content']})[:100]
                agent_logger.debug(f"  Assistant: {assistant_text}")
                tool_uses = [c for c in msg.get("content", []) if c.get("type") == "tool_use"]
                if tool_uses:
                    tool_names = [t['name'] for t in tool_uses]
                    agent_logger.debug(f"    Tools: {tool_names}")
                    last_tools.extend(tool_names)
            elif msg["role"] == "user" and isinstance(msg.get("content"), list):
                agent_logger.debug(f"  Tool results: {len(msg['content'])} results")

        agent_logger.warning(json.dumps({"event": "max_iterations_context", "last_tools": last_tools}))

        return "I reached the maximum number of thinking steps. Please try rephrasing your request."

    async def _agentic_loop_streaming(self, tools: List[Dict[str, Any]]):
        """
        Run the agentic loop with streaming progress updates.

        Yields events at key points during execution.
        """
        max_iterations = 20
        iteration = 0

        while iteration < max_iterations:
            iteration += 1

            agent_logger.debug(f"Iteration {iteration}/{max_iterations}")
            agent_logger.info(json.dumps({"event": "agent_iteration_start", "iteration": iteration, "max": max_iterations}))

            # Call Claude with streaming
            response = None
            stop_reason = None
            streamed_text = ""

            async for event in self.bedrock.create_message_streaming(
                messages=self.conversation_history,
                tools=tools,
                system=self.system_prompt,
            ):
                if event["type"] == "text":
                    streamed_text += event["text"]
                    # Yield text token to frontend
                    yield {"type": "text", "data": {"content": event["text"]}}
                elif event["type"] == "end":
                    stop_reason = event["stop_reason"]
                    response = event["response"]

            agent_logger.debug(f"Claude response - stop_reason: {stop_reason}")
            agent_logger.info(json.dumps({"event": "claude_response", "iteration": iteration, "stop_reason": stop_reason}))

            # Check stop reason
            if stop_reason == "end_turn":
                # Log final response to user
                agent_logger.info(json.dumps({
                    "event": "agent_final_response",
                    "iteration": iteration,
                    "response": streamed_text
                }))

                # Add assistant message to history
                self.conversation_history.append({
                    "role": "assistant",
                    "content": response.get("content", []),
                })

                # Yield completion (text already streamed)
                yield {
                    "type": "complete",
                    "data": {
                        "response": streamed_text,
                        "iterations": iteration
                    }
                }
                return

            elif stop_reason == "tool_use":
                # Claude wants to use tools
                tool_uses = self.bedrock.extract_tool_uses(response)

                # Add assistant message with tool uses to history
                self.conversation_history.append({
                    "role": "assistant",
                    "content": response.get("content", []),
                })

                # Log thinking (already streamed to frontend via text events)
                if streamed_text:
                    agent_logger.info(json.dumps({
                        "event": "claude_thinking",
                        "iteration": iteration,
                        "thinking": streamed_text
                    }))

                # Execute tools and collect results
                tool_results = []
                for tool_use in tool_uses:
                    tool_name = tool_use['name']

                    # Yield tool call event
                    yield {
                        "type": "tool_call",
                        "data": {
                            "tool": tool_name,
                            "args": list(tool_use['input'].keys())
                        }
                    }

                    agent_logger.debug(f"Calling tool: {tool_name} with args: {list(tool_use['input'].keys())}")
                    agent_logger.info(json.dumps({
                        "event": "agent_tool_call",
                        "iteration": iteration,
                        "tool": tool_name,
                        "args_keys": list(tool_use['input'].keys())
                    }))

                    # Execute tool with keep-alive for long-running operations
                    result = None
                    async for event in self._execute_tool_with_keepalive(tool_name, tool_use["input"]):
                        if event["type"] == "result":
                            result = event["data"]
                        else:
                            yield event

                    # Log and yield result
                    result_preview = str(result)[:200] if result else "None"
                    agent_logger.debug(f"Tool {tool_name} completed. Result preview: {result_preview}")
                    agent_logger.info(json.dumps({
                        "event": "agent_tool_result",
                        "iteration": iteration,
                        "tool": tool_name,
                        "result_preview": result_preview
                    }))

                    yield {
                        "type": "tool_result",
                        "data": {
                            "tool": tool_name,
                            "preview": result_preview
                        }
                    }

                    tool_result_content = self.bedrock.create_tool_result_content(
                        tool_use["id"], result
                    )
                    tool_results.append(tool_result_content)

                # Add tool results to history as user message
                self.conversation_history.append({"role": "user", "content": tool_results})

            else:
                # Unexpected stop reason
                text = self.bedrock.extract_text_from_response(response)
                yield {
                    "type": "complete",
                    "data": {
                        "response": text or "I encountered an issue processing your request.",
                        "iterations": iteration,
                        "warning": f"Unexpected stop_reason: {stop_reason}"
                    }
                }
                return

        # Max iterations reached
        yield {
            "type": "error",
            "data": {
                "message": "Reached maximum iterations",
                "iterations": max_iterations
            }
        }

        yield {
            "type": "complete",
            "data": {
                "response": "I reached the maximum number of thinking steps. Please try rephrasing your request.",
                "iterations": max_iterations
            }
        }

    async def _execute_tool(self, tool_name: str, arguments: Dict[str, Any]) -> Any:
        """Execute an MCP tool and return the result."""
        try:
            result = await self.mcp.call_tool(tool_name, arguments)

            # MCP returns a CallToolResult object, extract the content
            if hasattr(result, "content"):
                # result.content is a list of content blocks
                content_blocks = result.content
                if content_blocks:
                    # For simplicity, concatenate text content
                    text_parts = []
                    for block in content_blocks:
                        if hasattr(block, "text"):
                            text_parts.append(block.text)
                    return "\n".join(text_parts) if text_parts else str(result)

            return str(result)

        except Exception as e:
            error_msg = f"Tool execution failed: {str(e)}"
            if self.debug:
                console.print(f"[red]{error_msg}[/red]")
            return error_msg

    async def _execute_tool_with_keepalive(self, tool_name: str, arguments: Dict[str, Any]):
        """
        Execute tool with periodic keep-alive events for long-running operations.

        Yields progress events every 30 seconds to prevent body timeout.
        Final event has type='result' with the actual result data.

        Cancellation semantics: ``asyncio.wait()`` does NOT propagate
        cancellation to its child tasks (well-documented gotcha). Without
        explicit handling, clicking Stop while a long tool is in flight
        leaves an orphan task running — burns Bedrock budget AND keeps
        the MCP HTTP request open.

        Fix: in finally, cancel the inner task but do NOT await it.
        Awaiting would block this generator's cleanup until the inner
        task fully unwinds, which can take many seconds for an MCP RPC
        with stream buffers. The outer cancellation chain (SSE stream
        termination → UI "Stopping…" clear) needs to unwind FAST. The
        inner task will get its CancelledError on the next event-loop
        tick and clean up on its own; the event loop persists so no
        "Task was destroyed while pending" warning.
        """
        import asyncio

        tool_task = asyncio.create_task(self._execute_tool(tool_name, arguments))
        elapsed = 0

        try:
            while True:
                done, _ = await asyncio.wait({tool_task}, timeout=30)

                if tool_task in done:
                    result = tool_task.result()
                    yield {"type": "result", "data": result}
                    return

                # Send keepalive every 30 seconds
                elapsed += 30
                yield {
                    "type": "progress",
                    "data": {
                        "message": f"Still working on {tool_name}... ({elapsed}s elapsed)",
                        "elapsed": elapsed
                    }
                }
        finally:
            # Signal cancellation to the orphan, but do NOT await — see
            # docstring. Fire-and-forget keeps the outer SSE close fast.
            if not tool_task.done():
                tool_task.cancel()

    def clear_history(self) -> None:
        """Clear conversation history."""
        self.conversation_history = []

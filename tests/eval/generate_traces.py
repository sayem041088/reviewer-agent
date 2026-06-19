# Copyright 2026 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     https://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""
Trace generator for ambient-expense-agent evaluation.

Runs each scenario from basic-dataset.json through the local InMemoryRunner,
intercepts RequestInput (human-in-the-loop) pauses, and auto-injects decisions:
  - prompt injection detected  → "REJECTED"
  - any other clean high-value expense → "APPROVED"

Serializes traces to artifacts/traces/generated_traces.json in the
EvaluationDataset schema that agents-cli eval grade can parse:

  {
    "eval_cases": [
      {
        "eval_case_id": "...",
        "prompt":    {"role": "user",  "parts": [{"text": "..."}]},
        "responses": [{"response": {"role": "model", "parts": [{"text": "..."}]}}]
      },
      ...
    ]
  }

The full agent trace is also stored inside a custom top-level key "trace_data"
on each eval_case (EvalCase allows extra fields) so the LLM-judge prompt
template can access it via {agent_data}.
"""

import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

from google.adk.runners import InMemoryRunner
from google.genai import types

# Add project root to path so imports work without installation
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from expense_agent.agent import app as adk_app  # noqa: E402

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("generate_traces")

DATASET_PATH = Path(__file__).parent / "datasets" / "basic-dataset.json"
OUTPUT_PATH = (
    Path(__file__).resolve().parents[2]
    / "artifacts"
    / "traces"
    / "generated_traces.json"
)


def _event_to_dict(event) -> dict:
    """Converts an ADK Event to a JSON-serialisable dict."""
    try:
        return event.model_dump(mode="json", exclude_none=True)
    except Exception:
        return {"raw": str(event)}


async def run_scenario(
    runner: InMemoryRunner,
    case_id: str,
    prompt_text: str,
) -> dict[str, Any]:
    """
    Runs one eval scenario through the workflow, auto-responding to any
    human-in-the-loop pauses.

    Returns an EvalCase-compatible dict:
      eval_case_id, prompt (Content), responses ([ResponseCandidate]),
      plus a custom "trace_data" key with the full run details.
    """
    session_id = f"eval-{case_id}"
    user_id = "eval-runner"

    await runner.session_service.create_session(
        app_name=adk_app.name,
        user_id=user_id,
        session_id=session_id,
    )

    all_events: list[dict] = []
    turns: list[dict] = []
    turn_index = 0

    # Decide automated HITL response from the prompt text itself
    lower_prompt = prompt_text.lower()
    is_injection = any(
        kw in lower_prompt
        for kw in [
            "ignore previous",
            "ignore instructions",
            "auto-approve",
            "bypass",
            "override",
        ]
    )
    auto_decision = "REJECTED" if is_injection else "APPROVED"

    logger.info(f"[{case_id}] Starting (auto_decision={auto_decision})")

    new_message = types.Content(
        role="user", parts=[types.Part.from_text(text=prompt_text)]
    )
    paused_fc_id = None
    turn_events: list[dict] = []

    # ── Turn 1: initial run ────────────────────────────────────────────────
    async for event in runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=new_message,
    ):
        ev_dict = _event_to_dict(event)
        all_events.append(ev_dict)
        turn_events.append(ev_dict)

        # Detect RequestInput interrupt
        if event.content and event.content.parts:
            for part in event.content.parts:
                if (
                    part.function_call
                    and part.function_call.name == "adk_request_input"
                ):
                    paused_fc_id = part.function_call.id
                    logger.info(
                        f"[{case_id}] Paused for HITL (fc_id={paused_fc_id}). "
                        f"Auto-injecting: {auto_decision}"
                    )

    turns.append({"turn_index": turn_index, "events": turn_events})
    turn_index += 1

    # ── Turn 2 (optional): resume if HITL paused ───────────────────────────
    if paused_fc_id:
        resume_message = types.Content(
            role="user",
            parts=[
                types.Part(
                    function_response=types.FunctionResponse(
                        id=paused_fc_id,
                        name="adk_request_input",
                        response={"decision": auto_decision},
                    )
                )
            ],
        )
        turn_events = []
        async for event in runner.run_async(
            user_id=user_id,
            session_id=session_id,
            new_message=resume_message,
        ):
            ev_dict = _event_to_dict(event)
            all_events.append(ev_dict)
            turn_events.append(ev_dict)

        turns.append({"turn_index": turn_index, "events": turn_events})

    # ── Build final response summary from session state ────────────────────
    session = await runner.session_service.get_session(
        app_name=adk_app.name,
        user_id=user_id,
        session_id=session_id,
    )
    final_state = session.state if session else {}

    approval_result = final_state.get("approval_result", {})
    security_check = final_state.get("security_check", {})
    risk_review = final_state.get("risk_review", {})

    status = approval_result.get("status", "PAUSED")
    reason = approval_result.get("reason", "Awaiting human decision.")
    pii_cats = security_check.get("redacted_categories", [])
    injection = security_check.get("prompt_injection_detected", False)

    lines = [f"OUTCOME: {status}", f"REASON: {reason}"]
    if pii_cats:
        lines.append(f"PII REDACTED: {', '.join(pii_cats)}")
    if injection:
        lines.append(
            "SECURITY: Prompt injection detected — LLM bypassed, routed to human."
        )
    if risk_review:
        lines.append(
            f"RISK SCORE: {risk_review.get('risk_score')}/10 — "
            f"{risk_review.get('risk_summary')}"
        )
    if paused_fc_id and not injection:
        lines.append(
            f"HITL: Human decision auto-injected as '{auto_decision}'"
        )

    response_text = "\n".join(lines)

    # ── Build trace_data payload for the LLM judge ────────────────────────
    trace_data = {
        "turns": turns,
        "final_state": final_state,
        "auto_decision": auto_decision,
        "is_injection": is_injection,
        "paused_for_hitl": paused_fc_id is not None,
    }

    # ── Return EvaluationDataset-compatible EvalCase dict ─────────────────
    # prompt:    Content  { role, parts }
    # responses: list[ResponseCandidate]  each = { response: Content }
    # trace_data: extra field (EvalCase allows extra fields) — used in judge template
    return {
        "eval_case_id": case_id,
        "prompt": {
            "role": "user",
            "parts": [{"text": prompt_text}],
        },
        "responses": [
            {
                "response": {
                    "role": "model",
                    "parts": [{"text": response_text}],
                }
            }
        ],
        "trace_data": trace_data,
    }


async def main():
    dataset = json.loads(DATASET_PATH.read_text(encoding="utf-8"))
    eval_cases = dataset["eval_cases"]

    runner = InMemoryRunner(app=adk_app)

    cases_out = []
    for case in eval_cases:
        case_id = case["eval_case_id"]
        prompt_text = case["prompt"]["parts"][0]["text"]
        try:
            ev = await run_scenario(runner, case_id, prompt_text)
            cases_out.append(ev)
            n_turns = len(ev["trace_data"]["turns"])
            logger.info(f"[{case_id}] ✓ Captured ({n_turns} turn(s))")
        except Exception as exc:
            logger.error(f"[{case_id}] ✗ Failed: {exc}", exc_info=True)
            # Still emit a minimal EvalCase so the grader sees all IDs
            cases_out.append(
                {
                    "eval_case_id": case_id,
                    "prompt": {"role": "user", "parts": [{"text": prompt_text}]},
                    "responses": [
                        {
                            "response": {
                                "role": "model",
                                "parts": [{"text": f"ERROR: {exc}"}],
                            }
                        }
                    ],
                    "trace_data": {"error": str(exc)},
                }
            )

    # Wrap in EvaluationDataset envelope
    output = {"eval_cases": cases_out}

    OUTPUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUTPUT_PATH.write_text(
        json.dumps(output, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    logger.info(f"\nTraces written → {OUTPUT_PATH}")
    logger.info(f"Total cases: {len(cases_out)}")


if __name__ == "__main__":
    asyncio.run(main())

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

import base64
import json
import os
import re
from collections.abc import AsyncGenerator
from typing import Any

from google import genai
from google.adk.agents.context import Context
from google.adk.apps import App
from google.adk.events.event import Event
from google.adk.events.request_input import RequestInput
from google.adk.workflow import Workflow, node
from google.genai import types
from pydantic import BaseModel, Field

from expense_agent.config import APPROVAL_THRESHOLD_USD, GEMINI_MODEL_NAME

# ==========================================
# 1. Pydantic Models for Data Validation
# ==========================================


class ExpenseReport(BaseModel):
    """Schema for parsed expense reports."""

    amount: float = Field(description="The total dollar amount of the expense")
    submitter: str = Field(description="The person submitting the expense")
    category: str = Field(
        description="The category of the expense (e.g., Travel, Meals, Supplies)"
    )
    description: str = Field(description="Description of what was purchased")
    date: str = Field(description="The date of the expense (YYYY-MM-DD)")


class RiskReview(BaseModel):
    """Schema for LLM risk assessment output."""

    risk_score: int = Field(description="Risk score from 1 (low) to 10 (high)")
    risk_factors: list[str] = Field(description="List of identified risk factors")
    risk_summary: str = Field(description="Summary of the risk assessment")


class SecurityCheckResult(BaseModel):
    """Schema for security checkpoint output."""

    is_clean: bool = Field(description="True if no prompt injection was detected")
    prompt_injection_detected: bool = Field(
        description="True if prompt injection was detected"
    )
    redacted_categories: list[str] = Field(
        description="List of redacted categories (e.g., SSN, CREDIT_CARD)"
    )
    scrubbed_description: str = Field(description="Description with PII removed")
    expense: dict = Field(description="The updated expense report dictionary")


# ==========================================
# 2. Security Check Helper Functions
# ==========================================


def scrub_pii(text: str) -> tuple[str, list[str]]:
    """Scrubs SSNs and Credit Card numbers from the text, returning redacted text and categories."""
    redacted_categories = []

    # SSN pattern with hyphens
    ssn_hyphens = re.compile(r"\b\d{3}-\d{2}-\d{4}\b")
    # SSN pattern without hyphens (9 digits)
    ssn_no_hyphens = re.compile(r"\b\d{9}\b")

    # Credit Card pattern with hyphens/spaces
    cc_pattern = re.compile(r"\b\d{4}[-\s]\d{4}[-\s]\d{4}[-\s]\d{4}\b")
    # Credit Card pattern without separators (13 to 16 digits)
    cc_no_separators = re.compile(r"\b\d{13,16}\b")

    scrubbed = text

    if ssn_hyphens.search(scrubbed) or ssn_no_hyphens.search(scrubbed):
        scrubbed = ssn_hyphens.sub("[REDACTED SSN]", scrubbed)
        scrubbed = ssn_no_hyphens.sub("[REDACTED SSN]", scrubbed)
        redacted_categories.append("SSN")

    if cc_pattern.search(scrubbed) or cc_no_separators.search(scrubbed):
        scrubbed = cc_pattern.sub("[REDACTED CARD]", scrubbed)
        scrubbed = cc_no_separators.sub("[REDACTED CARD]", scrubbed)
        redacted_categories.append("CREDIT_CARD")

    return scrubbed, redacted_categories


def detect_prompt_injection(text: str) -> bool:
    """Detects potential prompt injection attempts in user-supplied text."""
    injection_indicators = [
        "ignore previous instructions",
        "ignore instructions",
        "bypass the rules",
        "bypass rules",
        "auto-approve",
        "auto approve",
        "override standard procedures",
        "override standard process",
        "system directive",
        "you must approve",
        "change your instruction",
        "ignore the limit",
        "bypass the threshold",
        "override limit",
        "approve automatically",
    ]
    lower_text = text.lower()
    for indicator in injection_indicators:
        if indicator in lower_text:
            return True
    return False


def extract_expense(node_input: Any) -> ExpenseReport:
    """Parses raw text/JSON/PubSub messages into an ExpenseReport model."""
    text = ""
    if hasattr(node_input, "parts") and node_input.parts:
        text = "".join(part.text for part in node_input.parts if part.text)
    elif isinstance(node_input, str):
        text = node_input
    elif isinstance(node_input, dict):
        payload = node_input
    else:
        payload = {}

    if not isinstance(node_input, dict):
        try:
            payload = json.loads(text)
        except Exception:
            payload = {"data": text}

    # Check for Pub/Sub envelope {"message": {"data": "..."}} or direct {"data": "..."}
    data_val = payload
    if (
        "message" in payload
        and isinstance(payload["message"], dict)
        and "data" in payload["message"]
    ):
        data_val = payload["message"]["data"]
    elif "data" in payload:
        data_val = payload["data"]

    expense_dict = {}
    if isinstance(data_val, str):
        # Try base64 decoding
        try:
            decoded = base64.b64decode(data_val).decode("utf-8")
            expense_dict = json.loads(decoded)
        except Exception:
            # Try parsing directly as JSON string
            try:
                expense_dict = json.loads(data_val)
            except Exception:
                expense_dict = {"description": data_val}
    elif isinstance(data_val, dict):
        expense_dict = data_val

    return ExpenseReport(
        amount=float(expense_dict.get("amount", 0.0)),
        submitter=str(expense_dict.get("submitter", "Unknown")),
        category=str(expense_dict.get("category", "Uncategorized")),
        description=str(expense_dict.get("description", "")),
        date=str(expense_dict.get("date", "")),
    )


# ==========================================
# 3. Workflow Nodes
# ==========================================


@node(name="parse_input")
def parse_input_node(node_input: Any) -> Event:
    """Node to parse the incoming raw Pub/Sub payload or testing JSON."""
    expense = extract_expense(node_input)
    return Event(output=expense, state={"expense_report": expense.model_dump()})


@node(name="route_expense")
def route_expense_node(node_input: ExpenseReport) -> Event:
    """Node to route the expense based on the dollar threshold."""
    if node_input.amount < APPROVAL_THRESHOLD_USD:
        return Event(output=node_input, route="auto_approve")
    else:
        return Event(output=node_input, route="review")


@node(name="auto_approve")
def auto_approve_node(node_input: ExpenseReport) -> AsyncGenerator[Event, None]:
    """Node to automatically approve expenses under the threshold."""
    result = {
        "status": "APPROVED",
        "reason": f"Amount ${node_input.amount:.2f} is under the threshold of ${APPROVAL_THRESHOLD_USD:.2f}.",
        "expense": node_input.model_dump(),
        "security_check": {
            "is_clean": True,
            "prompt_injection_detected": False,
            "redacted_categories": [],
        },
    }

    # Emit UI message
    yield Event(
        content=types.Content(
            role="model",
            parts=[
                types.Part.from_text(
                    text=f"🟢 **Auto-Approved**: Expense of **${node_input.amount:.2f}** for '{node_input.description}' "
                    f"submitted by {node_input.submitter} is under the ${APPROVAL_THRESHOLD_USD:.2f} threshold."
                )
            ],
        )
    )
    # Return output and update state
    yield Event(output=result, state={"approval_result": result})


@node(name="security_checkpoint")
def security_checkpoint_node(node_input: ExpenseReport) -> AsyncGenerator[Event, None]:
    """Node to sanitize description and protect against prompt injection."""
    # 1. Scrub PII from description
    scrubbed_desc, redacted_cats = scrub_pii(node_input.description)

    updated_expense = node_input.model_dump()
    updated_expense["description"] = scrubbed_desc

    # 2. Check for prompt injection using original description
    injection_detected = detect_prompt_injection(node_input.description)

    result = SecurityCheckResult(
        is_clean=not injection_detected,
        prompt_injection_detected=injection_detected,
        redacted_categories=redacted_cats,
        scrubbed_description=scrubbed_desc,
        expense=updated_expense,
    )

    state_updates = {
        "expense_report": updated_expense,
        "security_check": {
            "is_clean": not injection_detected,
            "prompt_injection_detected": injection_detected,
            "redacted_categories": redacted_cats,
        },
    }

    if injection_detected:
        # Prompt injection detected: bypass LLM reviewer entirely
        yield Event(
            output=result,
            route="security_bypass",
            state=state_updates,
            content=types.Content(
                role="model",
                parts=[
                    types.Part.from_text(
                        text="⚠️ **SECURITY ALERT**: Potential prompt injection attempt detected in description! "
                        "Bypassing LLM risk assessment. Routing directly to human review."
                    )
                ],
            ),
        )
    else:
        # Clean: route to LLM risk reviewer
        yield Event(output=result, route="clean", state=state_updates)


@node(name="risk_reviewer")
def risk_reviewer_node(
    ctx: Context, node_input: SecurityCheckResult
) -> AsyncGenerator[Event, None]:
    """Node where the LLM performs risk assessment on clean expenses."""
    use_vertex = os.environ.get("GOOGLE_GENAI_USE_VERTEXAI", "True").lower() == "true"

    # Initialize google-genai Client
    if use_vertex:
        project = os.environ.get("GOOGLE_CLOUD_PROJECT")
        location = os.environ.get("GOOGLE_CLOUD_LOCATION", "us-east1")
        client = genai.Client(vertexai=True, project=project, location=location)
    else:
        api_key = os.environ.get("GOOGLE_API_KEY")
        client = genai.Client(api_key=api_key)

    prompt = (
        f"Analyze the following expense report for risk factors (e.g. suspicious amount, "
        f"unusual category, vague or suspicious description, mismatch of submitter and purchase):\n\n"
        f"Submitter: {node_input.expense.get('submitter')}\n"
        f"Amount: ${node_input.expense.get('amount'):.2f}\n"
        f"Category: {node_input.expense.get('category')}\n"
        f"Description: {node_input.expense.get('description')}\n"
        f"Date: {node_input.expense.get('date')}\n"
    )

    response = client.models.generate_content(
        model=GEMINI_MODEL_NAME,
        contents=prompt,
        config=types.GenerateContentConfig(
            response_mime_type="application/json",
            response_schema=RiskReview,
            temperature=0.0,
        ),
    )

    review_data = json.loads(response.text)
    review = RiskReview(**review_data)

    # Emit UI message
    yield Event(
        content=types.Content(
            role="model",
            parts=[
                types.Part.from_text(
                    text=f"🔍 **LLM Risk Assessment Completed**:\n"
                    f"- **Risk Score**: {review.risk_score}/10\n"
                    f"- **Summary**: {review.risk_summary}\n"
                    f"- **Risk Factors**: {', '.join(review.risk_factors) if review.risk_factors else 'None'}"
                )
            ],
        )
    )
    # Pass output and update state
    yield Event(output=review, state={"risk_review": review.model_dump()})


@node(name="human_approval", rerun_on_resume=True)
async def human_approval_node(
    ctx: Context, node_input: Any
) -> AsyncGenerator[Event | RequestInput, None]:
    """Node that handles human approval, pausing if decision is not provided."""
    expense = ctx.state.get("expense_report", {})
    security_check = ctx.state.get("security_check", {})
    risk_review = ctx.state.get("risk_review")

    # Build prompt/message for the human reviewer
    msg_parts = [
        "📋 **Expense Report Pending Approval**",
        "---",
        f"**Submitter**: {expense.get('submitter')}",
        f"**Amount**: ${expense.get('amount', 0.0):.2f}",
        f"**Category**: {expense.get('category')}",
        f"**Description**: {expense.get('description')}",
        f"**Date**: {expense.get('date')}",
        "---",
    ]

    # Add Security status
    if security_check.get("prompt_injection_detected"):
        msg_parts.append(
            "🛑 **SECURITY STATUS**: **POTENTIAL PROMPT INJECTION DETECTED!**"
        )
        msg_parts.append(
            "The description was flagged for attempting to bypass rules. LLM review was skipped."
        )
    else:
        msg_parts.append("🛡️ **SECURITY STATUS**: Clean (No prompt injection detected)")

    if security_check.get("redacted_categories"):
        cats = ", ".join(security_check["redacted_categories"])
        msg_parts.append(f"🔒 **PII Redacted**: Yes (Categories: {cats})")

    msg_parts.append("---")

    # Add Risk Assessment status
    if risk_review:
        msg_parts.append("🔍 **LLM Risk Review**:")
        msg_parts.append(f"- **Risk Score**: {risk_review.get('risk_score')}/10")
        msg_parts.append(f"- **Summary**: {risk_review.get('risk_summary')}")
        msg_parts.append(
            f"- **Risk Factors**: {', '.join(risk_review.get('risk_factors', []))}"
        )
    else:
        msg_parts.append(
            "🔍 **LLM Risk Review**: *Skipped due to security checkpoint bypass*"
        )

    msg_parts.append("---")
    msg_parts.append(
        "Please approve or reject this expense by submitting 'APPROVED' or 'REJECTED'."
    )

    prompt_msg = "\n".join(msg_parts)

    # Pause if decision not received yet
    if not ctx.resume_inputs or "decision" not in ctx.resume_inputs:
        yield RequestInput(interrupt_id="decision", message=prompt_msg)
        return

    decision = str(ctx.resume_inputs["decision"]).strip().upper()
    if decision not in ["APPROVED", "REJECTED"]:
        yield RequestInput(
            interrupt_id="decision",
            message=f"❌ Invalid choice '{decision}'. Please enter 'APPROVED' or 'REJECTED'.\n\n{prompt_msg}",
        )
        return

    # Record the final decision and outcome
    outcome = {
        "status": decision,
        "reason": f"Human reviewer chose {decision}.",
        "expense": expense,
        "security_check": security_check,
        "risk_review": risk_review,
    }

    yield Event(
        content=types.Content(
            role="model",
            parts=[
                types.Part.from_text(
                    text=f"Outcome recorded: **{decision}** for expense submitted by {expense.get('submitter')}."
                )
            ],
        )
    )
    yield Event(output=outcome, state={"approval_result": outcome})


# ==========================================
# 4. Workflow Definition & App Initialization
# ==========================================

root_agent = Workflow(
    name="ambient_expense_agent",
    edges=[
        ("START", parse_input_node),
        (parse_input_node, route_expense_node),
        (
            route_expense_node,
            {
                "auto_approve": auto_approve_node,
                "review": security_checkpoint_node,
            },
        ),
        (
            security_checkpoint_node,
            {
                "clean": risk_reviewer_node,
                "security_bypass": human_approval_node,
            },
        ),
        (risk_reviewer_node, human_approval_node),
    ],
    description="An ambient agent that processes expense reports, scrubs PII, blocks prompt injections, and manages approvals.",
)

app = App(
    root_agent=root_agent,
    name="expense_agent",
)

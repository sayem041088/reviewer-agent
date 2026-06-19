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

import json
import logging
import os

from fastapi import FastAPI, HTTPException, Request
from google.adk.cli.fast_api import get_fast_api_app
from google.genai import types

from expense_agent.app_utils.telemetry import setup_telemetry
from expense_agent.app_utils.typing import Feedback

setup_telemetry()

# Configure standard Python logging for console logs
logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("expense_agent")

allow_origins = (
    os.getenv("ALLOW_ORIGINS", "").split(",") if os.getenv("ALLOW_ORIGINS") else None
)

# Artifact bucket for ADK (created by Terraform, passed via env var)
logs_bucket_name = os.environ.get("LOGS_BUCKET_NAME")

AGENT_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
# In-memory session configuration - no persistent storage
session_service_uri = None

artifact_service_uri = f"gs://{logs_bucket_name}" if logs_bucket_name else None

app: FastAPI = get_fast_api_app(
    agents_dir=AGENT_DIR,
    web=True,
    artifact_service_uri=artifact_service_uri,
    allow_origins=allow_origins,
    session_service_uri=session_service_uri,
    otel_to_cloud=False,
)
app.title = "ambient-expense-agent"
app.description = "API for interacting with the Agent ambient-expense-agent"


@app.post("/feedback")
def collect_feedback(feedback: Feedback) -> dict[str, str]:
    """Collect and log feedback.

    Args:
        feedback: The feedback data to log

    Returns:
        Success message
    """
    logger.info(f"Feedback received: {feedback.model_dump()}")
    return {"status": "success"}


def normalize_subscription(sub_path: str) -> str:
    """Normalizes fully-qualified Pub/Sub subscription paths down to short names."""
    if sub_path and "subscriptions/" in sub_path:
        return sub_path.split("subscriptions/")[-1]
    return sub_path or "default-sub"


def find_adk_server(fastapi_app: FastAPI):
    """Finds the ApiServer/DevServer instance from the FastAPI app routes."""
    for route in fastapi_app.routes:
        if hasattr(route, "endpoint") and route.endpoint:
            endpoint = route.endpoint
            if hasattr(endpoint, "__closure__") and endpoint.__closure__:
                for cell in endpoint.__closure__:
                    try:
                        val = cell.cell_contents
                        if val.__class__.__name__ in ("ApiServer", "DevServer"):
                            return val
                    except Exception:
                        pass
    return None


@app.post("/")
@app.post("/pubsub")
async def handle_pubsub_push(request: Request):
    """POST endpoint to receive Pub/Sub messages and drive the ambient workflow."""
    try:
        body = await request.json()
    except Exception as e:
        raise HTTPException(status_code=400, detail="Invalid JSON payload") from e

    logger.info(f"Received Pub/Sub message envelope: {json.dumps(body)}")

    message = body.get("message")
    subscription = body.get("subscription", "")

    if not message:
        raise HTTPException(
            status_code=400,
            detail="Missing 'message' field in Pub/Sub push payload",
        )

    # Normalize the subscription path for readable session records
    normalized_sub = normalize_subscription(subscription)

    # Use messageId as the session_id to uniquely identify each transaction
    message_id = message.get("messageId", "default-msg-id")
    session_id = f"sub-{normalized_sub}-{message_id}"
    user_id = normalized_sub

    logger.info(f"Starting workflow for session={session_id}, user={user_id}")

    from expense_agent.agent import app as adk_app

    adk_server = find_adk_server(app)
    if not adk_server:
        raise HTTPException(
            status_code=500,
            detail="ADK Server instance not found in FastAPI application",
        )

    session_service = adk_server.session_service
    # Ensure the session exists in the session service
    session = await session_service.get_session(
        app_name=adk_app.name, user_id=user_id, session_id=session_id
    )
    if not session:
        await session_service.create_session(
            app_name=adk_app.name, user_id=user_id, session_id=session_id
        )

    # Retrieve the runner from the server (using shared DB storage)
    runner = await adk_server.get_runner_async(adk_app.name)

    # Feed the entire Pub/Sub JSON message envelope into the workflow
    payload_str = json.dumps(body)

    events = []
    async for event in runner.run_async(
        user_id=user_id,
        session_id=session_id,
        new_message=types.Content(
            role="user", parts=[types.Part.from_text(text=payload_str)]
        ),
    ):
        events.append(event)

    # Check if workflow paused on human approval
    is_paused = False
    for event in events:
        if event.content and event.content.parts:
            for part in event.content.parts:
                if (
                    part.function_call
                    and part.function_call.name == "adk_request_input"
                ):
                    is_paused = True
                    break

    if is_paused:
        logger.info(
            f"Workflow paused on session={session_id}. Awaiting human approval."
        )
        return {
            "status": "PAUSED",
            "session_id": session_id,
            "message": "Expense report is pending human approval.",
        }
    else:
        logger.info(f"Workflow completed on session={session_id}.")
        final_output = None
        for event in reversed(events):
            if event.output is not None:
                final_output = event.output
                break
        return {
            "status": "COMPLETED",
            "session_id": session_id,
            "output": final_output,
        }


# Main execution
if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8080)

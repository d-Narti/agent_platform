"""
Mock LLM Provider
Simulates an OpenAI-compatible API endpoint for testing the gateway.
Configurable via environment variables.
"""
import asyncio
import json
import logging
import os
import random
import time
import uuid
from typing import Any, AsyncIterator, Dict, List, Optional

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from pydantic import BaseModel

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---------- Configuration ----------
PROVIDER_NAME = os.getenv("PROVIDER_NAME", "mock_provider")
PROVIDER_MODELS = [m.strip() for m in os.getenv("PROVIDER_MODELS", "gpt-4o-mini,gpt-3.5-turbo").split(",")]
BASE_LATENCY_MS = float(os.getenv("BASE_LATENCY_MS", "200"))
LATENCY_VARIANCE_MS = float(os.getenv("LATENCY_VARIANCE_MS", "50"))
PRICE_PER_INPUT_TOKEN = float(os.getenv("PRICE_PER_INPUT_TOKEN", "0.000001"))
PRICE_PER_OUTPUT_TOKEN = float(os.getenv("PRICE_PER_OUTPUT_TOKEN", "0.000002"))
FAILURE_RATE = float(os.getenv("FAILURE_RATE", "0.0"))  # 0.0 – 1.0
TOKEN_DELAY_MS = float(os.getenv("TOKEN_DELAY_MS", "30"))  # ms per streamed token

SAMPLE_RESPONSES = [
    "This is a simulated response from the mock LLM provider. "
    "In production this would be a real model output based on your prompt.",
    "Hello! I am a mock language model designed to test the agent platform. "
    "Your request has been received and processed successfully.",
    "The agent platform is working correctly. "
    "This response was load-balanced across multiple mock providers to demonstrate routing.",
    "Mock AI response: I can answer questions, help with code, and assist with many tasks. "
    "This simulation shows streaming capabilities and latency measurement.",
    "Thank you for testing the platform! "
    "This response demonstrates round-robin balancing, health checks, and telemetry collection.",
    "Platform test successful. Metrics have been recorded including TTFT, TPOT, and token counts. "
    "The balancer selected this provider based on the configured routing strategy.",
]

# ---------- Prometheus metrics ----------
req_counter = Counter(
    "mock_provider_requests_total",
    "Total requests handled",
    ["provider", "model", "status"],
)
req_duration = Histogram(
    "mock_provider_request_duration_seconds",
    "Request duration in seconds",
    ["provider", "model"],
)

# ---------- App ----------
app = FastAPI(title=f"Mock LLM Provider – {PROVIDER_NAME}")


# ---------- Models ----------
class Message(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    model: str
    messages: List[Message]
    stream: bool = False
    temperature: float = 0.7
    max_tokens: Optional[int] = None


# ---------- Helpers ----------
def _count_tokens(text: str) -> int:
    """Rough approximation: 1 token ≈ 4 characters."""
    return max(1, len(text) // 4)


def _pick_response() -> str:
    return random.choice(SAMPLE_RESPONSES)


def _make_latency() -> float:
    """Return latency in seconds with Gaussian jitter."""
    ms = BASE_LATENCY_MS + random.gauss(0, LATENCY_VARIANCE_MS)
    return max(10.0, ms) / 1000.0


# ---------- Endpoints ----------
@app.get("/health")
async def health():
    return {
        "status": "healthy",
        "provider": PROVIDER_NAME,
        "models": PROVIDER_MODELS,
        "failure_rate": FAILURE_RATE,
    }


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/v1/chat/completions")
async def chat_completions(request: ChatRequest):
    if request.model not in PROVIDER_MODELS:
        raise HTTPException(
            status_code=404,
            detail=f"Model '{request.model}' not available on provider '{PROVIDER_NAME}'. "
            f"Supported: {PROVIDER_MODELS}",
        )

    # Simulate random failures
    if random.random() < FAILURE_RATE:
        req_counter.labels(provider=PROVIDER_NAME, model=request.model, status="error").inc()
        raise HTTPException(status_code=500, detail=f"[{PROVIDER_NAME}] Simulated provider failure")

    latency = _make_latency()
    response_text = _pick_response()
    words = response_text.split()

    input_tokens = sum(_count_tokens(m.content) for m in request.messages)
    output_tokens = _count_tokens(response_text)

    completion_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    created = int(time.time())

    if request.stream:
        async def event_stream() -> AsyncIterator[str]:
            start = time.time()
            await asyncio.sleep(latency)  # simulate TTFT delay

            for i, word in enumerate(words):
                content = word + (" " if i < len(words) - 1 else "")
                chunk: Dict[str, Any] = {
                    "id": completion_id,
                    "object": "chat.completion.chunk",
                    "created": created,
                    "model": request.model,
                    "provider": PROVIDER_NAME,
                    "choices": [
                        {
                            "index": 0,
                            "delta": {"content": content},
                            "finish_reason": None,
                        }
                    ],
                }
                yield f"data: {json.dumps(chunk)}\n\n"
                await asyncio.sleep(TOKEN_DELAY_MS / 1000.0)

            # Final stop chunk
            stop_chunk: Dict[str, Any] = {
                "id": completion_id,
                "object": "chat.completion.chunk",
                "created": created,
                "model": request.model,
                "provider": PROVIDER_NAME,
                "choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}],
                "usage": {
                    "prompt_tokens": input_tokens,
                    "completion_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                },
            }
            yield f"data: {json.dumps(stop_chunk)}\n\n"
            yield "data: [DONE]\n\n"

            duration = time.time() - start
            req_duration.labels(provider=PROVIDER_NAME, model=request.model).observe(duration)
            req_counter.labels(provider=PROVIDER_NAME, model=request.model, status="success").inc()
            logger.info(
                "stream request: provider=%s model=%s duration=%.3fs tokens_in=%d tokens_out=%d",
                PROVIDER_NAME,
                request.model,
                duration,
                input_tokens,
                output_tokens,
            )

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Provider": PROVIDER_NAME,
                "X-Accel-Buffering": "no",
            },
        )

    # Non-streaming
    start = time.time()
    await asyncio.sleep(latency)

    response_body = {
        "id": completion_id,
        "object": "chat.completion",
        "created": created,
        "model": request.model,
        "provider": PROVIDER_NAME,
        "choices": [
            {
                "index": 0,
                "message": {"role": "assistant", "content": response_text},
                "finish_reason": "stop",
            }
        ],
        "usage": {
            "prompt_tokens": input_tokens,
            "completion_tokens": output_tokens,
            "total_tokens": input_tokens + output_tokens,
        },
    }

    duration = time.time() - start
    req_duration.labels(provider=PROVIDER_NAME, model=request.model).observe(duration)
    req_counter.labels(provider=PROVIDER_NAME, model=request.model, status="success").inc()
    logger.info(
        "request: provider=%s model=%s duration=%.3fs",
        PROVIDER_NAME,
        request.model,
        duration,
    )
    return response_body

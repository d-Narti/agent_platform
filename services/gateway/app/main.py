"""
LLM Gateway
===========
Entry point for the agent platform gateway service.

Responsibilities:
  - Route /v1/chat/completions to the right LLM provider
  - Load balance using configurable strategies
  - Stream responses back to clients without breaking connections
  - Collect OpenTelemetry metrics (Prometheus exporter)
  - Apply guardrails (prompt injection, secret leaks, harmful content)
  - Enforce token-based authentication
  - Expose admin endpoints (providers, tokens)
  - Sync with provider_registry and agent_registry at startup
  - Log LLM calls to MLFlow
"""

import asyncio
import json
import logging
import os
import time
import uuid
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Dict, List, Optional

import httpx
import mlflow
import psutil
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, Response, StreamingResponse
from prometheus_client import CONTENT_TYPE_LATEST, Gauge, generate_latest
from pydantic import BaseModel

from .auth import (
    TokenRecord,
    create_api_key,
    create_jwt_token,
    list_tokens,
    require_auth,
    revoke_token,
)
from .balancer import BalancingStrategy, LoadBalancer, ProviderConfig
from .guardrails import check as guardrail_check
from .metrics import (
    auth_failures_total,
    gateway_request_duration,
    gateway_requests_total,
    guardrail_blocks_total,
    llm_cost_total,
    llm_tpot,
    llm_tokens_total,
    llm_ttft,
    provider_avg_latency,
    provider_circuit_open,
    provider_success_rate,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(name)s – %(message)s",
)
logger = logging.getLogger(__name__)

# ── Configuration ──────────────────────────────────────────────────────────────
STRATEGY = BalancingStrategy(os.getenv("BALANCING_STRATEGY", "round_robin"))
PROVIDER_REGISTRY_URL = os.getenv("PROVIDER_REGISTRY_URL", "http://provider_registry:8000")
AGENT_REGISTRY_URL = os.getenv("AGENT_REGISTRY_URL", "http://agent_registry:8000")
REQUEST_TIMEOUT = float(os.getenv("REQUEST_TIMEOUT", "120"))
MLFLOW_TRACKING_URI = os.getenv("MLFLOW_TRACKING_URI", "http://mlflow:5000")
MLFLOW_EXPERIMENT = os.getenv("MLFLOW_EXPERIMENT", "llm_gateway")
GUARDRAILS_ENABLED = os.getenv("GUARDRAILS_ENABLED", "true").lower() == "true"

# Built-in providers from env (comma-separated JSON-like config)
# Format: BUILTIN_PROVIDERS=name|url|api_key|models|weight|priority,...
BUILTIN_PROVIDERS_RAW = os.getenv("BUILTIN_PROVIDERS", "")

# System CPU gauge
cpu_gauge = Gauge("gateway_cpu_percent", "Gateway process CPU usage")
mem_gauge = Gauge("gateway_memory_mb", "Gateway process memory usage (MB)")

# ── Balancer (singleton) ───────────────────────────────────────────────────────
balancer = LoadBalancer(strategy=STRATEGY)


# ── MLflow setup ───────────────────────────────────────────────────────────────
def _init_mlflow() -> None:
    try:
        mlflow.set_tracking_uri(MLFLOW_TRACKING_URI)
        mlflow.set_experiment(MLFLOW_EXPERIMENT)
        logger.info("MLflow connected: %s | experiment: %s", MLFLOW_TRACKING_URI, MLFLOW_EXPERIMENT)
    except Exception as exc:
        logger.warning("MLflow init failed (non-fatal): %s", exc)


def _log_to_mlflow(
    provider_name: str,
    model: str,
    latency: float,
    input_tokens: int,
    output_tokens: int,
    cost_usd: float,
    ttft: Optional[float],
    tpot_ms: Optional[float],
    error: Optional[str] = None,
) -> None:
    try:
        with mlflow.start_run(run_name=f"{provider_name}/{model}"):
            mlflow.log_params(
                {"provider": provider_name, "model": model, "strategy": STRATEGY.value}
            )
            mlflow.log_metrics(
                {
                    "latency_s": latency,
                    "input_tokens": input_tokens,
                    "output_tokens": output_tokens,
                    "total_tokens": input_tokens + output_tokens,
                    "cost_usd": cost_usd,
                    "ttft_s": ttft or 0.0,
                    "tpot_ms": tpot_ms or 0.0,
                    "success": 0 if error else 1,
                }
            )
    except Exception as exc:
        logger.debug("MLflow logging failed (non-fatal): %s", exc)


# ── Startup / Shutdown ─────────────────────────────────────────────────────────
async def _load_builtin_providers() -> None:
    """Load providers from BUILTIN_PROVIDERS env var."""
    if not BUILTIN_PROVIDERS_RAW.strip():
        return
    entries = [e.strip() for e in BUILTIN_PROVIDERS_RAW.strip().split(";") if e.strip()]
    for entry in entries:
        parts = [p.strip() for p in entry.split("|")]
        if len(parts) < 4:
            logger.warning("Skipping malformed BUILTIN_PROVIDERS entry: %s", entry)
            continue
        name, url, api_key, models_raw = parts[0], parts[1], parts[2], parts[3]
        weight = int(parts[4]) if len(parts) > 4 else 1
        priority = int(parts[5]) if len(parts) > 5 else 1
        models = [m.strip() for m in models_raw.split(",")]
        cfg = ProviderConfig(
            id=str(uuid.uuid4()),
            name=name,
            url=url,
            api_key=api_key,
            models=models,
            weight=weight,
            priority=priority,
        )
        await balancer.add_provider(cfg)
        logger.info("Loaded built-in provider: %s models=%s", name, models)


async def _sync_provider_registry() -> None:
    """Pull providers from provider_registry service."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            resp = await client.get(f"{PROVIDER_REGISTRY_URL}/providers?enabled_only=true")
            if resp.status_code != 200:
                logger.warning("Provider registry returned %d", resp.status_code)
                return
            for p in resp.json():
                # Fetch full record to get api_key
                full = await client.get(f"{PROVIDER_REGISTRY_URL}/providers/{p['id']}/full")
                if full.status_code != 200:
                    continue
                data = full.json()
                cfg = ProviderConfig(
                    id=data["id"],
                    name=data["name"],
                    url=data["url"],
                    api_key=data.get("api_key", ""),
                    models=data["models"],
                    price_per_input_token=data.get("price_per_input_token", 0.000001),
                    price_per_output_token=data.get("price_per_output_token", 0.000002),
                    rate_limit_rpm=data.get("rate_limit_rpm", 60),
                    priority=data.get("priority", 1),
                    weight=data.get("weight", 1),
                    enabled=data.get("enabled", True),
                )
                await balancer.add_provider(cfg)
                logger.info("Synced provider from registry: %s", cfg.name)
    except Exception as exc:
        logger.warning("Could not sync provider registry (non-fatal): %s", exc)


async def _update_system_metrics() -> None:
    """Periodically update CPU/memory gauges."""
    proc = psutil.Process()
    while True:
        try:
            cpu_gauge.set(proc.cpu_percent(interval=None))
            mem_gauge.set(proc.memory_info().rss / 1024 / 1024)
            await asyncio.sleep(15)
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(15)


async def _update_provider_metrics() -> None:
    """Periodically push provider stats to Prometheus gauges."""
    while True:
        try:
            providers = await balancer.list_providers()
            for p in providers:
                provider_circuit_open.labels(provider=p.name).set(
                    1 if p.stats.circuit_open else 0
                )
                provider_avg_latency.labels(provider=p.name).set(p.stats.avg_latency)
                if p.stats.total_requests > 0:
                    provider_success_rate.labels(provider=p.name).set(
                        p.stats.successful_requests / p.stats.total_requests
                    )
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            break
        except Exception:
            await asyncio.sleep(10)


@asynccontextmanager
async def lifespan(app: FastAPI):
    _init_mlflow()
    await _load_builtin_providers()
    await _sync_provider_registry()

    tasks = [
        asyncio.create_task(_update_system_metrics()),
        asyncio.create_task(_update_provider_metrics()),
    ]
    logger.info(
        "Gateway started | strategy=%s guardrails=%s",
        STRATEGY.value,
        GUARDRAILS_ENABLED,
    )
    yield
    for t in tasks:
        t.cancel()


# ── App ────────────────────────────────────────────────────────────────────────
app = FastAPI(title="LLM Gateway", version="2.0.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ── Pydantic models ────────────────────────────────────────────────────────────

class Message(BaseModel):
    role: str
    content: str


class ChatRequest(BaseModel):
    model: str
    messages: List[Message]
    stream: bool = False
    temperature: float = 0.7
    max_tokens: Optional[int] = None
    user: Optional[str] = None


class ProviderAddRequest(BaseModel):
    name: str
    url: str
    api_key: str
    models: List[str]
    price_per_input_token: float = 0.000001
    price_per_output_token: float = 0.000002
    rate_limit_rpm: int = 60
    priority: int = 1
    weight: int = 1
    enabled: bool = True


class TokenCreateRequest(BaseModel):
    subject: str
    token_type: str = "api_key"   # "api_key" | "jwt"
    scopes: List[str] = ["chat"]


# ── Health ─────────────────────────────────────────────────────────────────────

@app.get("/health")
async def health():
    providers = await balancer.list_providers()
    return {
        "status": "healthy",
        "strategy": STRATEGY.value,
        "providers": len(providers),
        "guardrails": GUARDRAILS_ENABLED,
    }


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


# ── Admin: providers ───────────────────────────────────────────────────────────

@app.get("/admin/providers")
async def admin_list_providers(_: Optional[TokenRecord] = Depends(require_auth)):
    providers = await balancer.list_providers()
    return [
        {
            "id": p.id,
            "name": p.name,
            "url": p.url,
            "models": p.models,
            "weight": p.weight,
            "priority": p.priority,
            "enabled": p.enabled,
            "stats": {
                "total": p.stats.total_requests,
                "successful": p.stats.successful_requests,
                "failed": p.stats.failed_requests,
                "avg_latency_s": round(p.stats.avg_latency, 4),
                "p50_latency_s": round(p.stats.p50_latency, 4),
                "p95_latency_s": round(p.stats.p95_latency, 4),
                "circuit_open": p.stats.circuit_open,
            },
        }
        for p in providers
    ]


@app.post("/admin/providers", status_code=201)
async def admin_add_provider(
    req: ProviderAddRequest, _: Optional[TokenRecord] = Depends(require_auth)
):
    cfg = ProviderConfig(
        id=str(uuid.uuid4()),
        name=req.name,
        url=req.url,
        api_key=req.api_key,
        models=req.models,
        price_per_input_token=req.price_per_input_token,
        price_per_output_token=req.price_per_output_token,
        rate_limit_rpm=req.rate_limit_rpm,
        priority=req.priority,
        weight=req.weight,
        enabled=req.enabled,
    )
    await balancer.add_provider(cfg)
    return {"id": cfg.id, "name": cfg.name, "models": cfg.models}


@app.delete("/admin/providers/{provider_id}", status_code=204)
async def admin_remove_provider(
    provider_id: str, _: Optional[TokenRecord] = Depends(require_auth)
):
    await balancer.remove_provider(provider_id)


# ── Admin: tokens ──────────────────────────────────────────────────────────────

@app.post("/admin/tokens", status_code=201)
async def admin_create_token(req: TokenCreateRequest):
    """Create a new auth token (no auth required for initial bootstrap)."""
    if req.token_type == "jwt":
        token = create_jwt_token(req.subject, req.scopes)
        return {"token": token, "type": "jwt", "subject": req.subject}
    else:
        record = create_api_key(req.subject, req.scopes)
        return {"token": record.token, "type": "api_key", "subject": req.subject}


@app.get("/admin/tokens")
async def admin_list_tokens(_: Optional[TokenRecord] = Depends(require_auth)):
    return [
        {
            "token_id": t.token_id,
            "subject": t.subject,
            "type": t.token_type,
            "enabled": t.enabled,
            "expires_at": t.expires_at,
        }
        for t in list_tokens()
    ]


@app.delete("/admin/tokens/{token_value}", status_code=204)
async def admin_revoke_token(
    token_value: str, _: Optional[TokenRecord] = Depends(require_auth)
):
    revoke_token(token_value)


# ── Chat completions ───────────────────────────────────────────────────────────

@app.post("/v1/chat/completions")
async def chat_completions(
    req: ChatRequest,
    raw_request: Request,
    token: Optional[TokenRecord] = Depends(require_auth),
):
    request_id = str(uuid.uuid4())
    start_total = time.time()

    # 1. Guardrails
    if GUARDRAILS_ENABLED:
        result = guardrail_check([m.model_dump() for m in req.messages])
        if not result.passed:
            guardrail_blocks_total.labels(reason=result.category or "unknown").inc()
            logger.warning(
                "Guardrail blocked request_id=%s reason=%s", request_id, result.reason
            )
            raise HTTPException(
                status_code=400,
                detail={
                    "error": "guardrail_violation",
                    "message": result.reason,
                    "category": result.category,
                },
            )

    # 2. Select provider
    provider = await balancer.select(req.model)
    if provider is None:
        gateway_requests_total.labels(
            model=req.model, provider="none", strategy=STRATEGY.value, status="no_provider"
        ).inc()
        raise HTTPException(
            status_code=502,
            detail=f"No available provider for model '{req.model}'",
        )

    logger.info(
        "request_id=%s model=%s provider=%s stream=%s",
        request_id,
        req.model,
        provider.name,
        req.stream,
    )

    payload = req.model_dump(exclude_none=True)

    if req.stream:
        return await _stream_response(req, payload, provider, request_id, start_total)
    else:
        return await _sync_response(req, payload, provider, request_id, start_total)


# ── Streaming proxy ────────────────────────────────────────────────────────────

async def _stream_response(
    req: ChatRequest,
    payload: dict,
    provider: ProviderConfig,
    request_id: str,
    start_total: float,
) -> StreamingResponse:

    async def event_generator() -> AsyncIterator[bytes]:
        ttft: Optional[float] = None
        first_token_time: Optional[float] = None
        token_times: List[float] = []
        input_tokens = 0
        output_tokens = 0
        call_start = time.time()
        error_occurred = False

        try:
            async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
                async with client.stream(
                    "POST",
                    f"{provider.url}/v1/chat/completions",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {provider.api_key}",
                        "Accept": "text/event-stream",
                        "X-Request-Id": request_id,
                    },
                ) as response:
                    if response.status_code >= 400:
                        error_occurred = True
                        await balancer.record_failure(provider.id)
                        body = await response.aread()
                        err_chunk = json.dumps(
                            {"error": f"Provider error {response.status_code}: {body.decode()[:200]}"}
                        )
                        yield f"data: {err_chunk}\n\ndata: [DONE]\n\n".encode()
                        return

                    async for line in response.aiter_lines():
                        now = time.time()

                        if not line.startswith("data:"):
                            continue

                        raw = line[len("data:"):].strip()
                        if raw == "[DONE]":
                            yield b"data: [DONE]\n\n"
                            break

                        try:
                            chunk_data = json.loads(raw)
                        except json.JSONDecodeError:
                            continue

                        # Track TTFT
                        if first_token_time is None:
                            delta = chunk_data.get("choices", [{}])[0].get("delta", {})
                            if delta.get("content"):
                                first_token_time = now
                                ttft = now - call_start
                                llm_ttft.labels(
                                    model=req.model, provider=provider.name
                                ).observe(ttft)
                        else:
                            token_times.append(now)

                        # Collect token usage from final chunk
                        usage = chunk_data.get("usage", {})
                        if usage:
                            input_tokens = usage.get("prompt_tokens", input_tokens)
                            output_tokens = usage.get("completion_tokens", output_tokens)

                        yield f"data: {json.dumps(chunk_data)}\n\n".encode()

        except httpx.TimeoutException:
            error_occurred = True
            await balancer.record_failure(provider.id)
            err = json.dumps({"error": "Provider timeout"})
            yield f"data: {err}\n\ndata: [DONE]\n\n".encode()
        except Exception as exc:
            error_occurred = True
            await balancer.record_failure(provider.id)
            err = json.dumps({"error": f"Gateway error: {str(exc)[:200]}"})
            yield f"data: {err}\n\ndata: [DONE]\n\n".encode()
        finally:
            latency = time.time() - call_start
            status = "error" if error_occurred else "success"

            if not error_occurred:
                await balancer.record_success(provider.id, latency)

            # TPOT
            if len(token_times) > 1:
                intervals = [
                    (token_times[i] - token_times[i - 1]) * 1000
                    for i in range(1, len(token_times))
                ]
                avg_tpot = sum(intervals) / len(intervals)
                llm_tpot.labels(model=req.model, provider=provider.name).observe(avg_tpot)

            # Prometheus
            gateway_requests_total.labels(
                model=req.model,
                provider=provider.name,
                strategy=STRATEGY.value,
                status=status,
            ).inc()
            gateway_request_duration.labels(
                model=req.model, provider=provider.name
            ).observe(time.time() - start_total)
            if input_tokens:
                llm_tokens_total.labels(
                    model=req.model, provider=provider.name, type="input"
                ).inc(input_tokens)
            if output_tokens:
                llm_tokens_total.labels(
                    model=req.model, provider=provider.name, type="output"
                ).inc(output_tokens)
            cost = (
                input_tokens * provider.price_per_input_token
                + output_tokens * provider.price_per_output_token
            )
            if cost:
                llm_cost_total.labels(model=req.model, provider=provider.name).inc(cost)

            # Compute TPOT for MLFlow
            tpot_avg = None
            if len(token_times) > 1:
                intervals = [
                    (token_times[i] - token_times[i - 1]) * 1000
                    for i in range(1, len(token_times))
                ]
                tpot_avg = sum(intervals) / len(intervals)

            _log_to_mlflow(
                provider_name=provider.name,
                model=req.model,
                latency=latency,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_usd=cost,
                ttft=ttft,
                tpot_ms=tpot_avg,
                error=None if not error_occurred else "stream_error",
            )
            logger.info(
                "stream done request_id=%s provider=%s latency=%.3fs ttft=%.3fs tokens_in=%d tokens_out=%d",
                request_id,
                provider.name,
                latency,
                ttft or 0,
                input_tokens,
                output_tokens,
            )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Request-Id": request_id,
            "X-Provider": provider.name,
            "X-Accel-Buffering": "no",
        },
    )


# ── Non-streaming proxy ────────────────────────────────────────────────────────

async def _sync_response(
    req: ChatRequest,
    payload: dict,
    provider: ProviderConfig,
    request_id: str,
    start_total: float,
) -> JSONResponse:
    call_start = time.time()
    error_occurred = False
    input_tokens = 0
    output_tokens = 0

    try:
        async with httpx.AsyncClient(timeout=REQUEST_TIMEOUT) as client:
            response = await client.post(
                f"{provider.url}/v1/chat/completions",
                json=payload,
                headers={
                    "Authorization": f"Bearer {provider.api_key}",
                    "X-Request-Id": request_id,
                },
            )

        if response.status_code >= 400:
            error_occurred = True
            await balancer.record_failure(provider.id)
            raise HTTPException(
                status_code=response.status_code,
                detail=f"Provider error: {response.text[:500]}",
            )

        data = response.json()
        usage = data.get("usage", {})
        input_tokens = usage.get("prompt_tokens", 0)
        output_tokens = usage.get("completion_tokens", 0)
        return JSONResponse(
            content=data,
            headers={
                "X-Request-Id": request_id,
                "X-Provider": provider.name,
            },
        )

    except HTTPException:
        raise
    except httpx.TimeoutException:
        error_occurred = True
        await balancer.record_failure(provider.id)
        raise HTTPException(status_code=504, detail="Provider timeout")
    except Exception as exc:
        error_occurred = True
        await balancer.record_failure(provider.id)
        raise HTTPException(status_code=502, detail=f"Gateway error: {str(exc)[:200]}")
    finally:
        latency = time.time() - call_start
        status = "error" if error_occurred else "success"

        if not error_occurred:
            await balancer.record_success(provider.id, latency)

        gateway_requests_total.labels(
            model=req.model,
            provider=provider.name,
            strategy=STRATEGY.value,
            status=status,
        ).inc()
        gateway_request_duration.labels(
            model=req.model, provider=provider.name
        ).observe(time.time() - start_total)

        if input_tokens:
            llm_tokens_total.labels(model=req.model, provider=provider.name, type="input").inc(input_tokens)
        if output_tokens:
            llm_tokens_total.labels(model=req.model, provider=provider.name, type="output").inc(output_tokens)

        cost = (
            input_tokens * provider.price_per_input_token
            + output_tokens * provider.price_per_output_token
        )
        if cost:
            llm_cost_total.labels(model=req.model, provider=provider.name).inc(cost)

        _log_to_mlflow(
            provider_name=provider.name,
            model=req.model,
            latency=latency,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            ttft=None,
            tpot_ms=None,
            error=None if not error_occurred else "sync_error",
        )
        logger.info(
            "sync done request_id=%s provider=%s latency=%.3fs tokens_in=%d tokens_out=%d",
            request_id,
            provider.name,
            latency,
            input_tokens,
            output_tokens,
        )

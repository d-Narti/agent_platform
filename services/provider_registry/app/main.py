"""
LLM Provider Registry
Stores LLM provider configurations (URL, price, limits, priority).
The gateway syncs from here at startup and on demand.
"""
import logging
import time
import uuid
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException
from fastapi.responses import Response
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Gauge, generate_latest
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

# ---------- Prometheus ----------
providers_gauge = Gauge("provider_registry_providers_total", "Number of registered providers")
ops_counter = Counter("provider_registry_operations_total", "Registry operations", ["operation", "status"])

# ---------- Models ----------
class ProviderCreate(BaseModel):
    name: str = Field(..., description="Unique provider name")
    url: str = Field(..., description="Base URL of the provider API (OpenAI-compatible)")
    api_key: str = Field(..., description="API key for authentication")
    models: List[str] = Field(..., description="List of model identifiers served by this provider")
    price_per_input_token: float = Field(default=0.000001, description="Cost per input token in USD")
    price_per_output_token: float = Field(default=0.000002, description="Cost per output token in USD")
    rate_limit_rpm: int = Field(default=60, description="Rate limit in requests per minute")
    rate_limit_tpm: int = Field(default=100000, description="Rate limit in tokens per minute")
    priority: int = Field(default=1, description="Higher = preferred. Used in health-aware routing")
    weight: int = Field(default=1, description="Weight for weighted round-robin")
    enabled: bool = True
    tags: List[str] = Field(default_factory=list)
    metadata: Optional[Dict] = None


class ProviderResponse(BaseModel):
    id: str
    name: str
    url: str
    models: List[str]
    price_per_input_token: float
    price_per_output_token: float
    rate_limit_rpm: int
    rate_limit_tpm: int
    priority: int
    weight: int
    enabled: bool
    tags: List[str]
    metadata: Optional[Dict]
    registered_at: float
    updated_at: float


class ProviderUpdate(BaseModel):
    url: Optional[str] = None
    api_key: Optional[str] = None
    models: Optional[List[str]] = None
    price_per_input_token: Optional[float] = None
    price_per_output_token: Optional[float] = None
    rate_limit_rpm: Optional[int] = None
    rate_limit_tpm: Optional[int] = None
    priority: Optional[int] = None
    weight: Optional[int] = None
    enabled: Optional[bool] = None
    tags: Optional[List[str]] = None
    metadata: Optional[Dict] = None


# ---------- Storage ----------
_providers: Dict[str, dict] = {}


def _to_response(p: dict) -> ProviderResponse:
    return ProviderResponse(**{k: v for k, v in p.items() if k != "api_key"})


# ---------- App ----------
app = FastAPI(title="LLM Provider Registry", version="1.0.0")


@app.get("/health")
async def health():
    return {"status": "healthy", "providers_count": len(_providers)}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/providers", response_model=ProviderResponse, status_code=201)
async def register_provider(provider: ProviderCreate):
    """Register a new LLM provider."""
    for existing in _providers.values():
        if existing["name"] == provider.name:
            ops_counter.labels(operation="register", status="conflict").inc()
            raise HTTPException(status_code=409, detail=f"Provider '{provider.name}' already registered")

    provider_id = str(uuid.uuid4())
    now = time.time()
    record = {
        **provider.model_dump(),
        "id": provider_id,
        "registered_at": now,
        "updated_at": now,
    }
    _providers[provider_id] = record
    providers_gauge.set(len(_providers))
    ops_counter.labels(operation="register", status="success").inc()
    logger.info("Registered provider: id=%s name=%s models=%s", provider_id, provider.name, provider.models)
    return _to_response(record)


@app.get("/providers", response_model=List[ProviderResponse])
async def list_providers(enabled_only: bool = False, model: Optional[str] = None):
    """List all registered providers."""
    results = list(_providers.values())
    if enabled_only:
        results = [p for p in results if p.get("enabled", True)]
    if model:
        results = [p for p in results if model in p.get("models", [])]
    ops_counter.labels(operation="list", status="success").inc()
    return [_to_response(p) for p in results]


@app.get("/providers/{provider_id}", response_model=ProviderResponse)
async def get_provider(provider_id: str):
    """Get a specific provider (API key excluded)."""
    if provider_id not in _providers:
        ops_counter.labels(operation="get", status="not_found").inc()
        raise HTTPException(status_code=404, detail=f"Provider '{provider_id}' not found")
    ops_counter.labels(operation="get", status="success").inc()
    return _to_response(_providers[provider_id])


@app.get("/providers/{provider_id}/full")
async def get_provider_full(provider_id: str):
    """Get full provider record including api_key (internal use by gateway)."""
    if provider_id not in _providers:
        raise HTTPException(status_code=404, detail="Provider not found")
    return _providers[provider_id]


@app.patch("/providers/{provider_id}", response_model=ProviderResponse)
async def update_provider(provider_id: str, update: ProviderUpdate):
    """Update provider fields."""
    if provider_id not in _providers:
        ops_counter.labels(operation="update", status="not_found").inc()
        raise HTTPException(status_code=404, detail=f"Provider '{provider_id}' not found")

    record = _providers[provider_id]
    update_data = update.model_dump(exclude_none=True)
    record.update(update_data)
    record["updated_at"] = time.time()
    ops_counter.labels(operation="update", status="success").inc()
    logger.info("Updated provider: id=%s", provider_id)
    return _to_response(record)


@app.delete("/providers/{provider_id}", status_code=204)
async def delete_provider(provider_id: str):
    """Remove a provider."""
    if provider_id not in _providers:
        ops_counter.labels(operation="delete", status="not_found").inc()
        raise HTTPException(status_code=404, detail=f"Provider '{provider_id}' not found")

    del _providers[provider_id]
    providers_gauge.set(len(_providers))
    ops_counter.labels(operation="delete", status="success").inc()
    logger.info("Deleted provider: id=%s", provider_id)

"""
A2A Agent Registry
Stores Agent Cards (name, description, supported methods, capabilities).
Provides CRUD operations for agent registration and discovery.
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
agents_gauge = Gauge("agent_registry_agents_total", "Number of registered agents")
ops_counter = Counter("agent_registry_operations_total", "Registry operations", ["operation", "status"])

# ---------- Models ----------
class AgentCapability(BaseModel):
    name: str
    description: str
    input_schema: Optional[Dict] = None
    output_schema: Optional[Dict] = None


class AgentCard(BaseModel):
    name: str = Field(..., description="Human-readable agent name")
    description: str = Field(..., description="What the agent does")
    version: str = Field(default="1.0.0")
    endpoint_url: str = Field(..., description="Base URL of the A2A agent")
    supported_methods: List[str] = Field(default_factory=list, description="List of A2A methods supported")
    capabilities: List[AgentCapability] = Field(default_factory=list)
    tags: List[str] = Field(default_factory=list)
    metadata: Optional[Dict] = None
    auth_required: bool = False
    auth_token: Optional[str] = Field(None, exclude=True)  # stored but not exposed


class AgentCardResponse(BaseModel):
    id: str
    name: str
    description: str
    version: str
    endpoint_url: str
    supported_methods: List[str]
    capabilities: List[AgentCapability]
    tags: List[str]
    metadata: Optional[Dict]
    auth_required: bool
    registered_at: float
    updated_at: float
    status: str = "active"


class AgentCardUpdate(BaseModel):
    description: Optional[str] = None
    version: Optional[str] = None
    endpoint_url: Optional[str] = None
    supported_methods: Optional[List[str]] = None
    capabilities: Optional[List[AgentCapability]] = None
    tags: Optional[List[str]] = None
    metadata: Optional[Dict] = None
    auth_required: Optional[bool] = None
    status: Optional[str] = None


# ---------- Storage ----------
_agents: Dict[str, dict] = {}


def _to_response(agent: dict) -> AgentCardResponse:
    return AgentCardResponse(**{k: v for k, v in agent.items() if k != "auth_token"})


# ---------- App ----------
app = FastAPI(title="A2A Agent Registry", version="1.0.0")


@app.get("/health")
async def health():
    return {"status": "healthy", "agents_count": len(_agents)}


@app.get("/metrics")
async def metrics():
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/agents", response_model=AgentCardResponse, status_code=201)
async def register_agent(card: AgentCard):
    """Register a new A2A agent."""
    # Check for duplicate name
    for existing in _agents.values():
        if existing["name"] == card.name:
            ops_counter.labels(operation="register", status="conflict").inc()
            raise HTTPException(status_code=409, detail=f"Agent with name '{card.name}' already registered")

    agent_id = str(uuid.uuid4())
    now = time.time()
    agent_record = {
        **card.model_dump(),
        "id": agent_id,
        "registered_at": now,
        "updated_at": now,
        "status": "active",
    }
    _agents[agent_id] = agent_record
    agents_gauge.set(len(_agents))
    ops_counter.labels(operation="register", status="success").inc()
    logger.info("Registered agent: id=%s name=%s", agent_id, card.name)
    return _to_response(agent_record)


@app.get("/agents", response_model=List[AgentCardResponse])
async def list_agents(
    tag: Optional[str] = None,
    method: Optional[str] = None,
    status: Optional[str] = None,
):
    """List all registered agents with optional filters."""
    results = list(_agents.values())
    if tag:
        results = [a for a in results if tag in a.get("tags", [])]
    if method:
        results = [a for a in results if method in a.get("supported_methods", [])]
    if status:
        results = [a for a in results if a.get("status") == status]
    ops_counter.labels(operation="list", status="success").inc()
    return [_to_response(a) for a in results]


@app.get("/agents/{agent_id}", response_model=AgentCardResponse)
async def get_agent(agent_id: str):
    """Get a specific agent by ID."""
    if agent_id not in _agents:
        ops_counter.labels(operation="get", status="not_found").inc()
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")
    ops_counter.labels(operation="get", status="success").inc()
    return _to_response(_agents[agent_id])


@app.patch("/agents/{agent_id}", response_model=AgentCardResponse)
async def update_agent(agent_id: str, update: AgentCardUpdate):
    """Update agent fields."""
    if agent_id not in _agents:
        ops_counter.labels(operation="update", status="not_found").inc()
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

    agent = _agents[agent_id]
    update_data = update.model_dump(exclude_none=True)
    agent.update(update_data)
    agent["updated_at"] = time.time()
    ops_counter.labels(operation="update", status="success").inc()
    logger.info("Updated agent: id=%s fields=%s", agent_id, list(update_data.keys()))
    return _to_response(agent)


@app.delete("/agents/{agent_id}", status_code=204)
async def delete_agent(agent_id: str):
    """Deregister an agent."""
    if agent_id not in _agents:
        ops_counter.labels(operation="delete", status="not_found").inc()
        raise HTTPException(status_code=404, detail=f"Agent '{agent_id}' not found")

    del _agents[agent_id]
    agents_gauge.set(len(_agents))
    ops_counter.labels(operation="delete", status="success").inc()
    logger.info("Deleted agent: id=%s", agent_id)


@app.get("/agents/{agent_id}/card")
async def get_agent_card(agent_id: str):
    """Return the Agent Card in A2A-compatible format."""
    if agent_id not in _agents:
        raise HTTPException(status_code=404, detail="Agent not found")
    a = _agents[agent_id]
    return {
        "schema_version": "1.0",
        "id": a["id"],
        "name": a["name"],
        "description": a["description"],
        "version": a["version"],
        "url": a["endpoint_url"],
        "capabilities": a.get("capabilities", []),
        "supported_methods": a.get("supported_methods", []),
        "auth": {"required": a.get("auth_required", False)},
        "tags": a.get("tags", []),
    }

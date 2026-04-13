"""
Metrics module
Prometheus counters/histograms for the gateway.
All metrics are exported via /metrics endpoint.
"""
from prometheus_client import Counter, Gauge, Histogram

# ── Request-level metrics ──────────────────────────────────────────────────────
gateway_requests_total = Counter(
    "gateway_requests_total",
    "Total requests received by the gateway",
    ["model", "provider", "strategy", "status"],
)

gateway_request_duration = Histogram(
    "gateway_request_duration_seconds",
    "End-to-end request duration (gateway perspective)",
    ["model", "provider"],
    buckets=[0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 30.0],
)

# ── LLM-specific metrics ───────────────────────────────────────────────────────
llm_ttft = Histogram(
    "llm_ttft_seconds",
    "Time-to-first-token (streaming only)",
    ["model", "provider"],
    buckets=[0.05, 0.1, 0.2, 0.5, 1.0, 2.0, 5.0],
)

llm_tpot = Histogram(
    "llm_tpot_milliseconds",
    "Time-per-output-token in ms (streaming only)",
    ["model", "provider"],
    buckets=[5, 10, 20, 50, 100, 200, 500],
)

llm_tokens_total = Counter(
    "llm_tokens_total",
    "Total tokens processed",
    ["model", "provider", "type"],  # type: input / output
)

llm_cost_total = Counter(
    "llm_cost_usd_total",
    "Estimated cost in USD",
    ["model", "provider"],
)

# ── Provider health ────────────────────────────────────────────────────────────
provider_circuit_open = Gauge(
    "provider_circuit_open",
    "1 if circuit breaker is open for this provider",
    ["provider"],
)

provider_avg_latency = Gauge(
    "provider_avg_latency_seconds",
    "Rolling average latency per provider",
    ["provider"],
)

provider_success_rate = Gauge(
    "provider_success_rate",
    "Rolling success rate per provider (0-1)",
    ["provider"],
)

# ── Guardrails ────────────────────────────────────────────────────────────────
guardrail_blocks_total = Counter(
    "guardrail_blocks_total",
    "Requests blocked by guardrails",
    ["reason"],
)

# ── Auth ──────────────────────────────────────────────────────────────────────
auth_failures_total = Counter(
    "auth_failures_total",
    "Authentication failures",
    ["reason"],
)

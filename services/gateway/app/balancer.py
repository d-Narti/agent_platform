"""
Load Balancer
Implements multiple routing strategies:
  - round_robin     : even distribution per model
  - weighted        : probabilistic based on weights
  - latency_based   : prefer lowest avg latency
  - health_aware    : combined success-rate × latency score

Circuit breaker: after N consecutive failures a provider is
temporarily removed from the pool for CIRCUIT_COOLDOWN seconds.
"""
import asyncio
import logging
import random
import time
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)

CIRCUIT_FAILURE_THRESHOLD = 3   # failures before opening circuit
CIRCUIT_COOLDOWN_SECONDS = 60   # seconds before retrying


class BalancingStrategy(str, Enum):
    ROUND_ROBIN = "round_robin"
    WEIGHTED = "weighted"
    LATENCY_BASED = "latency_based"
    HEALTH_AWARE = "health_aware"


@dataclass
class ProviderStats:
    total_requests: int = 0
    successful_requests: int = 0
    failed_requests: int = 0
    consecutive_failures: int = 0
    avg_latency: float = 0.0
    p50_latency: float = 0.0
    p95_latency: float = 0.0
    latency_samples: List[float] = field(default_factory=list)
    circuit_open: bool = False
    circuit_open_until: Optional[float] = None


@dataclass
class ProviderConfig:
    id: str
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
    stats: ProviderStats = field(default_factory=ProviderStats)


class LoadBalancer:
    def __init__(self, strategy: BalancingStrategy = BalancingStrategy.ROUND_ROBIN):
        self.strategy = strategy
        self._providers: Dict[str, ProviderConfig] = {}
        # model -> [provider_id, ...]
        self._model_index: Dict[str, List[str]] = {}
        # round-robin counters per model
        self._rr_counters: Dict[str, int] = {}
        self._lock = asyncio.Lock()

    # ------------------------------------------------------------------
    # Provider management
    # ------------------------------------------------------------------

    async def add_provider(self, cfg: ProviderConfig) -> None:
        async with self._lock:
            self._providers[cfg.id] = cfg
            for model in cfg.models:
                self._model_index.setdefault(model, [])
                if cfg.id not in self._model_index[model]:
                    self._model_index[model].append(cfg.id)
            logger.info("Added provider: id=%s name=%s models=%s", cfg.id, cfg.name, cfg.models)

    async def remove_provider(self, provider_id: str) -> None:
        async with self._lock:
            cfg = self._providers.pop(provider_id, None)
            if cfg:
                for model in cfg.models:
                    self._model_index.get(model, [])
                    if provider_id in self._model_index.get(model, []):
                        self._model_index[model].remove(provider_id)

    async def list_providers(self) -> List[ProviderConfig]:
        async with self._lock:
            return list(self._providers.values())

    async def get_provider(self, provider_id: str) -> Optional[ProviderConfig]:
        async with self._lock:
            return self._providers.get(provider_id)

    # ------------------------------------------------------------------
    # Selection
    # ------------------------------------------------------------------

    async def select(self, model: str) -> Optional[ProviderConfig]:
        async with self._lock:
            available = self._available_for_model(model)
            if not available:
                logger.warning("No available provider for model=%s", model)
                return None

            if self.strategy == BalancingStrategy.ROUND_ROBIN:
                return self._round_robin(model, available)
            elif self.strategy == BalancingStrategy.WEIGHTED:
                return self._weighted(available)
            elif self.strategy == BalancingStrategy.LATENCY_BASED:
                return self._latency_based(available)
            elif self.strategy == BalancingStrategy.HEALTH_AWARE:
                return self._health_aware(available)
            return self._round_robin(model, available)

    def _available_for_model(self, model: str) -> List[ProviderConfig]:
        """Return healthy, enabled providers that serve the model."""
        now = time.time()
        pids = self._model_index.get(model, [])
        result = []
        for pid in pids:
            p = self._providers.get(pid)
            if not p or not p.enabled:
                continue
            if p.stats.circuit_open:
                if p.stats.circuit_open_until and now >= p.stats.circuit_open_until:
                    # Reset circuit
                    p.stats.circuit_open = False
                    p.stats.circuit_open_until = None
                    p.stats.consecutive_failures = 0
                    logger.info("Circuit reset for provider=%s", pid)
                    result.append(p)
                # else: still open, skip
            else:
                result.append(p)
        return result

    def _round_robin(self, model: str, providers: List[ProviderConfig]) -> ProviderConfig:
        idx = self._rr_counters.get(model, 0) % len(providers)
        self._rr_counters[model] = idx + 1
        return providers[idx]

    def _weighted(self, providers: List[ProviderConfig]) -> ProviderConfig:
        total = sum(p.weight for p in providers)
        if total == 0:
            return random.choice(providers)
        r = random.uniform(0, total)
        cumulative = 0.0
        for p in providers:
            cumulative += p.weight
            if r <= cumulative:
                return p
        return providers[-1]

    def _latency_based(self, providers: List[ProviderConfig]) -> ProviderConfig:
        def sort_key(p: ProviderConfig) -> float:
            if p.stats.total_requests == 0:
                return float("inf")  # put untested providers last so we try them
            return p.stats.avg_latency

        # Give untested providers a fair chance with a small random factor
        untested = [p for p in providers if p.stats.total_requests == 0]
        if untested:
            return random.choice(untested)
        return min(providers, key=sort_key)

    def _health_aware(self, providers: List[ProviderConfig]) -> ProviderConfig:
        def score(p: ProviderConfig) -> float:
            if p.stats.total_requests == 0:
                return 1.0
            success_rate = p.stats.successful_requests / max(p.stats.total_requests, 1)
            latency_score = 1.0 / (p.stats.avg_latency + 0.001)
            priority_boost = p.priority * 0.1
            return success_rate * latency_score + priority_boost

        return max(providers, key=score)

    # ------------------------------------------------------------------
    # Stats recording
    # ------------------------------------------------------------------

    async def record_success(self, provider_id: str, latency: float) -> None:
        async with self._lock:
            p = self._providers.get(provider_id)
            if not p:
                return
            s = p.stats
            s.total_requests += 1
            s.successful_requests += 1
            s.consecutive_failures = 0
            s.latency_samples.append(latency)
            if len(s.latency_samples) > 500:
                s.latency_samples = s.latency_samples[-500:]
            self._update_latency_stats(s)

    async def record_failure(self, provider_id: str) -> None:
        async with self._lock:
            p = self._providers.get(provider_id)
            if not p:
                return
            s = p.stats
            s.total_requests += 1
            s.failed_requests += 1
            s.consecutive_failures += 1
            if s.consecutive_failures >= CIRCUIT_FAILURE_THRESHOLD:
                s.circuit_open = True
                s.circuit_open_until = time.time() + CIRCUIT_COOLDOWN_SECONDS
                logger.warning(
                    "Circuit breaker OPEN for provider=%s until=%.0f",
                    provider_id,
                    s.circuit_open_until,
                )

    @staticmethod
    def _update_latency_stats(s: ProviderStats) -> None:
        samples = sorted(s.latency_samples)
        n = len(samples)
        s.avg_latency = sum(samples) / n
        s.p50_latency = samples[n // 2]
        s.p95_latency = samples[min(int(n * 0.95), n - 1)]

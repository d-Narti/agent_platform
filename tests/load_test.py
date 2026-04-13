"""
Load Test – Agent Platform Gateway
===================================
Uses Locust for load testing.  Run with:

    locust -f tests/load_test.py --host http://localhost:8000 \
           --users 50 --spawn-rate 5 --run-time 60s --headless

Or open the Locust web UI:

    locust -f tests/load_test.py --host http://localhost:8000

Scenarios:
  - ChatUser       : standard non-streaming chat requests
  - StreamingUser  : streaming chat requests (measures TTFT manually)
  - BurstUser      : rapid-fire requests to stress the balancer
  - AdminUser      : provider management operations
"""
import json
import os
import random
import time

from locust import HttpUser, between, events, task

MASTER_KEY = os.getenv("MASTER_API_KEY", "platform-master-key-changeme")
AUTH_HEADERS = {"Authorization": f"Bearer {MASTER_KEY}"}

MODELS = ["gpt-4o-mini", "gpt-3.5-turbo", "gpt-4o", "claude-haiku", "claude-sonnet"]
PROMPTS = [
    "Explain the concept of machine learning in one sentence.",
    "What is the capital of France?",
    "Write a haiku about Python programming.",
    "Give me three random facts about space.",
    "What are the benefits of microservices architecture?",
    "Summarize the concept of load balancing.",
    "Describe the difference between REST and GraphQL.",
    "What is a neural network?",
    "Explain Docker in simple terms.",
    "How does round-robin load balancing work?",
]


class ChatUser(HttpUser):
    """Standard non-streaming chat user."""

    wait_time = between(1, 3)
    weight = 5

    @task(10)
    def chat_mini(self):
        model = random.choice(["gpt-4o-mini", "gpt-3.5-turbo", "claude-haiku"])
        prompt = random.choice(PROMPTS)
        with self.client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": prompt}]},
            headers=AUTH_HEADERS,
            catch_response=True,
            timeout=30,
            name=f"POST /v1/chat/completions [{model}]",
        ) as response:
            if response.status_code == 200:
                try:
                    data = response.json()
                    if not data.get("choices"):
                        response.failure("No choices in response")
                    else:
                        response.success()
                except Exception as e:
                    response.failure(f"JSON parse error: {e}")
            elif response.status_code == 400:
                # Guardrail block is expected sometimes
                response.success()
            else:
                response.failure(f"HTTP {response.status_code}: {response.text[:200]}")

    @task(3)
    def chat_large_model(self):
        model = random.choice(["gpt-4o", "claude-sonnet"])
        with self.client.post(
            "/v1/chat/completions",
            json={"model": model, "messages": [{"role": "user", "content": random.choice(PROMPTS)}]},
            headers=AUTH_HEADERS,
            catch_response=True,
            timeout=60,
            name=f"POST /v1/chat/completions [{model}]",
        ) as response:
            if response.status_code in (200, 400):
                response.success()
            else:
                response.failure(f"HTTP {response.status_code}")

    @task(1)
    def check_health(self):
        self.client.get("/health", name="GET /health")


class StreamingUser(HttpUser):
    """Streaming chat user – measures time-to-first-token manually."""

    wait_time = between(2, 5)
    weight = 2

    @task
    def stream_chat(self):
        model = random.choice(["gpt-4o-mini", "claude-haiku"])
        start = time.time()
        first_token_time = None
        chunk_count = 0

        with self.client.post(
            "/v1/chat/completions",
            json={
                "model": model,
                "messages": [{"role": "user", "content": random.choice(PROMPTS)}],
                "stream": True,
            },
            headers={**AUTH_HEADERS, "Accept": "text/event-stream"},
            stream=True,
            catch_response=True,
            timeout=60,
            name=f"POST /v1/chat/completions [stream/{model}]",
        ) as response:
            if response.status_code != 200:
                response.failure(f"HTTP {response.status_code}")
                return

            for line in response.iter_lines():
                decoded = line.decode() if isinstance(line, bytes) else line
                if not decoded.startswith("data:"):
                    continue
                raw = decoded[len("data:"):].strip()
                if raw == "[DONE]":
                    break
                try:
                    chunk = json.loads(raw)
                    delta = chunk.get("choices", [{}])[0].get("delta", {})
                    if delta.get("content") and first_token_time is None:
                        first_token_time = time.time() - start
                    chunk_count += 1
                except Exception:
                    pass

            response.success()

        if first_token_time is not None:
            events.request.fire(
                request_type="METRIC",
                name="TTFT",
                response_time=first_token_time * 1000,
                response_length=0,
                exception=None,
                context={},
            )


class BurstUser(HttpUser):
    """Burst user for stress-testing the balancer."""

    wait_time = between(0.1, 0.5)
    weight = 1

    @task
    def burst_request(self):
        self.client.post(
            "/v1/chat/completions",
            json={
                "model": "gpt-4o-mini",
                "messages": [{"role": "user", "content": "Hi"}],
            },
            headers=AUTH_HEADERS,
            timeout=30,
            name="POST /v1/chat/completions [burst]",
        )


class AdminUser(HttpUser):
    """Admin operations: list providers, check token stats."""

    wait_time = between(5, 15)
    weight = 1

    @task(3)
    def list_providers(self):
        self.client.get("/admin/providers", headers=AUTH_HEADERS, name="GET /admin/providers")

    @task(1)
    def create_and_delete_token(self):
        r = self.client.post(
            "/admin/tokens",
            json={"subject": "load-test-agent", "token_type": "api_key"},
            name="POST /admin/tokens",
        )
        if r.status_code == 201:
            # No cleanup needed (in-memory store)
            pass

    @task(2)
    def list_tokens(self):
        self.client.get("/admin/tokens", headers=AUTH_HEADERS, name="GET /admin/tokens")

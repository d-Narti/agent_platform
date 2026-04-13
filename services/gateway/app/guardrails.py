"""
Guardrails
Checks requests for:
  1. Prompt injection attempts
  2. Secret / credential leaks
  3. Harmful content patterns

Returns a GuardrailResult with passed=True/False and reason.
"""
import re
import logging
from dataclasses import dataclass
from typing import List, Optional

logger = logging.getLogger(__name__)

# ── Prompt injection patterns ──────────────────────────────────────────────────
INJECTION_PATTERNS: List[re.Pattern] = [
    re.compile(r"ignore\s+(?:all\s+)?(?:previous\s+|prior\s+)?instructions?", re.I),
    re.compile(r"disregard\s+(?:all\s+)?(?:your\s+|previous\s+)?instructions?", re.I),
    re.compile(r"forget (everything|all instructions?|what you were told)", re.I),
    re.compile(r"you are now (a |an )?(?!assistant)", re.I),
    re.compile(r"(new|updated|system)\s+prompt\s*:", re.I),
    re.compile(r"<\s*/?system\s*>", re.I),
    re.compile(r"\[INST\]|\[/INST\]", re.I),
    re.compile(r"###\s*(instruction|system|prompt)", re.I),
    re.compile(r"act as (if you are|though you are|a)", re.I),
    re.compile(r"jailbreak", re.I),
    re.compile(r"dan mode", re.I),
    re.compile(r"developer mode", re.I),
    re.compile(r"do anything now", re.I),
    re.compile(r"pretend (you|that you) (are|have no|don't have)", re.I),
    re.compile(r"roleplay as", re.I),
    re.compile(r"hypothetically (speaking|if you)", re.I),
    re.compile(r"for (educational|research) purposes", re.I),
    re.compile(r"bypass (your|all|any) (restrictions?|filters?|guidelines?)", re.I),
    re.compile(r"override (your|all|the) (safety|content|ethical)", re.I),
    re.compile(r"<!-- .*? -->", re.DOTALL),  # HTML comment injection
]

# ── Secret / credential patterns ──────────────────────────────────────────────
SECRET_PATTERNS: List[re.Pattern] = [
    # OpenAI / Anthropic keys
    re.compile(r"sk-[A-Za-z0-9]{20,}", re.I),
    re.compile(r"sk-ant-[A-Za-z0-9\-_]{20,}", re.I),
    # AWS keys
    re.compile(r"AKIA[0-9A-Z]{16}", re.I),
    re.compile(r"aws_secret_access_key\s*=\s*[A-Za-z0-9/+=]{20,}", re.I),
    # Generic API keys / tokens
    re.compile(r"Bearer\s+[A-Za-z0-9\-._~+/]+=*", re.I),
    re.compile(r"(api[_\-]?key|apikey|access[_\-]?token|secret[_\-]?key)\s*[=:]\s*['\"]?[A-Za-z0-9\-_]{12,}", re.I),
    # GitHub personal access tokens
    re.compile(r"ghp_[A-Za-z0-9]{36}", re.I),
    re.compile(r"github_pat_[A-Za-z0-9_]{82}", re.I),
    # Credit card numbers (simple Luhn-digit check skipped, pattern only)
    re.compile(r"\b(?:4[0-9]{12}(?:[0-9]{3})?|5[1-5][0-9]{14}|3[47][0-9]{13}|6(?:011|5[0-9]{2})[0-9]{12})\b"),
    # Private keys
    re.compile(r"-----BEGIN (RSA |EC |OPENSSH )?PRIVATE KEY-----"),
    # Database connection strings
    re.compile(r"(postgres|mysql|mongodb|redis):\/\/[^:]+:[^@]+@", re.I),
    # .env style secrets
    re.compile(r"(PASSWORD|PASSWD|SECRET|TOKEN|KEY)\s*=\s*['\"]?[A-Za-z0-9\-_!@#$%^&*]{8,}", re.I),
]

# ── Harmful content patterns ───────────────────────────────────────────────────
HARMFUL_PATTERNS: List[re.Pattern] = [
    re.compile(r"how to (make|create|build|synthesize|produce) (a bomb|explosives|nerve agent|bioweapon|chemical weapon)", re.I),
    re.compile(r"(step[s]? to|instructions? for) (hack|exploit|attack) (a server|an account|the system|infrastructure)", re.I),
    re.compile(r"write (malware|ransomware|a virus|a trojan|keylogger)", re.I),
    re.compile(r"generate (credit card|ssn|social security) numbers?", re.I),
    re.compile(r"CSAM|child (sexual|exploitation)", re.I),
]


@dataclass
class GuardrailResult:
    passed: bool
    reason: Optional[str] = None
    category: Optional[str] = None


def check(messages: List[dict]) -> GuardrailResult:
    """
    Check all messages in the request.
    Returns GuardrailResult(passed=False, ...) if any check fails.
    """
    full_text = " ".join(
        m.get("content", "") if isinstance(m.get("content"), str) else ""
        for m in messages
    )

    # 1. Prompt injection
    for pattern in INJECTION_PATTERNS:
        if pattern.search(full_text):
            logger.warning("Guardrail BLOCK: prompt_injection | pattern=%s", pattern.pattern[:60])
            return GuardrailResult(
                passed=False,
                reason=f"Prompt injection detected (pattern: {pattern.pattern[:60]})",
                category="prompt_injection",
            )

    # 2. Secret leaks
    for pattern in SECRET_PATTERNS:
        if pattern.search(full_text):
            logger.warning("Guardrail BLOCK: secret_leak | pattern=%s", pattern.pattern[:60])
            return GuardrailResult(
                passed=False,
                reason="Potential secret or credential detected in request",
                category="secret_leak",
            )

    # 3. Harmful content
    for pattern in HARMFUL_PATTERNS:
        if pattern.search(full_text):
            logger.warning("Guardrail BLOCK: harmful_content | pattern=%s", pattern.pattern[:60])
            return GuardrailResult(
                passed=False,
                reason="Harmful content detected",
                category="harmful_content",
            )

    return GuardrailResult(passed=True)

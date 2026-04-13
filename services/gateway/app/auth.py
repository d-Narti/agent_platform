"""
Authorization module
Supports two credential types:
  - Agent tokens  : JWT-signed, short-lived (for agents calling the gateway)
  - API keys      : static opaque strings (for direct API clients)

Tokens are stored in an in-memory registry; in production back this with Redis/DB.
"""
import logging
import os
import time
import uuid
from typing import Dict, Optional

from fastapi import HTTPException, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from jose import JWTError, jwt
from pydantic import BaseModel

logger = logging.getLogger(__name__)

JWT_SECRET = os.getenv("JWT_SECRET", "super-secret-key-change-in-production")
JWT_ALGORITHM = "HS256"
JWT_EXPIRE_SECONDS = int(os.getenv("JWT_EXPIRE_SECONDS", "3600"))

# Static master API key that always works (useful for initial setup / testing)
MASTER_API_KEY = os.getenv("MASTER_API_KEY", "platform-master-key-changeme")

bearer_scheme = HTTPBearer(auto_error=False)


class TokenRecord(BaseModel):
    token_id: str
    token: str
    subject: str          # agent id or client name
    token_type: str       # "api_key" | "jwt"
    created_at: float
    expires_at: Optional[float]
    scopes: list[str] = []
    enabled: bool = True


# In-memory token store  {token_value -> TokenRecord}
_tokens: Dict[str, TokenRecord] = {
    MASTER_API_KEY: TokenRecord(
        token_id="master",
        token=MASTER_API_KEY,
        subject="master",
        token_type="api_key",
        created_at=time.time(),
        expires_at=None,
        scopes=["*"],
    )
}


# ── Token management (admin API) ───────────────────────────────────────────────

def create_api_key(subject: str, scopes: list[str] | None = None) -> TokenRecord:
    key = f"plat-{uuid.uuid4().hex}"
    record = TokenRecord(
        token_id=str(uuid.uuid4()),
        token=key,
        subject=subject,
        token_type="api_key",
        created_at=time.time(),
        expires_at=None,
        scopes=scopes or ["chat"],
    )
    _tokens[key] = record
    logger.info("Created API key for subject=%s id=%s", subject, record.token_id)
    return record


def create_jwt_token(subject: str, scopes: list[str] | None = None) -> str:
    now = time.time()
    payload = {
        "sub": subject,
        "iat": now,
        "exp": now + JWT_EXPIRE_SECONDS,
        "jti": str(uuid.uuid4()),
        "scopes": scopes or ["chat"],
    }
    token = jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)
    record = TokenRecord(
        token_id=payload["jti"],
        token=token,
        subject=subject,
        token_type="jwt",
        created_at=now,
        expires_at=now + JWT_EXPIRE_SECONDS,
        scopes=scopes or ["chat"],
    )
    _tokens[token] = record
    return token


def revoke_token(token_value: str) -> bool:
    if token_value in _tokens:
        _tokens[token_value].enabled = False
        return True
    return False


def list_tokens() -> list[TokenRecord]:
    return list(_tokens.values())


# ── Verification ───────────────────────────────────────────────────────────────

def _verify_jwt(token: str) -> Optional[str]:
    """Return subject if valid JWT, else None."""
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        return payload.get("sub")
    except JWTError:
        return None


def verify_token(token: str) -> TokenRecord:
    """
    Verify a bearer token. Raises HTTPException on failure.
    Accepts: static API keys, JWT tokens.
    """
    # 1. Check registry
    record = _tokens.get(token)
    if record:
        if not record.enabled:
            raise HTTPException(status_code=401, detail="Token has been revoked")
        if record.expires_at and time.time() > record.expires_at:
            raise HTTPException(status_code=401, detail="Token has expired")
        return record

    # 2. Try JWT decode (token might not be in registry but still valid)
    subject = _verify_jwt(token)
    if subject:
        return TokenRecord(
            token_id="jwt-dynamic",
            token=token,
            subject=subject,
            token_type="jwt",
            created_at=time.time(),
            expires_at=None,
            scopes=["chat"],
        )

    raise HTTPException(status_code=401, detail="Invalid or missing authentication token")


# ── FastAPI dependency ─────────────────────────────────────────────────────────

AUTH_ENABLED = os.getenv("AUTH_ENABLED", "true").lower() == "true"


async def require_auth(
    credentials: Optional[HTTPAuthorizationCredentials] = Security(bearer_scheme),
) -> Optional[TokenRecord]:
    """
    FastAPI dependency. If AUTH_ENABLED=false, bypass auth (dev mode).
    """
    if not AUTH_ENABLED:
        return None

    if not credentials:
        from .metrics import auth_failures_total
        auth_failures_total.labels(reason="missing_token").inc()
        raise HTTPException(
            status_code=401,
            detail="Authentication required. Provide 'Authorization: Bearer <token>' header.",
        )

    try:
        record = verify_token(credentials.credentials)
        return record
    except HTTPException:
        from .metrics import auth_failures_total
        auth_failures_total.labels(reason="invalid_token").inc()
        raise

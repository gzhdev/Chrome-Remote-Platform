"""Token generation and HMAC-SHA256 hashing helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets


def generate_api_key(pepper: str) -> tuple[str, str, str]:
    """Generate (plaintext_key, prefix, key_hash) in rbp_<prefix8>_<secret32> format."""
    prefix = secrets.token_hex(4)  # 8 hex chars
    secret = secrets.token_urlsafe(24)  # 32 urlsafe chars
    plaintext = f"rbp_{prefix}_{secret}"
    return plaintext, prefix, hash_secret(pepper, secret)


def parse_api_key(token: str) -> tuple[str, str] | None:
    """Parse rbp_<prefix>_<secret> into (prefix, secret), or None if malformed."""
    if not token.startswith("rbp_"):
        return None
    parts = token.split("_", 2)
    if len(parts) != 3 or not parts[1] or not parts[2]:
        return None
    return parts[1], parts[2]


def generate_node_credential(node_id: str, pepper: str) -> tuple[str, str]:
    """Generate (plaintext_credential, secret_hash) in rbpn_<node>_<secret> format."""
    secret = secrets.token_urlsafe(32)
    plaintext = f"rbpn_{node_id}_{secret}"
    return plaintext, hash_secret(pepper, plaintext)


def generate_opaque_token(pepper: str | None = None) -> tuple[str, str]:
    """Generate a high-entropy 32-byte urlsafe token and its SHA-256 (or HMAC) hash."""
    raw = secrets.token_urlsafe(32)
    digest = hash_secret(pepper, raw) if pepper else sha256_hex(raw)
    return raw, digest


def derive_idempotent_connect_ticket(
    pepper: str,
    *,
    ticket_id: str,
    principal_id: str,
    lease_id: str,
    idempotency_key: str,
) -> tuple[str, str]:
    """Deterministically derive an opaque connect ticket & hash across replicas/restarts."""
    context = f"connect-ticket-idemp-v1:{ticket_id}:{principal_id}:{lease_id}:{idempotency_key}"
    digest_bytes = hmac.new(
        pepper.encode("utf-8"), context.encode("utf-8"), hashlib.sha256
    ).digest()
    raw = base64.urlsafe_b64encode(digest_bytes).decode("ascii").rstrip("=")
    return raw, hash_secret(pepper, raw)


def hash_secret(pepper: str, value: str) -> str:
    """Compute HMAC-SHA256 hex digest using server_pepper."""
    return hmac.new(pepper.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()


def sha256_hex(value: str) -> str:
    """Compute plain SHA-256 hex digest (for one-time high-entropy tokens)."""
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))

"""HTTP authentication and principal resolution for the Aigineering server.

Rules (WP-1 §3):
- Unauthenticated business/enumeration requests return 401.
- Static configured Operator Bearer token grants READ-ONLY access; ANY write
  (POST) request presenting a static Operator Bearer token returns 403.
- Worker read requests use an Ed25519-signed ``AigWorker`` Authorization header
  bound to the exact HTTP method, path, query string, timestamp, domain, worker,
  actor/key, contract, claim, and epoch. The server never accepts raw unsigned
  identity headers and never handles private keys.
- All state-changing writes require an Ed25519-signed CandidateProposal.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import os
import time
from collections.abc import Mapping
from typing import Any

from fastapi import Request

from aigineering.app import OperatorPrincipal, WorkerPrincipal
from aigineering.core.actor_facts import load_effective_actor_keys
from aigineering.core.domain import load_genesis
from aigineering.protocol.candidate import (
    CandidateProposal,
    candidate_proposal_from_dict,
)
from aigineering.protocol.signing import Ed25519Verifier

OPERATOR_TOKEN_ENV = "AIGINEERING_OPERATOR_TOKEN"
WORKER_AUTH_SCHEME = "AigWorker"
WORKER_AUTH_MAX_SKEW_SECONDS = 300
_MAX_WORKER_AUTH_TOKEN_LEN = 4096

_REQUIRED_WORKER_AUTH_KEYS = frozenset(
    {
        "domain_id",
        "worker_id",
        "actor_id",
        "key_id",
        "contract_id",
        "claim_id",
        "epoch",
        "method",
        "path",
        "query",
        "timestamp",
    }
)
_CANDIDATE_AUTH_FIELDS = (
    "id",
    "domain_id",
    "actor_id",
    "key_id",
    "signature_kind",
    "signature",
    "effects",
)


class HttpAuthError(Exception):
    """Structured authentication (401) or authorization (403) failure."""

    def __init__(self, status_code: int, error_code: str, reason: str) -> None:
        super().__init__(reason)
        self.status_code = status_code
        self.error_code = error_code
        self.reason = reason


def _configured_operator_token() -> str:
    return os.getenv(OPERATOR_TOKEN_ENV, "").strip()


def _parse_authorization_header(request: Request) -> tuple[str, str] | None:
    raw = request.headers.get("authorization", "")
    if not raw or not isinstance(raw, str):
        return None
    parts = raw.strip().split(" ", 1)
    if len(parts) != 2:
        return ("", "")
    return parts[0], parts[1].strip()


def _verify_operator_token(token: str) -> bool:
    configured = _configured_operator_token()
    if not configured or not token:
        return False
    return hmac.compare_digest(token.encode("utf-8"), configured.encode("utf-8"))


def _canonical_query(request: Request) -> str:
    items = sorted(request.query_params.multi_items())
    return "&".join(f"{key}={value}" for key, value in items)


def _decode_worker_auth_token(token: str) -> tuple[bytes, dict[str, Any], str]:
    if not token or len(token) > _MAX_WORKER_AUTH_TOKEN_LEN or "." not in token:
        raise HttpAuthError(401, "unauthenticated", "Malformed worker credential")
    payload_b64, signature = token.split(".", 1)
    if not payload_b64 or not signature.startswith("ed25519:"):
        raise HttpAuthError(401, "unauthenticated", "Malformed worker credential")
    padding = "=" * (-len(payload_b64) % 4)
    try:
        payload_bytes = base64.urlsafe_b64decode(
            (payload_b64 + padding).encode("ascii")
        )
        if base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=") != (
            payload_b64
        ):
            raise ValueError("non-canonical base64url")
        decoded = json.loads(payload_bytes.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, ValueError, TypeError) as exc:
        raise HttpAuthError(
            401, "unauthenticated", "Malformed worker credential"
        ) from exc
    if not isinstance(decoded, dict) or set(decoded) != _REQUIRED_WORKER_AUTH_KEYS:
        raise HttpAuthError(401, "unauthenticated", "Malformed worker credential")
    for field in (
        "domain_id",
        "worker_id",
        "actor_id",
        "key_id",
        "contract_id",
        "claim_id",
        "method",
        "path",
    ):
        if not isinstance(decoded[field], str) or not decoded[field].strip():
            raise HttpAuthError(401, "unauthenticated", "Malformed worker credential")
    if not isinstance(decoded["query"], str):
        raise HttpAuthError(401, "unauthenticated", "Malformed worker credential")
    if type(decoded["epoch"]) is not int or decoded["epoch"] < 1:
        raise HttpAuthError(401, "unauthenticated", "Malformed worker credential")
    if type(decoded["timestamp"]) is not int:
        raise HttpAuthError(401, "unauthenticated", "Malformed worker credential")
    return payload_bytes, decoded, signature


def _authenticate_worker_header(
    request: Request, token: str, store: Any, *, now: float | None = None
) -> WorkerPrincipal:
    payload_bytes, claims, signature = _decode_worker_auth_token(token)
    current_time = time.time() if now is None else now
    if abs(current_time - claims["timestamp"]) > WORKER_AUTH_MAX_SKEW_SECONDS:
        raise HttpAuthError(401, "unauthenticated", "Worker credential expired")
    if (
        claims["method"].upper() != request.method.upper()
        or claims["path"] != request.url.path
        or claims["query"] != _canonical_query(request)
    ):
        raise HttpAuthError(
            401, "unauthenticated", "Worker credential does not match request"
        )

    try:
        genesis = load_genesis(store)
    except (LookupError, RuntimeError, ValueError) as exc:
        raise HttpAuthError(401, "unauthenticated", "Domain is uninitialized") from exc

    if claims["domain_id"] != genesis.id:
        raise HttpAuthError(403, "forbidden", "Cross-domain access is forbidden")

    actor_keys = load_effective_actor_keys(store, genesis)
    actor_key = next(
        (
            key
            for key in actor_keys
            if key.actor_id == claims["actor_id"] and key.key_id == claims["key_id"]
        ),
        None,
    )
    if (
        actor_key is None
        or actor_key.revoked
        or actor_key.kind != "ed25519"
        or not Ed25519Verifier().verify(payload_bytes, signature, actor_key.public_key)
    ):
        raise HttpAuthError(
            401, "unauthenticated", "Worker credential verification failed"
        )
    if "worker.submit" not in actor_key.capabilities:
        raise HttpAuthError(403, "forbidden", "Principal lacks worker authorization")
    if claims["worker_id"] != claims["actor_id"]:
        raise HttpAuthError(
            403, "forbidden", "Worker credential actor does not match worker_id"
        )
    registration = store.get_worker_registration(claims["worker_id"])
    if (
        registration is None
        or not registration.enabled
        or registration.actor_id != claims["actor_id"]
        or registration.key_id != claims["key_id"]
    ):
        raise HttpAuthError(
            403, "forbidden", "Worker registration is disabled or mismatched"
        )
    request.state.is_worker = True
    return WorkerPrincipal(
        domain_id=genesis.id,
        worker_id=claims["worker_id"],
        actor_id=claims["actor_id"],
        key_id=claims["key_id"],
        contract_id=claims["contract_id"],
        claim_id=claims["claim_id"],
        epoch=claims["epoch"],
    )


def preflight_read_auth(request: Request, *, operator_only: bool = False) -> None:
    """Reject missing or invalid headers before opening the workspace Store."""
    parsed = _parse_authorization_header(request)
    if parsed is None:
        raise HttpAuthError(401, "unauthenticated", "Authentication required")
    scheme, token = parsed
    if scheme == "Bearer":
        if not _verify_operator_token(token):
            raise HttpAuthError(401, "unauthenticated", "Invalid credentials")
        request.state.is_worker = False
        return
    if scheme == WORKER_AUTH_SCHEME:
        if operator_only:
            raise HttpAuthError(
                403, "forbidden", "Resource is restricted to read-only operators"
            )
        _decode_worker_auth_token(token)
        request.state.is_worker = True
        return
    raise HttpAuthError(401, "unauthenticated", "Unsupported authentication scheme")


def resolve_operator_token_without_store(request: Request) -> bool:
    """Authenticate an Operator Bearer header when no Store is required yet."""
    parsed = _parse_authorization_header(request)
    if parsed is None:
        raise HttpAuthError(401, "unauthenticated", "Authentication required")
    scheme, token = parsed
    if scheme == WORKER_AUTH_SCHEME:
        raise HttpAuthError(
            403, "forbidden", "Resource is restricted to read-only operators"
        )
    if scheme != "Bearer" or not _verify_operator_token(token):
        raise HttpAuthError(401, "unauthenticated", "Invalid credentials")
    request.state.is_worker = False
    return True


def resolve_read_principal(
    request: Request, store: Any
) -> OperatorPrincipal | WorkerPrincipal:
    """Resolve an authenticated Operator or Worker principal for a read request."""
    parsed = _parse_authorization_header(request)
    if parsed is None:
        raise HttpAuthError(401, "unauthenticated", "Authentication required")
    scheme, token = parsed
    if scheme == "Bearer":
        if not _verify_operator_token(token):
            raise HttpAuthError(401, "unauthenticated", "Invalid credentials")
        try:
            genesis = load_genesis(store)
        except (LookupError, RuntimeError, ValueError) as exc:
            raise HttpAuthError(
                401, "unauthenticated", "Domain is uninitialized"
            ) from exc
        requested_domain = request.headers.get("x-aig-domain", "").strip()
        if requested_domain and requested_domain != genesis.id:
            raise HttpAuthError(403, "forbidden", "Cross-domain access is forbidden")
        request.state.is_worker = False
        return OperatorPrincipal(domain_id=genesis.id)
    if scheme == WORKER_AUTH_SCHEME:
        return _authenticate_worker_header(request, token, store)
    raise HttpAuthError(401, "unauthenticated", "Unsupported authentication scheme")


def resolve_operator_only(request: Request, store: Any) -> OperatorPrincipal:
    """Require an authenticated Operator principal; reject Workers with 403."""
    principal = resolve_read_principal(request, store)
    if not isinstance(principal, OperatorPrincipal):
        raise HttpAuthError(
            403, "forbidden", "Resource is restricted to read-only operators"
        )
    return principal


def reject_static_operator_write(request: Request) -> None:
    """Enforce WP-1 §3.1: static Operator credentials are strictly read-only."""
    parsed = _parse_authorization_header(request)
    if parsed is None:
        return
    scheme, token = parsed
    if scheme == "Bearer":
        if _verify_operator_token(token):
            raise HttpAuthError(
                403,
                "forbidden",
                "Static operator credentials are read-only; writes require a signed Candidate",
            )
        raise HttpAuthError(401, "unauthenticated", "Invalid credentials")
    if scheme == WORKER_AUTH_SCHEME:
        request.state.is_worker = True


def reject_worker_management_header(request: Request) -> None:
    """Reject Worker Authorization headers on management POST routes."""
    parsed = _parse_authorization_header(request)
    if parsed is None:
        return
    scheme, _token = parsed
    if scheme == WORKER_AUTH_SCHEME:
        request.state.is_worker = True
        raise HttpAuthError(
            403,
            "forbidden",
            "Worker credentials cannot invoke management operations",
        )


def parse_signed_candidate_body(raw_body: Any) -> CandidateProposal:
    """Validate that a POST body carries a signed Candidate envelope, then parse it."""
    if not isinstance(raw_body, Mapping):
        raise HttpAuthError(401, "unauthenticated", "Signed Candidate required")
    for field in _CANDIDATE_AUTH_FIELDS:
        if field not in raw_body:
            raise HttpAuthError(401, "unauthenticated", "Signed Candidate required")
    for field in (
        "id",
        "domain_id",
        "actor_id",
        "key_id",
        "signature_kind",
        "signature",
    ):
        value = raw_body.get(field)
        if not isinstance(value, str) or not value.strip():
            raise HttpAuthError(401, "unauthenticated", "Signed Candidate required")
    if not isinstance(raw_body.get("effects"), list) or not raw_body["effects"]:
        raise HttpAuthError(401, "unauthenticated", "Signed Candidate required")
    try:
        return candidate_proposal_from_dict(dict(raw_body))
    except (TypeError, ValueError) as exc:
        raise ValueError(str(exc)) from exc


def candidate_has_worker_identity(store: Any, candidate: CandidateProposal) -> bool:
    """Return True if a Candidate targets a Worker binding or registered Worker."""
    if candidate.claim_binding is not None:
        return True
    try:
        registration = store.get_worker_registration(candidate.actor_id)
    except Exception:
        return False
    return registration is not None


def is_authenticated_worker_candidate(store: Any, candidate: CandidateProposal) -> bool:
    """Verify whether *candidate* is an authentically signed registered-Worker action."""
    if not candidate_has_worker_identity(store, candidate):
        return False
    try:
        genesis = load_genesis(store)
        if candidate.domain_id != genesis.id:
            return False
        actor_keys = load_effective_actor_keys(store, genesis)
    except Exception:
        return False
    actor_key = next(
        (
            key
            for key in actor_keys
            if key.actor_id == candidate.actor_id and key.key_id == candidate.key_id
        ),
        None,
    )
    if actor_key is None or actor_key.revoked or actor_key.kind != "ed25519":
        return False
    from aigineering.protocol.candidate import verify_candidate_proposal

    try:
        verify_candidate_proposal(candidate, genesis, actor_keys=actor_keys)
    except ValueError:
        return False
    return True

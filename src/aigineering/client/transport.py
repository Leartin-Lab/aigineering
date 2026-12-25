"""Thin local (`app/`) and remote HTTP (`server/`) transports for WorkerClient."""

from __future__ import annotations

import base64
import json
import time
from collections.abc import Callable, Mapping
from typing import Any, Protocol, runtime_checkable
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlparse
from urllib.request import Request, urlopen

from aigineering.app import (
    AppResult,
    Outcome,
    WorkerPrincipal,
    claim_package as app_claim_package,
    reconcile_candidate as app_reconcile_candidate,
    renew_claim as app_renew_claim,
    submit_candidate as app_submit_candidate,
)
from aigineering.protocol.candidate import (
    CandidateProposal,
    GenesisManifest,
    candidate_proposal_to_dict,
)
from aigineering.protocol.signing import Signer

_ID_KEYS = (
    "candidate_id",
    "receipt_id",
    "head_id",
    "claim_id",
    "rejection_id",
    "operation_record_id",
    "asset_ids",
    "contract_ids",
)
_OUTCOME_VALUES = frozenset(item.value for item in Outcome)


@runtime_checkable
class WorkerTransport(Protocol):
    """Transport boundary shared by in-process `app/` and remote HTTP callers."""

    def claim_package(self, candidate: CandidateProposal) -> AppResult: ...

    def renew_claim(self, claim_id: str, candidate: CandidateProposal) -> AppResult: ...

    def submit_candidate(self, candidate: CandidateProposal) -> AppResult: ...

    def reconcile_candidate(
        self,
        candidate_id: str,
        *,
        principal: WorkerPrincipal | None = None,
        signer: Signer | None = None,
    ) -> AppResult: ...


def build_worker_auth_header(
    principal: WorkerPrincipal,
    signer: Signer,
    *,
    method: str,
    path: str,
    query: str = "",
    timestamp: int | None = None,
) -> str:
    """Build WP-3B's signed ``Authorization: AigWorker ...`` header."""
    if not isinstance(principal, WorkerPrincipal):
        raise ValueError("principal must be a WorkerPrincipal")
    if (
        signer is None
        or not isinstance(signer, Signer)
        or signer.kind != "ed25519"
        or not signer.signer_id
    ):
        raise ValueError("AigWorker authentication requires an Ed25519 Signer")
    if not isinstance(method, str) or not method.strip():
        raise ValueError("method must be a non-empty string")
    if not isinstance(path, str) or not path.startswith("/"):
        raise ValueError("path must start with '/'")
    if not isinstance(query, str):
        raise ValueError("query must be a string")
    claims = {
        "domain_id": principal.domain_id,
        "worker_id": principal.worker_id,
        "actor_id": principal.actor_id,
        "key_id": principal.key_id,
        "contract_id": principal.contract_id,
        "claim_id": principal.claim_id,
        "epoch": principal.epoch,
        "method": method.upper(),
        "path": path,
        "query": query,
        "timestamp": int(time.time()) if timestamp is None else int(timestamp),
    }
    payload_bytes = json.dumps(
        claims, sort_keys=True, separators=(",", ":"), ensure_ascii=False
    ).encode("utf-8")
    payload_b64 = base64.urlsafe_b64encode(payload_bytes).decode("ascii").rstrip("=")
    signature = signer.sign(payload_bytes)
    if not signature.startswith("ed25519:"):
        raise ValueError("AigWorker authentication requires an Ed25519 signature")
    return f"AigWorker {payload_b64}.{signature}"


class LocalAppTransport:
    """In-process transport calling the public `aigineering.app` operations directly."""

    def __init__(
        self,
        store: Any,
        *,
        claim_next: Callable[..., Any] | None = None,
        genesis: GenesisManifest | None = None,
        collaboration: Any = None,
    ) -> None:
        self._store = store
        self._claim_next = claim_next
        self._genesis = genesis
        self._collaboration = collaboration

    @property
    def domain_id(self) -> str | None:
        return self._genesis.id if self._genesis is not None else None

    def claim_package(self, candidate: CandidateProposal) -> AppResult:
        claim_next = self._claim_next
        if claim_next is None:
            from aigineering.runtime import claim_next_package

            claim_next = claim_next_package
        try:
            return app_claim_package(
                self._store,
                candidate,
                claim_next=claim_next,
                collaboration=self._collaboration,
                genesis=self._genesis,
            )
        except Exception:
            return _unknown_result(candidate.id, "Claim request result is unknown")

    def renew_claim(self, claim_id: str, candidate: CandidateProposal) -> AppResult:
        try:
            return app_renew_claim(
                self._store,
                candidate,
                claim_id=claim_id,
                collaboration=self._collaboration,
                genesis=self._genesis,
            )
        except Exception:
            return _unknown_result(candidate.id, "Renewal request result is unknown")

    def submit_candidate(self, candidate: CandidateProposal) -> AppResult:
        try:
            return app_submit_candidate(
                self._store,
                candidate,
                collaboration=self._collaboration,
                genesis=self._genesis,
            )
        except Exception:
            return _unknown_result(candidate.id, "Submission result is unknown")

    def reconcile_candidate(
        self,
        candidate_id: str,
        *,
        principal: WorkerPrincipal | None = None,
        signer: Signer | None = None,
    ) -> AppResult:
        del signer
        if principal is None:
            return AppResult(
                Outcome.AUTH_REJECTED,
                error_code="unauthenticated",
                reason="Worker principal is required for reconciliation",
            )
        try:
            return app_reconcile_candidate(self._store, candidate_id, principal)
        except Exception:
            return _unknown_result(candidate_id, "Reconciliation result is unknown")


class HttpTransport:
    """Synchronous HTTP transport following the frozen WP-1 §3.2/§3.3 contract."""

    def __init__(
        self,
        base_url: str,
        *,
        client: Any = None,
        headers: Mapping[str, str] | None = None,
        signer: Signer | None = None,
        timeout: float = 30.0,
    ) -> None:
        if not isinstance(base_url, str) or not base_url.strip():
            raise ValueError("base_url must be a non-empty URL")
        normalized = base_url.strip().rstrip("/")
        if not normalized.startswith(("http://", "https://")):
            raise ValueError("base_url must use http:// or https://")
        if (
            isinstance(timeout, bool)
            or not isinstance(timeout, (int, float))
            or timeout <= 0
        ):
            raise ValueError("timeout must be a positive number")
        if signer is not None and (
            not isinstance(signer, Signer)
            or signer.kind != "ed25519"
            or not signer.signer_id
        ):
            raise ValueError("signer must be an Ed25519 Signer")
        self._base_url = normalized
        self._client = client
        self._headers = {str(key): str(value) for key, value in (headers or {}).items()}
        self._signer = signer
        self._timeout = float(timeout)

    def claim_package(self, candidate: CandidateProposal) -> AppResult:
        return self._request(
            "POST",
            "/worker/claims",
            payload=candidate_proposal_to_dict(candidate),
            candidate_id=candidate.id,
        )

    def renew_claim(self, claim_id: str, candidate: CandidateProposal) -> AppResult:
        quoted = quote(claim_id, safe="")
        return self._request(
            "POST",
            f"/worker/claims/{quoted}/renew",
            payload=candidate_proposal_to_dict(candidate),
            candidate_id=candidate.id,
        )

    def submit_candidate(self, candidate: CandidateProposal) -> AppResult:
        return self._request(
            "POST",
            "/worker/submissions",
            payload=candidate_proposal_to_dict(candidate),
            candidate_id=candidate.id,
        )

    def reconcile_candidate(
        self,
        candidate_id: str,
        *,
        principal: WorkerPrincipal | None = None,
        signer: Signer | None = None,
    ) -> AppResult:
        quoted = quote(candidate_id, safe="")
        request_path = f"/candidates/{quoted}"
        extra_headers: dict[str, str] | None = None
        active_signer = signer if signer is not None else self._signer
        if principal is not None and active_signer is not None:
            base_path = urlparse(self._base_url).path.rstrip("/")
            # Starlette/FastAPI verifies against the percent-decoded request.url.path.
            signed_path = f"{base_path}/candidates/{candidate_id}"
            try:
                auth_header = build_worker_auth_header(
                    principal,
                    active_signer,
                    method="GET",
                    path=signed_path,
                    query="",
                )
            except ValueError as exc:
                return AppResult(
                    Outcome.AUTH_REJECTED,
                    error_code="unauthenticated",
                    reason=str(exc),
                    identifiers={"candidate_id": candidate_id},
                )
            extra_headers = {"Authorization": auth_header}
        return self._request(
            "GET",
            request_path,
            candidate_id=candidate_id,
            extra_headers=extra_headers,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        payload: Mapping[str, Any] | None = None,
        candidate_id: str | None = None,
        extra_headers: Mapping[str, str] | None = None,
    ) -> AppResult:
        url = f"{self._base_url}{path}"
        headers = {"Accept": "application/json", **self._headers}
        if extra_headers:
            override_keys = {key.lower() for key in extra_headers}
            headers = {
                key: value
                for key, value in headers.items()
                if key.lower() not in override_keys
            }
            headers.update(extra_headers)
        if payload is not None:
            headers["Content-Type"] = "application/json"
        try:
            status_code, body_text = self._send(
                method, url, headers=headers, payload=payload
            )
        except Exception:
            return _unknown_result(candidate_id, "HTTP transport result is unknown")
        return classify_http_response(status_code, body_text, candidate_id=candidate_id)

    def _send(
        self,
        method: str,
        url: str,
        *,
        headers: Mapping[str, str],
        payload: Mapping[str, Any] | None,
    ) -> tuple[int, str]:
        if self._client is not None:
            kwargs: dict[str, Any] = {
                "headers": dict(headers),
                "timeout": self._timeout,
            }
            if payload is not None:
                kwargs["json"] = dict(payload)
            response = self._client.request(method, url, **kwargs)
            return int(response.status_code), response.text
        data = (
            json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")
            if payload is not None
            else None
        )
        request = Request(url, data=data, headers=dict(headers), method=method)
        try:
            with urlopen(request, timeout=self._timeout) as response:
                return int(response.status), response.read().decode(
                    "utf-8", errors="replace"
                )
        except HTTPError as exc:
            try:
                text = exc.read().decode("utf-8", errors="replace")
            finally:
                exc.close()
            return int(exc.code), text
        except URLError:
            raise


def classify_http_response(
    status_code: int,
    body_text: str,
    *,
    candidate_id: str | None = None,
) -> AppResult:
    """Classify an HTTP status/body strictly per WP-1 §3.3 without leaking revision."""
    body: Any = None
    if body_text and body_text.strip():
        try:
            body = json.loads(body_text)
        except (TypeError, ValueError):
            body = None

    if isinstance(body, Mapping) and body.get("outcome") in _OUTCOME_VALUES:
        return _from_envelope(status_code, body, candidate_id=candidate_id)

    identifiers = {"candidate_id": candidate_id} if candidate_id else {}
    reason = _extract_reason(body)
    if status_code in (401, 403):
        return AppResult(
            Outcome.AUTH_REJECTED,
            error_code="unauthenticated" if status_code == 401 else "forbidden",
            reason=reason or "Authentication or authorization rejected",
            identifiers=identifiers,
        )
    if status_code in (409, 422):
        return AppResult(
            Outcome.BUSINESS_FAILURE,
            error_code="business_failure",
            reason=reason or "Request rejected",
            identifiers=identifiers,
        )
    if 500 <= status_code <= 599:
        return _unknown_result(
            candidate_id, reason or "Server error; result is unknown"
        )
    return AppResult(
        Outcome.UNKNOWN_ERROR,
        error_code="invalid_response"
        if 200 <= status_code < 300
        else f"http_error_{status_code}",
        message=reason or f"Unexpected HTTP response status {status_code}",
        identifiers=identifiers,
    )


def _from_envelope(
    status_code: int,
    body: Mapping[str, Any],
    *,
    candidate_id: str | None,
) -> AppResult:
    outcome = Outcome(str(body["outcome"]))
    if outcome is Outcome.COMMITTED and not (200 <= status_code < 300):
        return _unknown_result(
            candidate_id,
            f"Inconsistent HTTP status {status_code} for committed outcome",
        )
    raw_code = body.get("error_code") or body.get("code")
    error_code = str(raw_code) if isinstance(raw_code, str) and raw_code else None
    if outcome is Outcome.COMMITTED and error_code == "committed":
        error_code = None

    reason = body.get("reason")
    reason_str = str(reason) if isinstance(reason, str) and reason else None
    message = body.get("message")
    message_str = str(message) if isinstance(message, str) and message else None

    identifiers = _extract_identifiers(body, candidate_id=candidate_id, outcome=outcome)
    data = body.get("data")
    if isinstance(data, Mapping):
        data = {k: v for k, v in data.items() if k != "revision"}
    if outcome is Outcome.PENDING_RELAY:
        if data is None:
            meta: dict[str, Any] = {}
        elif isinstance(data, Mapping):
            meta = dict(data)
        else:
            meta = {"value": data}
        for flag in ("facts_retained", "candidate_accepted"):
            if flag in body and flag not in meta:
                meta[flag] = body[flag]
        return AppResult(
            Outcome.PENDING_RELAY,
            data=meta if meta else None,
            error_code=error_code or "redis_sync_pending",
            reason=reason_str or "relay_pending",
            message=message_str,
            identifiers=identifiers,
            relay_pending=True,
        )
    if outcome is Outcome.UNKNOWN_ERROR:
        return AppResult(
            Outcome.UNKNOWN_ERROR,
            data=data,
            error_code=error_code or "result_unknown",
            reason=reason_str,
            message=message_str or "Result is unknown",
            identifiers=identifiers,
        )
    return AppResult(
        outcome,
        data=data,
        error_code=error_code,
        reason=reason_str,
        message=message_str,
        identifiers=identifiers,
    )


def _extract_identifiers(
    body: Mapping[str, Any],
    *,
    candidate_id: str | None,
    outcome: Outcome,
) -> dict[str, Any]:
    identifiers: dict[str, Any] = {}
    raw_ids = body.get("identifiers")
    if isinstance(raw_ids, Mapping):
        for key, value in raw_ids.items():
            if key != "revision":
                identifiers[str(key)] = value
    for key in _ID_KEYS:
        if key in body and key not in identifiers and body[key] is not None:
            identifiers[key] = body[key]
    if (
        candidate_id
        and "candidate_id" not in identifiers
        and outcome in (Outcome.PENDING_RELAY, Outcome.UNKNOWN_ERROR)
    ):
        identifiers["candidate_id"] = candidate_id
    return identifiers


def _extract_reason(body: Any) -> str | None:
    if isinstance(body, Mapping):
        for key in ("reason", "detail", "message", "error"):
            value = body.get(key)
            if isinstance(value, str) and value:
                return value
    return None


def _unknown_result(candidate_id: str | None, message: str) -> AppResult:
    identifiers = {"candidate_id": candidate_id} if candidate_id else {}
    return AppResult(
        Outcome.UNKNOWN_ERROR,
        error_code="result_unknown",
        message=message,
        identifiers=identifiers,
    )

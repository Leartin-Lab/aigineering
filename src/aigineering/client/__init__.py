"""Minimal synchronous WorkerClient SDK with local and HTTP transports."""

from aigineering.app.results import AppResult, Outcome
from aigineering.client.lease import ClaimLeaseKeeper
from aigineering.client.transport import (
    HttpTransport,
    LocalAppTransport,
    WorkerTransport,
    build_worker_auth_header,
    classify_http_response,
)
from aigineering.client.worker_client import (
    ClaimHandle,
    WorkerBusinessFailure,
    WorkerClient,
)

__all__ = [
    "AppResult",
    "ClaimHandle",
    "ClaimLeaseKeeper",
    "HttpTransport",
    "LocalAppTransport",
    "Outcome",
    "WorkerBusinessFailure",
    "WorkerClient",
    "WorkerTransport",
    "build_worker_auth_header",
    "classify_http_response",
]

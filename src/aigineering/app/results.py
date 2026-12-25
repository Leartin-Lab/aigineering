"""Stable result envelope shared by application operations and adapters."""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import StrEnum
from types import MappingProxyType
from collections.abc import Mapping
from typing import Any


class Outcome(StrEnum):
    """The five non-interchangeable application outcomes."""

    COMMITTED = "committed"
    PENDING_RELAY = "pending_relay"
    BUSINESS_FAILURE = "business_failure"
    AUTH_REJECTED = "auth_rejected"
    UNKNOWN_ERROR = "unknown_error"


@dataclass(frozen=True, slots=True)
class AppResult:
    """A structured result; optional fields are omitted when not applicable."""

    outcome: Outcome
    data: Any = None
    error_code: str | None = None
    reason: str | None = None
    message: str | None = None
    revision: int | None = None
    identifiers: Mapping[str, Any] = field(default_factory=dict)
    relay_pending: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "identifiers", MappingProxyType(dict(self.identifiers))
        )
        if self.outcome is Outcome.PENDING_RELAY and not self.relay_pending:
            object.__setattr__(self, "relay_pending", True)
        if self.outcome is not Outcome.PENDING_RELAY and self.relay_pending:
            raise ValueError("relay_pending is only valid for pending_relay")
        if self.outcome is Outcome.UNKNOWN_ERROR and not self.error_code:
            raise ValueError("unknown_error requires an error_code")

    @property
    def ok(self) -> bool:
        return self.outcome is Outcome.COMMITTED

    def as_dict(self, *, include_revision: bool = True) -> dict[str, Any]:
        """Serialize the envelope, allowing adapters to suppress global position."""
        result: dict[str, Any] = {"ok": self.ok, "outcome": self.outcome.value}
        if self.data is not None:
            result["data"] = self.data
        if self.error_code is not None:
            result["error_code"] = self.error_code
        if self.reason is not None:
            result["reason"] = self.reason
        if self.message is not None:
            result["message"] = self.message
        if include_revision and self.revision is not None:
            result["revision"] = self.revision
        if self.identifiers:
            result["identifiers"] = dict(self.identifiers)
        if self.relay_pending:
            result["relay_pending"] = True
        return result

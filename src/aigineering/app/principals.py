"""Trusted identity context supplied by an authenticated application adapter."""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class OperatorPrincipal:
    """An Operator identity already authenticated by its transport adapter."""

    domain_id: str

    def __post_init__(self) -> None:
        if not self.domain_id:
            raise ValueError("Operator principal domain_id must not be empty")


@dataclass(frozen=True, slots=True)
class WorkerPrincipal:
    """A Worker identity and claim binding already authenticated by its adapter."""

    domain_id: str
    worker_id: str
    actor_id: str
    key_id: str
    contract_id: str
    claim_id: str
    epoch: int

    def __post_init__(self) -> None:
        for name in (
            "domain_id",
            "worker_id",
            "actor_id",
            "key_id",
            "contract_id",
            "claim_id",
        ):
            if not getattr(self, name):
                raise ValueError(f"Worker principal {name} must not be empty")
        if type(self.epoch) is not int or self.epoch < 1:
            raise ValueError("Worker principal epoch must be a positive integer")

"""Minimal synchronous WorkerClient example (explicit signer, dual transport)."""

from aigineering.client import WorkerClient
from aigineering.protocol.candidate import ActorKey
from aigineering.protocol.signing import Signer


def run_worker(transport, signer: Signer, actor_key: ActorKey, domain_id: str):
    client = WorkerClient(
        transport,
        signer,
        actor_key.actor_id,
        domain_id=domain_id,
        actor_key=actor_key,
    )
    return client.run_once(
        lambda claim: {name: "done" for name in claim.contract.outputs}
    )

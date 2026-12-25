"""Public application operations for local and remote adapters."""

from aigineering.app.results import AppResult, Outcome
from aigineering.app.operations import cancel_task, publish_candidate

__all__ = ["AppResult", "Outcome", "cancel_task", "publish_candidate"]

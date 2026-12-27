"""
Persistence Package

FinAgent's domain repository over the shared ``accelerator_common`` Cosmos store.
"""

from .finagent_state_repository import FinAgentStateRepository

__all__ = ["FinAgentStateRepository"]

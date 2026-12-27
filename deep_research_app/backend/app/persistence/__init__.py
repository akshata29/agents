"""Persistence package for the Deep Research application (shared accelerator Cosmos store)."""

from .research_repository import PersistenceUnavailableError, ResearchRepository

__all__ = ["PersistenceUnavailableError", "ResearchRepository"]

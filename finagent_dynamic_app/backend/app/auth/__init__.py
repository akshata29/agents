"""Authentication module for user identity management."""

from .ownership import get_authenticated_user_details

__all__ = ["get_authenticated_user_details"]

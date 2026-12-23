"""Exception hierarchy for the PyFskElec client."""

from __future__ import annotations


class ArmMEError(Exception):
    """Base exception for PyFskElec client failures."""


class ArmMEAuthError(ArmMEError):
    """Raised when credentials are rejected or authentication is required."""


class ArmMERequestError(ArmMEError):
    """Raised when an API request fails or returns an invalid response."""

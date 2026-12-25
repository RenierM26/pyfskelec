"""Exception hierarchy for the PyFskElec client."""

from __future__ import annotations


class ArmMEError(Exception):
    """Base exception for PyFskElec client failures."""


class ArmMEAuthError(ArmMEError):
    """Raised when credentials are rejected or authentication is required."""


class ArmMERequestError(ArmMEError):
    """Raised when an API request fails or returns an invalid response."""


class PanelOpenNotSentError(ArmMERequestError):
    """Open could not connect. A later read is safe; never queue a command."""


class PanelSessionError(ArmMERequestError):
    """An uncertain open or close prevents further transactions for this device."""


class CommandRejectedError(ArmMERequestError):
    """The device does not support the requested operation or explicitly rejected it."""


class PanelOpenRejectedError(CommandRejectedError):
    """Open was explicitly refused before a panel session or command began."""


class CommandUnconfirmedError(ArmMERequestError):
    """The requested outcome was not confirmed. Do not automatically repeat the write."""

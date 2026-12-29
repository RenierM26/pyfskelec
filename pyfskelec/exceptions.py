"""Exception hierarchy for the PyFskElec client."""

from __future__ import annotations

from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:
    from .models import PartitionStatus


class ArmMEError(Exception):
    """Base exception for PyFskElec client failures."""


class ArmMEAuthError(ArmMEError):
    """Raised when credentials are rejected or authentication is required."""


class ArmMERefreshError(ArmMEAuthError):
    """Renewal needs a new login; this does not mean the password was refused."""

    def __init__(self, reason: Literal["missing", "expired", "rejected"]) -> None:
        """Distinguish a local guard from a server refusal without response data."""
        self.reason = reason
        super().__init__(
            {
                "missing": "No refresh token available",
                "expired": "Refresh token expired or too close to expiry",
                "rejected": "Refresh token rejected (invalid_grant)",
            }[reason]
        )


class ArmMERequestError(ArmMEError):
    """Raised when an API request fails or returns an invalid response."""


class PanelIdentityError(ArmMERequestError):
    """The requested device and the provider's metadata disagree."""


class PanelOpenNotSentError(ArmMERequestError):
    """Open was not sent. A later read is safe; never queue a command."""


class PanelSessionError(ArmMERequestError):
    """An uncertain open or close prevents further transactions for this device."""


class CommandRejectedError(ArmMERequestError):
    """The device does not support the requested operation or explicitly rejected it."""


class PartitionStateRejectedError(CommandRejectedError):
    """A pre-write state check refused the operation. No command was sent."""

    def __init__(self, message: str, status: PartitionStatus) -> None:
        """Keep the pre-write observation separate from the public error text."""
        super().__init__(message)
        self.status = status


class PanelOpenRejectedError(CommandRejectedError):
    """Open was explicitly refused before a panel session or command began."""


class CommandUnconfirmedError(ArmMERequestError):
    """The requested outcome was not confirmed. Do not automatically repeat the write."""

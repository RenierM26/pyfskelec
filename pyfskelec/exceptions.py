"""Exception hierarchy for the PyFskElec client."""

from __future__ import annotations

from enum import StrEnum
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


class MqttFailureReason(StrEnum):
    """Stable, redacted MQTT failure categories, independent of message text."""

    CLIENT_SETUP = "client_setup"
    CONNECTION_FAILED = "connection_failed"
    CONNECTION_REFUSED = "connection_refused"
    SUBSCRIPTION_FAILED = "subscription_failed"
    SUBSCRIPTION_REFUSED = "subscription_refused"
    REQUEST_FAILED = "request_failed"
    INITIAL_TIMEOUT = "initial_timeout"
    EARLY_DISCONNECT = "early_disconnect"
    INVALID_PACKET = "invalid_packet"
    INVALID_RESPONSE = "invalid_response"
    INVALID_STATE = "invalid_state"
    UNEXPECTED_STATE = "unexpected_state"
    PANEL_REFUSED_OR_CLOSED = "panel_refused_or_closed"
    RENEWAL_TIMEOUT = "renewal_timeout"
    PROGRESS_CALLBACK = "progress_callback"
    DIAGNOSTIC_CALLBACK = "diagnostic_callback"
    SUBSCRIPTION_CALLBACK = "subscription_callback"


_MQTT_MESSAGES = {
    MqttFailureReason.CLIENT_SETUP: "Could not configure the MQTT client",
    MqttFailureReason.CONNECTION_FAILED: "MQTT broker connection failed",
    MqttFailureReason.CONNECTION_REFUSED: "MQTT broker rejected the connection",
    MqttFailureReason.SUBSCRIPTION_FAILED: "MQTT subscription could not be requested",
    MqttFailureReason.SUBSCRIPTION_REFUSED: "MQTT broker did not accept all requested topics",
    MqttFailureReason.REQUEST_FAILED: "Could not send MQTT status request",
    MqttFailureReason.INITIAL_TIMEOUT: "Timed out waiting for the initial MQTT panel state",
    MqttFailureReason.EARLY_DISCONNECT: "MQTT disconnected before the initial panel state",
    MqttFailureReason.INVALID_PACKET: "Invalid MQTT packet",
    MqttFailureReason.INVALID_RESPONSE: "Invalid MQTT panel connection response",
    MqttFailureReason.INVALID_STATE: "Invalid MQTT panel state",
    MqttFailureReason.UNEXPECTED_STATE: "Unexpected MQTT panel state",
    MqttFailureReason.PANEL_REFUSED_OR_CLOSED: "MQTT panel connection refused or closed",
    MqttFailureReason.RENEWAL_TIMEOUT: "Timed out renewing the MQTT panel connection",
    MqttFailureReason.PROGRESS_CALLBACK: "MQTT progress callback failed",
    MqttFailureReason.DIAGNOSTIC_CALLBACK: "MQTT diagnostic callback failed",
    MqttFailureReason.SUBSCRIPTION_CALLBACK: "MQTT subscription callback failed",
}


class MqttRequestError(ArmMERequestError):
    """MQTT watcher failure with a safe category and legacy text."""

    def __init__(self, failure_reason: MqttFailureReason) -> None:
        """Never use untrusted broker, packet or callback text as an error."""
        if not isinstance(failure_reason, MqttFailureReason):
            raise ValueError("Expected an MQTT failure reason")
        self.failure_reason = failure_reason
        super().__init__(_MQTT_MESSAGES[failure_reason])


class MqttRefusalReason(StrEnum):
    """Safe, stable reasons for a refused MQTT connection, not an HTTPS login."""

    UNSUPPORTED_PROTOCOL = "unsupported_protocol"
    INVALID_CLIENT_ID = "invalid_client_id"
    SERVER_UNAVAILABLE = "server_unavailable"
    BAD_CREDENTIALS = "bad_credentials"
    NOT_AUTHORIZED = "not_authorized"
    UNKNOWN = "unknown"


_CONNACK_REFUSALS = {
    1: MqttRefusalReason.UNSUPPORTED_PROTOCOL,
    2: MqttRefusalReason.INVALID_CLIENT_ID,
    3: MqttRefusalReason.SERVER_UNAVAILABLE,
    4: MqttRefusalReason.BAD_CREDENTIALS,
    5: MqttRefusalReason.NOT_AUTHORIZED,
}


class MqttConnectionRefusedError(MqttRequestError):
    """A negative MQTT CONNACK. No credentials, client IDs or broker text."""

    def __init__(self, connack_code: int | None) -> None:
        """Keep the legacy message and only known MQTT 3.1.1 return codes."""
        super().__init__(MqttFailureReason.CONNECTION_REFUSED)
        if type(connack_code) is int and connack_code in _CONNACK_REFUSALS:
            self.connack_code: int | None = connack_code
            self.reason = _CONNACK_REFUSALS[connack_code]
        else:
            self.connack_code = None
            self.reason = MqttRefusalReason.UNKNOWN

    @property
    def is_transient(self) -> bool:
        """Only server unavailability signals a temporary refusal; never retry here."""
        return self.reason is MqttRefusalReason.SERVER_UNAVAILABLE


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

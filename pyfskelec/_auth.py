"""Shared HTTPS credential lifecycle. No storage, passwords or network I/O."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC
from email.utils import parsedate_to_datetime
from time import time
from typing import Literal

from .exceptions import ArmMEAuthError, ArmMERefreshError, ArmMERequestError
from .models import TokenBundle, _validate_refresh_token

_ACCESS_MARGIN = 30
_REFRESH_MARGIN = 120
# Keep absolute UTC seconds representable by datetime on all supported Pythons.
_MAX_TIMESTAMP = 253402300799


@dataclass(frozen=True, slots=True)
class RefreshCredential:
    """Secret for caller-owned storage and its UTC Unix deadline, if advertised."""

    refresh_token: str = field(repr=False)
    expires_at: float | None

    def __post_init__(self) -> None:
        _validate_refresh_token(self.refresh_token)
        if self.expires_at is not None and (
            type(self.expires_at) not in (float, int)
            or not 0 <= self.expires_at <= _MAX_TIMESTAMP
        ):
            raise ValueError("Invalid refresh deadline")


@dataclass(frozen=True, slots=True)
class AuthDiagnostics:
    """Successful grants on this client. Times are UTC Unix seconds, never secrets."""

    last_grant_type: Literal["password", "refresh_token"] | None = None
    access_expires_at: float | None = None
    refresh_expires_at: float | None = None
    last_refresh_at: float | None = None
    password_logins: int = 0
    refreshes: int = 0


def _timestamp(value: object) -> float:
    if not isinstance(value, str):
        raise ValueError("Invalid token date")
    parsed = parsedate_to_datetime(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.timestamp()


def _deadlines(bundle: TokenBundle, wall: float) -> tuple[float, float | None]:
    # Server dates are HTTP dates. Never add the lifetime to a later receipt
    # time if the issuer has already started the clock.
    raw = bundle.raw or {}
    try:
        issued = min(wall, _timestamp(raw[".issued"])) if ".issued" in raw else wall
        access = issued + bundle.expires_in
        if ".expires" in raw:
            absolute = _timestamp(raw[".expires"])
            access = min(access, absolute) if "expires_in" in raw else absolute
        refresh = None
        if bundle.refresh_token_expires_in is not None:
            refresh = issued + bundle.refresh_token_expires_in
        if wall < access <= _MAX_TIMESTAMP and (
            refresh is None or 0 <= refresh <= _MAX_TIMESTAMP
        ):
            return access, refresh
    except (ValueError, OverflowError, OSError, IndexError):
        pass
    raise ArmMERequestError("POST /Token returned an invalid token lifetime")


class AccountAuth:
    """Account state shared by the two transports under their own locks."""

    def __init__(self) -> None:
        self._token: TokenBundle | None = None
        self._exp_ts = 0.0
        self._refresh_ts: float | None = None
        self._credential: RefreshCredential | None = None
        self._diagnostics = AuthDiagnostics()

    @property
    def auth_diagnostics(self) -> AuthDiagnostics:
        """Return a secret-free snapshot without making an HTTP request."""
        return self._diagnostics

    def export_refresh_credential(self) -> RefreshCredential | None:
        """Return the latest secret for protected storage, not for diagnostics."""
        return self._credential

    def _needs_refresh(self, now: float, *, reserve: float = 0) -> bool:
        access = self._diagnostics.access_expires_at
        if self._token is None or access is None:
            raise ArmMEAuthError("Not authenticated")
        margin = max(_ACCESS_MARGIN, reserve)
        return now + margin >= self._exp_ts or time() + margin >= access

    def _check_renewal(self, now: float, *, reserve: float = 0) -> None:
        # A valid grant can rotate the secret yet leave too little time for
        # the request. Keep that rotation and stop instead of refreshing again.
        if self._needs_refresh(now, reserve=reserve):
            raise ArmMERequestError("Renewed access token expires too soon")

    def _restore(self, credential: RefreshCredential) -> RefreshCredential:
        if not isinstance(credential, RefreshCredential):
            raise TypeError("Expected a RefreshCredential")
        if self._token is not None:
            raise ArmMEAuthError("Restore credentials on a new client")
        return credential

    @contextmanager
    def _refresh_grant(
        self, now: float, saved: RefreshCredential | None = None
    ) -> Iterator[RefreshCredential]:
        credential = saved if saved is not None else self._credential
        if credential is None:
            raise ArmMERefreshError("missing")
        # Also check wall time after a suspend, and monotonic time after
        # clock corrections. A missing lifetime is not evidence of expiry.
        if (
            credential.expires_at is not None
            and time() + _REFRESH_MARGIN >= credential.expires_at
        ) or (
            self._refresh_ts is not None and now + _REFRESH_MARGIN >= self._refresh_ts
        ):
            self._credential = None
            raise ArmMERefreshError("expired")
        try:
            yield credential
        except ArmMEAuthError:
            # Keep the bearer for mandatory panel cleanup. Only a definite
            # rejection, not a network or parsing failure, retires the secret.
            self._credential = None
            raise ArmMERefreshError("rejected") from None

    def _install_token(
        self, bundle: TokenBundle, now: float, previous: RefreshCredential | None
    ) -> TokenBundle:
        wall = time()
        access, refresh = _deadlines(bundle, wall)
        refresh_ts = None
        if previous is not None and (
            not bundle.refresh_token or bundle.refresh_token == previous.refresh_token
        ):
            bundle.refresh_token = previous.refresh_token
            # No rotation: repeated renewals must not reset either deadline.
            if previous.expires_at is not None:
                refresh = (
                    previous.expires_at
                    if refresh is None
                    else min(refresh, previous.expires_at)
                )
            refresh_ts = self._refresh_ts
        credential = None
        if bundle.refresh_token:
            credential = RefreshCredential(bundle.refresh_token, refresh)
            if refresh is not None:
                deadline = now + (refresh - wall)
                refresh_ts = (
                    deadline if refresh_ts is None else min(refresh_ts, deadline)
                )

        stats = self._diagnostics
        renewed = previous is not None
        diagnostics = AuthDiagnostics(
            last_grant_type="refresh_token" if renewed else "password",
            access_expires_at=access,
            refresh_expires_at=refresh if credential is not None else None,
            last_refresh_at=wall if renewed else stats.last_refresh_at,
            password_logins=stats.password_logins + int(not renewed),
            refreshes=stats.refreshes + int(renewed),
        )
        # Commit only after validation. Don't use a caller-mutable response
        # object as the source of credentials on subsequent requests.
        self._token = replace(bundle)
        self._exp_ts = now + (access - wall)
        self._credential = credential
        self._refresh_ts = refresh_ts
        self._diagnostics = diagnostics
        return bundle

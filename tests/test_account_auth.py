"""Exercise account grants, clocks and restarts against a local OAuth endpoint."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Coroutine
from contextlib import ExitStack, asynccontextmanager
from dataclasses import asdict
from email.utils import formatdate
from functools import wraps
import traceback
from types import SimpleNamespace
from typing import Any

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
import requests

from pyfskelec import (
    ArmMEAuthError,
    ArmMEClient,
    ArmMERefreshError,
    ArmMERequestError,
    AuthDiagnostics,
    DeviceSummary,
    RefreshCredential,
    _auth,
    async_client,
    client,
)
from pyfskelec.async_client import AsyncArmMEClient

_START = 1_800_000_000
_PASSWORD = "fixture-password"
_FIRST = {"access_token": "access-one", "refresh_token": "secret-one"}
_DEVICE = DeviceSummary.from_json(
    {"DeviceId": 42, "DeviceTypeId": 7, "IsRest": True, "Enabled": True}
)


def _both[**P](test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    @wraps(test)
    def run(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(test(*args, **kwargs))

    pytest.mark.parametrize("transport", ["async", "sync"])(run)
    return run


class _Account:
    def __init__(self) -> None:
        self.now = _START
        self.calls: list[str] = []
        self.auth: list[str | None] = []
        self.grants: list[dict[str, str]] = []
        self.tokens: list[object] = []
        self.denied = False
        self.new_client: Callable[[], ArmMEClient | AsyncArmMEClient]
        self.sdk: ArmMEClient | AsyncArmMEClient

    async def respond(self, request: web.Request) -> web.Response:
        name = request.path.split("/")[3] if request.path != "/Token" else "Token"
        self.calls.append(name)
        self.auth.append(request.headers.get("Authorization"))
        if name == "Token":
            form = await request.post()
            self.grants.append({key: str(value) for key, value in form.items()})
            reply = self.tokens.pop(0)
            return (
                reply if isinstance(reply, web.Response) else web.json_response(reply)
            )
        if name in ("Open", "Close"):
            return web.json_response({"Succeeded": True})
        if self.denied:
            return web.Response(status=401)
        return web.json_response([])

    async def call(self, method: str, *args: object) -> Any:
        fn = getattr(self.sdk, method)
        if isinstance(self.sdk, ArmMEClient):
            return await asyncio.to_thread(fn, *args)
        return await fn(*args)

    async def login(self, reply: object) -> None:
        self.tokens.append(reply)
        await self.call("login_password", "fixture-account", _PASSWORD)


@asynccontextmanager
async def _server(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> AsyncIterator[_Account]:
    api = _Account()
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", api.respond)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        base = str(server.make_url("/")).rstrip("/")
        monkeypatch.setattr(_auth, "time", lambda: api.now)
        monkeypatch.setattr(async_client, "DEFAULT_BASE_URL", base)
        monkeypatch.setattr(async_client, "DEFAULT_CLIENT_SECRET", "fixture")
        with ExitStack() as stack:

            def make_client() -> ArmMEClient | AsyncArmMEClient:
                if transport == "async":
                    return AsyncArmMEClient(session, timeout=3)
                sync = stack.enter_context(requests.Session())
                sync.trust_env = False
                return ArmMEClient(
                    base, session=sync, client_secret="fixture", timeout=3
                )

            api.new_client = make_client
            api.sdk = make_client()
            yield api


@_both
async def test_restart_and_automatic_rotation(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Persist only the secret and its deadline; do not log in on every read."""
    async with _server(monkeypatch, transport) as api:
        assert api.sdk.auth_diagnostics == AuthDiagnostics()
        await api.login(
            {
                **_FIRST,
                "expires_in": 600,
                ".issued": formatdate(_START - 10, usegmt=True),
                ".expires": formatdate(_START + 300, usegmt=True),
                "refresh_token_expires_in": "7200",
                "Email": "fixture-account",
            }
        )
        saved = api.sdk.export_refresh_credential()
        assert saved == RefreshCredential("secret-one", _START + 7190)
        assert "secret-one" not in repr(saved)
        initial = api.sdk.auth_diagnostics
        assert initial == AuthDiagnostics(
            "password", _START + 300, _START + 7190, None, 1, 0
        )
        api.now += 269
        assert await api.call("list_devices") == []
        assert api.calls == ["Token", "list"]

        api.now += 1
        api.tokens.append(
            {
                "access_token": "access-two",
                "refresh_token": "secret-two",
                "refresh_token_expires_in": 9000,
            }
        )
        await asyncio.gather(api.call("list_devices"), api.call("list_devices"))
        assert api.calls == ["Token", "list", "Token", "list", "list"]
        assert api.auth == [
            None,
            "Bearer access-one",
            None,
            "Bearer access-two",
            "Bearer access-two",
        ]
        rotated = api.sdk.export_refresh_credential()
        assert rotated == RefreshCredential("secret-two", api.now + 9000)
        assert initial.refreshes == 0
        assert api.sdk.auth_diagnostics == AuthDiagnostics(
            "refresh_token", api.now + 3600, api.now + 9000, api.now, 1, 1
        )
        with pytest.raises(ArmMEAuthError, match="new client"):
            await api.call("login_refresh", saved)

        api.now += 90
        api.sdk = api.new_client()
        api.tokens.append(
            {"access_token": "access-three", "refresh_token_expires_in": "9500"}
        )
        result = await api.call("login_refresh", rotated)
        assert result.refresh_token == "secret-two"
        assert result.refresh_token_expires_in == 9500
        assert api.sdk.export_refresh_credential() == rotated
        assert await api.call("list_devices") == []
        assert api.auth[-2:] == [None, "Bearer access-three"]
        assert api.sdk.auth_diagnostics.password_logins == 0
        assert api.sdk.auth_diagnostics.refreshes == 1
        assert [grant["grant_type"] for grant in api.grants] == [
            "password",
            "refresh_token",
            "refresh_token",
        ]
        for form, secret in zip(
            api.grants[1:], ["secret-one", "secret-two"], strict=True
        ):
            assert set(form) == {
                "grant_type",
                "client_id",
                "client_secret",
                "refresh_token",
            }
            assert form["refresh_token"] == secret
        for private in ("secret-", "access-", "fixture"):
            assert private not in repr(asdict(api.sdk.auth_diagnostics))


@_both
@pytest.mark.parametrize("expiry", [None, 0, 1000])
async def test_unusable_refresh_prevents_open(
    monkeypatch: pytest.MonkeyPatch, transport: str, expiry: int | None
) -> None:
    """Do not send stale credentials, panel codes or a second password grant."""
    async with _server(monkeypatch, transport) as api:
        reply: dict[str, object] = {"access_token": "access-one", "expires_in": 910}
        if expiry is not None:
            reply.update(refresh_token="secret-one", refresh_token_expires_in=expiry)
        await api.login(reply)
        api.now += 880
        with pytest.raises(ArmMERefreshError) as caught:
            await api.call("read_snapshot", _DEVICE, "0001")
        assert caught.value.reason == ("missing" if expiry is None else "expired")
        with pytest.raises(ArmMERefreshError):
            await api.call("refresh")
        api.now += 200
        with pytest.raises(ArmMERefreshError):
            await api.call("list_devices")
        assert api.calls == ["Token"]


@_both
async def test_restored_expiry_and_unchanged_credential(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Honor the inclusive two-minute guard and never slide a reused deadline."""
    async with _server(monkeypatch, transport) as api:
        for offset in (-1, 120):
            saved = RefreshCredential("saved", api.now + offset)
            with pytest.raises(ArmMERefreshError):
                await api.call("login_refresh", saved)
        assert not api.calls
        saved = RefreshCredential("saved", api.now + 121)
        api.tokens.append(
            {
                "access_token": "next",
                "refresh_token": "saved",
                "refresh_token_expires_in": 5000,
            }
        )
        await api.call("login_refresh", saved)
        assert api.sdk.export_refresh_credential() == saved
        api.now += 1
        api.denied = True
        with pytest.raises(ArmMERefreshError):
            await api.call("list_devices")
        assert api.calls == ["Token", "list"]


@_both
async def test_rejected_refresh_during_read_still_closes(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """An invalid grant is not a password refusal or a reason to replay Open."""
    async with _server(monkeypatch, transport) as api:
        await api.login(_FIRST)
        assert api.sdk.auth_diagnostics.refresh_expires_at is None
        api.denied = True
        refusal = {"error": "invalid_grant", "error_description": "secret-one"}
        api.tokens.append(web.json_response(refusal, status=400))
        with pytest.raises(ArmMERefreshError) as caught:
            await api.call("read_snapshot", _DEVICE, "0001")
        assert caught.value.reason == "rejected"
        assert "secret-one" not in "".join(traceback.format_exception(caught.value))
        assert api.calls == ["Token", "Open", "PartitionStatusAll", "Token", "Close"]
        assert api.auth[-1] == "Bearer access-one"
        assert api.sdk.export_refresh_credential() is None
        with pytest.raises(ArmMERefreshError):
            await api.call("refresh")
        assert api.sdk.auth_diagnostics.refreshes == 0
        assert len(api.grants) == 2
        with pytest.raises(ArmMEAuthError) as login:
            await api.login(web.json_response(refusal, status=400))
        assert not isinstance(login.value, ArmMERefreshError)


@_both
@pytest.mark.parametrize("status", [307, 429, 503])
async def test_request_failure_does_not_lose_grant(
    monkeypatch: pytest.MonkeyPatch, transport: str, status: int
) -> None:
    """Do not follow redirects or classify service errors as bad credentials."""
    async with _server(monkeypatch, transport) as api:
        await api.login(_FIRST)
        api.tokens.append(
            web.json_response(
                {"error": "invalid_grant"},
                status=status,
                headers={"Location": "/Token"},
            )
        )
        with pytest.raises(ArmMERequestError):
            await api.call("refresh")
        assert api.sdk.export_refresh_credential() == RefreshCredential(
            "secret-one", None
        )
        assert api.calls == ["Token", "Token"]
        api.tokens.append({"access_token": "second"})
        await api.call("refresh")
        assert api.sdk.auth_diagnostics.refreshes == 1
        assert api.auth == [None] * 3


@_both
@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("refresh_token_expires_in", True),
        ("refresh_token_expires_in", -1),
        ("refresh_token_expires_in", "secret-one"),
        ("refresh_token_expires_in", 10**15),
        ("refresh_token_expires_in", None),
        (".issued", "secret-one"),
        (".expires", []),
        (".expires", formatdate(_START, usegmt=True)),
    ],
)
async def test_invalid_expiry_is_atomic(
    monkeypatch: pytest.MonkeyPatch, transport: str, field: str, value: object
) -> None:
    """Bad metadata cannot overwrite a usable grant or leak the response."""
    async with _server(monkeypatch, transport) as api:
        await api.login(_FIRST)
        initial = api.sdk.auth_diagnostics
        api.tokens.append(
            {"access_token": "second", "refresh_token": "secret-two", field: value}
        )
        with pytest.raises(ArmMERequestError) as caught:
            await api.call("refresh")
        assert "secret-one" not in "".join(traceback.format_exception(caught.value))
        assert api.sdk.auth_diagnostics == initial
        assert api.sdk.export_refresh_credential() == RefreshCredential(
            "secret-one", None
        )
        assert await api.call("list_devices") == []
        assert api.auth[-1] == "Bearer access-one"


@pytest.mark.parametrize("deadline", [float("inf"), float("nan"), -1, True, 10**15])
def test_invalid_saved_deadline(deadline: float) -> None:
    """Do not silently replace a malformed date with an unbounded lifetime."""
    with pytest.raises(ValueError, match="deadline"):
        RefreshCredential("saved", deadline)


def test_invalid_saved_secret() -> None:
    """Do not post blank credentials."""
    with pytest.raises(ValueError, match="credential"):
        RefreshCredential("  ", None)


@_both
async def test_unauthorized_token_response(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Only invalid_grant can invalidate a saved credential on HTTP 401."""
    async with _server(monkeypatch, transport) as api:
        await api.login(_FIRST)
        api.tokens.extend(
            [
                web.json_response({"error": "invalid_client"}, status=401),
                web.json_response({"error": "invalid_grant"}, status=401),
            ]
        )
        with pytest.raises(ArmMERequestError):
            await api.call("refresh")
        assert api.sdk.export_refresh_credential() == RefreshCredential(
            "secret-one", None
        )
        with pytest.raises(ArmMERefreshError) as caught:
            await api.call("refresh")
        assert caught.value.reason == "rejected"
        assert api.sdk.export_refresh_credential() is None


@_both
async def test_wall_clock_rollback(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """An earlier wall clock cannot extend the running client's grant."""
    async with _server(monkeypatch, transport) as api:
        ticks = 0
        monkeypatch.setattr(client, "time", SimpleNamespace(monotonic=lambda: ticks))
        monkeypatch.setattr(async_client, "monotonic", lambda: ticks)
        await api.login({**_FIRST, "expires_in": "90", "refresh_token_expires_in": 300})
        ticks += 60
        api.now -= 90
        api.tokens.append({"access_token": "second"})
        await api.call("list_devices")
        assert api.sdk.export_refresh_credential() == RefreshCredential(
            "secret-one", _START + 300
        )
        ticks += 120
        with pytest.raises(ArmMERefreshError) as caught:
            await api.call("refresh")
        assert caught.value.reason == "expired"
        assert api.calls == ["Token", "Token", "list"]


@_both
async def test_rotated_token_after_failed_read(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """Keep a rotation even when the triggering operation itself fails."""
    async with _server(monkeypatch, transport) as api:
        await api.login({**_FIRST, "refresh_token_expires_in": 600})
        api.denied = True
        api.tokens.append({"access_token": "second", "refresh_token": "secret-two"})
        with pytest.raises((ArmMERequestError, ArmMEAuthError)):
            await api.call("list_devices")
        assert api.sdk.export_refresh_credential() == RefreshCredential(
            "secret-two", None
        )
        assert api.calls == ["Token", "list", "Token", "list"]
        assert api.sdk.auth_diagnostics.refreshes == 1
        await api.login({"access_token": "another"})
        assert api.sdk.export_refresh_credential() is None
        assert api.sdk.auth_diagnostics.last_refresh_at == _START
        assert api.sdk.auth_diagnostics.password_logins == 2


@_both
@pytest.mark.parametrize("retry", [False, True])
async def test_renewal_inside_access_margin(
    monkeypatch: pytest.MonkeyPatch, transport: str, *, retry: bool
) -> None:
    """Keep rotations, but never loop or use a near-expired token for Open or a retry."""
    async with _server(monkeypatch, transport) as api:
        await api.login(_FIRST)
        api.tokens.append(
            {"access_token": "second", "expires_in": 30, "refresh_token": "secret-two"}
        )
        if retry:
            api.denied = True
            with pytest.raises(ArmMERequestError, match="expires too soon"):
                await api.call("list_devices")
            assert api.calls == ["Token", "list", "Token"]
        else:
            api.now += 3600
            with pytest.raises(ArmMERequestError, match="expires too soon"):
                await api.call("read_snapshot", _DEVICE, "0001")
            assert api.calls == ["Token", "Token"]
        assert api.sdk.export_refresh_credential() == RefreshCredential(
            "secret-two", None
        )
        assert api.sdk.auth_diagnostics.refreshes == 1


@_both
async def test_bad_restore_does_not_use_current_credentials(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """A missing record must not silently renew the current session."""
    async with _server(monkeypatch, transport) as api:
        await api.login(_FIRST)
        with pytest.raises(TypeError, match="RefreshCredential"):
            await api.call("login_refresh", None)
        assert api.calls == ["Token"]


@_both
async def test_absolute_expiry_only(
    monkeypatch: pytest.MonkeyPatch, transport: str
) -> None:
    """An absolute access deadline works without an expires_in value."""
    async with _server(monkeypatch, transport) as api:
        await api.login({**_FIRST, ".expires": formatdate(_START + 7500, usegmt=True)})
        api.now += 3600
        assert await api.call("list_devices") == []
        assert api.sdk.auth_diagnostics.access_expires_at == _START + 7500
        assert api.calls == ["Token", "list"]


@_both
@pytest.mark.parametrize("payload", [{}, {"Message": "fixture-password"}, None])
async def test_unauthorized_without_oauth_error(
    monkeypatch: pytest.MonkeyPatch, transport: str, payload: object
) -> None:
    """A bare 401 still signals rejected login; it cannot revoke a refresh token."""
    async with _server(monkeypatch, transport) as api:

        def refused() -> web.Response:
            return (
                web.json_response(payload, status=401)
                if payload is not None
                else web.Response(status=401)
            )

        with pytest.raises(ArmMEAuthError) as caught:
            await api.login(refused())
        assert not isinstance(caught.value, ArmMERefreshError)
        assert "fixture-password" not in "".join(
            traceback.format_exception(caught.value)
        )
        await api.login(_FIRST)
        api.tokens.append(refused())
        with pytest.raises(ArmMERequestError):
            await api.call("refresh")
        assert api.sdk.export_refresh_credential() == RefreshCredential(
            "secret-one", None
        )

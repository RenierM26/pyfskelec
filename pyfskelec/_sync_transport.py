"""Single-attempt requests transport and redacted HTTP response handling."""

from __future__ import annotations

import json
from typing import Any

import requests

from ._protocol import _OPEN_CONNECTION, _panel_endpoint
from .exceptions import ArmMERequestError, PanelOpenNotSentError


def send(
    session: requests.Session,
    method: str,
    path: str,
    url: str,
    timeout: float,
    kwargs: dict[str, Any],
) -> requests.Response:
    """Send once and strip private panel paths from transport errors."""
    try:
        return session.request(method, url, timeout=timeout, **kwargs)
    except requests.RequestException as err:
        endpoint = _panel_endpoint(path)
        if endpoint is None:
            raise
        # Requests explicitly guarantees ConnectTimeout is safe to retry.
        # A generic ConnectionError can also mean the reply was lost.
        unsent = (
            method == "POST"
            and path == _OPEN_CONNECTION
            and kwargs.get("allow_redirects") is False
            and isinstance(err, requests.ConnectTimeout)
        )
    if unsent:
        raise PanelOpenNotSentError("Panel Open could not connect")
    # Requests exceptions can contain the original URL. Do not chain them.
    raise ArmMERequestError(f"{method.upper()} {endpoint} -> transport error")


def decode_json(response: requests.Response, path: str) -> Any:
    """Decode a response without exposing a malformed panel payload."""
    try:
        return response.json()
    except (ValueError, RecursionError):
        endpoint = _panel_endpoint(path)
        if endpoint is None:
            raise
    raise ArmMERequestError(f"{endpoint} returned invalid JSON")


def ensure_status(
    response: requests.Response,
    method: str,
    path: str,
) -> None:
    """Ensure the response status is 200; raise on error."""
    if response.status_code == 200:
        return

    status = (
        "409 Conflict" if response.status_code == 409 else str(response.status_code)
    )
    endpoint = _panel_endpoint(path)
    if endpoint is not None:
        # The path and error body may contain private panel details.
        raise ArmMERequestError(f"{method.upper()} {endpoint} -> {status}")

    detail = format_error_detail(response)
    raise ArmMERequestError(f"{method.upper()} {path} -> {status}: {detail}")


def format_error_detail(response: requests.Response) -> str:
    """Extract a human-readable error description from a response."""
    try:
        payload = response.json()
    except ValueError:
        text = response.text.strip()
        return text or "<empty response>"

    if isinstance(payload, dict):
        for key in ("Message", "message", "error_description", "error", "detail"):
            value = payload.get(key)
            if value:
                return str(value)
        return json.dumps(payload, ensure_ascii=False)

    return json.dumps(payload, ensure_ascii=False)

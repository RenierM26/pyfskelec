"""One aiohttp request or a redacted exception; no tokens, retries or ownership."""

from __future__ import annotations

from collections.abc import Callable
import json
import math
from types import SimpleNamespace

from . import _wifi
from ._protocol import _CLOSE_CONNECTION, _OPEN_CONNECTION
from .exceptions import ArmMERequestError, PanelOpenNotSentError

try:
    import aiohttp
except ModuleNotFoundError as error:
    if error.name != "aiohttp":
        raise
    raise ImportError("Install pyfskelec[async] for native HTTPS polling") from None


__all__ = ["aiohttp", "send", "wifi_scan_trace"]


def wifi_scan_trace(on_scan: Callable[[], None]) -> aiohttp.TraceConfig:
    """Observe a dispatched scan on a borrowed session, not just a request for one.

    Install when constructing the session. No URL, credentials or payload
    are passed to the callback. A later timeout does not undo dispatch.
    """

    async def sent(
        _session: aiohttp.ClientSession,
        _context: SimpleNamespace,
        params: aiohttp.TraceRequestHeadersSentParams,
    ) -> None:
        if params.method == "POST" and params.url.path == _wifi.SCAN:
            on_scan()

    trace = aiohttp.TraceConfig()
    trace.on_request_headers_sent.append(sent)
    return trace


class _TransportError(ArmMERequestError):
    """A request failed in transit; delivery of that request is unknown."""


class _TransportTimeout(_TransportError):
    """Distinguish a timeout without retaining the request or response."""


def _transport_error(error: BaseException) -> type[_TransportError]:
    return _TransportTimeout if isinstance(error, TimeoutError) else _TransportError


class _CloseNotSent(ArmMERequestError):
    """A transient failure acquiring a connection, before sending Close."""


async def send(
    session: aiohttp.ClientSession,
    deadline: aiohttp.ClientTimeout,
    base_url: str,
    method: str,
    path: str,
    headers: dict[str, str],
    form: dict[str, str] | None,
    payload: dict[str, object] | None,
) -> tuple[int, object]:
    """Send once; distinguish known connection failures from uncertain delivery."""
    timeout = deadline
    if path in (_OPEN_CONNECTION, _CLOSE_CONNECTION) and timeout.total is not None:
        # A total timeout alone cannot tell us whether a POST was sent.
        # Give pool/socket acquisition a distinct, earlier deadline. Do not
        # let aiohttp round it up to the total timeout on longer requests.
        timeout = aiohttp.ClientTimeout(
            total=timeout.total,
            connect=timeout.total * 0.9,
            ceil_threshold=math.inf,
        )
    received = False
    failure: type[ArmMERequestError] = _TransportError
    try:
        async with session.request(
            method,
            base_url + path,
            headers=headers,
            data=form,
            json=payload,
            allow_redirects=False,
            raise_for_status=False,
            timeout=timeout,
        ) as response:
            received = True
            status = response.status
            if status != 200 and not (form is not None and status in (400, 401)):
                return status, None
            body = await response.read()
    except (aiohttp.ClientConnectorError, aiohttp.ConnectionTimeoutError) as err:
        # Only connector-specific failures before a response are conclusive.
        # Never retry TLS validation errors, HTTP errors or lost replies.
        if not received and method == "POST" and path == _OPEN_CONNECTION:
            failure = PanelOpenNotSentError
        elif (
            not received
            and method == "POST"
            and path == _CLOSE_CONNECTION
            and not isinstance(err, aiohttp.ClientSSLError)
        ):
            failure = _CloseNotSent
        else:
            failure = _transport_error(err)
    except (aiohttp.ClientError, TimeoutError, OSError) as err:
        failure = _transport_error(err)
    except ValueError:
        failure = ArmMERequestError
    else:
        try:
            return status, json.loads(body)
        except (ValueError, RecursionError):
            if status == 401:
                return status, None
        raise ArmMERequestError("Invalid ArmME JSON response")
    # Keep URLs, PINs and response bodies out of the exception chain.
    raise failure("ArmME HTTPS request failed")

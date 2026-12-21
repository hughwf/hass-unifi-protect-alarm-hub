"""Minimal async client for the UniFi Protect public integration API.

Talks to ``/proxy/protect/integration/v1`` with an ``X-API-KEY`` header. No
uiprotect dependency, so it never conflicts with the HA-bundled uiprotect used
by the official integration. The caller supplies an ``aiohttp.ClientSession``
already configured for SSL verification (HA's ``async_get_clientsession``).

Every entry point narrows the world to two exceptions -- ``AlarmHubAuthError``
and ``AlarmHubConnectionError`` -- because the callers act on that distinction:
one starts a reauth flow, the other retries. A raw aiohttp or asyncio exception
escaping here surfaces to the user as "unknown error" with a traceback, so the
mapping has to cover the awkward cases too, and several of them are not
``ClientError`` subclasses.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
from collections.abc import Callable
from typing import Any
from urllib.parse import quote

import aiohttp

from .models import AlarmHub, describe_hub_payload

_LOGGER = logging.getLogger(__name__)

# modelKey of an Alarm Hub on the Protect devices WebSocket.
_ALARM_HUB_MODEL_KEY = "linkstation"

# Device feeds, tried in this order. Protect 7.4 added ``/subscribe/updates``,
# which sends device messages for just the model keys asked for (the key is
# spelled ``linkStation`` in the query, ``linkstation`` in the messages). A
# console before 7.4 does not have that path, and the client falls back to the
# all-device feed, which is where those consoles report a hub. 7.3.74 does not
# refuse the upgrade: it accepts the socket, sends one text frame and closes
# with one of the codes below. On 7.4 both feeds connect and neither mentions
# a hub (#5); its changes come from ``_EVENTS_WS_PATH``.
_WS_PATHS = ("/v1/subscribe/updates?modelKeys=linkStation", "/v1/subscribe/devices")
# Close codes that say the console will not serve this path: 4404 where the
# endpoint does not exist (7.3), 4422 and 4500 where it rejects ``modelKeys``.
_WS_CLOSE_REFUSED = frozenset({4404, 4422, 4500})
# A refusal comes at once. The same code from a socket that has been up longer
# than this (seconds) is a console restarting, and must not demote it for good.
_WS_REFUSAL_WINDOW = 5.0
# How long a 4422 or a 4500 is believed (seconds). A console can close a socket
# with one while it is still starting, and only asking again tells that from a
# feed it does not serve. "Not found", as a 404 or a 4404, is believed for good.
_WS_REFUSAL_RETRY = 3600.0

# Where Protect 7.4 reports alarm-hub input changes (#5). Neither device feed
# mentions a hub there any more: a door opening arrives only as an event of
# type ``alarmHubEntryOpened`` (``alarmHubEntryClosed``, ``alarmHubMotion``...)
# that names the hub, captured on 7.4.119.
_EVENTS_WS_PATH = "/v1/subscribe/events"
_ALARM_HUB_EVENT_PREFIX = "alarmHub"
# The events whose ``metadata.pin`` is an input, as captured. Others (a relay
# switching, tamper, battery) may number something else, so they only notify.
_INPUT_EVENT_TYPES = frozenset(
    {"alarmHubEntryOpened", "alarmHubEntryClosed", "alarmHubMotion"}
)

# The console is on the LAN and these endpoints return small JSON documents, so
# a healthy call lands in well under a second. aiohttp's default (total=300) is
# a WAN-scale number and HA's shared session does not override it: a host that
# accepts TCP and then goes quiet would freeze the config-flow dialog for five
# minutes and hang a switch command behind it. Ten seconds is generous for a LAN
# round trip and short enough that a poll fails well inside its own interval.
REQUEST_TIMEOUT = aiohttp.ClientTimeout(total=10, sock_connect=5)

# The upgrade handshake is a normal request and gets the same budget; the socket
# it opens is then meant to live for days, so the deadline is disarmed as soon
# as it is up. Without this the handshake would inherit the session's five
# minutes and the reconnect loop would sit on a dead console for all of it.
WS_CONNECT_TIMEOUT = 10.0

# Seconds between WebSocket pings. aiohttp sends none by default, so a socket
# that died without a close frame (console reboot, NAT idle timeout) leaves the
# reader blocked forever: no exception, no reconnect, and updates silently fall
# back to 30-second polling. Pinging turns that into an error we can act on.
WS_HEARTBEAT = 30.0

# Close codes that mean the console shut the socket down on purpose: 1000, 1001,
# and 0 for a close frame carrying no payload at all.
_GRACEFUL_CLOSE_CODES = frozenset(
    {0, aiohttp.WSCloseCode.OK, aiohttp.WSCloseCode.GOING_AWAY}
)


def alarm_hub_frame(raw: str) -> dict[str, Any] | None:
    """Return a parsed devices-WS text frame iff it is for an alarm hub.

    Frames look like ``{"type": ..., "item": {"modelKey": ..., ...}}``. What
    else ``item`` carries is up to the firmware and this function does not
    care: on the UP-AlarmHub-Kit console that has been captured it is a
    ``lastEvent`` timestamp beside the id and no device state at all, which the
    coordinator reads as a notification rather than a delta. Returns None for
    any other model or for malformed JSON, so the caller can ignore the rest of
    the (chatty, all-device) stream.
    """
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(data, dict):
        return None
    item = data.get("item")
    if not isinstance(item, dict):
        return None
    if item.get("modelKey") != _ALARM_HUB_MODEL_KEY:
        return None
    return data


def alarm_hub_event_frame(raw: str) -> dict[str, Any] | None:
    """Turn an events-WS text frame about an alarm hub into a devices-style frame.

    The result is an ``update`` for the hub, shaped like the frames the devices
    feed used to send, so the coordinator handles both the same way. Where the
    event is new and names the input and its new status (``metadata.pin`` and
    ``metadata.status``, as every captured one does) the frame carries that as
    a delta, which lands at once and cannot lose a short pulse to a slow read;
    where it does not, the frame is a bare notification and the hub is read
    back. Returns None for every other event (cameras send most of them) and
    for malformed JSON.

    The hub's id is ``metadata.deviceId``. ``device`` is the camera's id when
    the input has a camera linked, so it is only the fallback.
    """
    try:
        data = json.loads(raw)
    except (ValueError, TypeError, RecursionError):
        return None
    item = data.get("item") if isinstance(data, dict) else None
    if not isinstance(item, dict) or item.get("modelKey") != "event":
        return None
    event_type = item.get("type")
    if not isinstance(event_type, str) or not event_type.startswith(
        _ALARM_HUB_EVENT_PREFIX
    ):
        return None
    metadata = item.get("metadata")
    hub_id = _metadata_text(metadata, "deviceId") or item.get("device")
    if not isinstance(hub_id, str):
        return None
    frame_item: dict[str, Any] = {"id": hub_id, "modelKey": _ALARM_HUB_MODEL_KEY}
    pin = _pin_number(_metadata_text(metadata, "pin"))
    status = _metadata_text(metadata, "status")
    # Only a new event carries its status as a delta. Every captured one is an
    # ``add``; an ``update`` to an event already seen would re-apply a status
    # the input may have left, so it is a notification and the hub is read.
    is_new = data.get("type") == "add"
    if is_new and event_type in _INPUT_EVENT_TYPES and pin is not None and status:
        frame_item["alarmHub"] = {"input": {str(pin): {"status": status}}}
    return {
        "type": "update",
        "item": frame_item,
        # What the console said, for the event bus: a glass-break or a button
        # press may never show in a read at all.
        "event": {
            "id": item.get("id") if isinstance(item.get("id"), str) else None,
            "new": is_new,
            "type": event_type,
            "hub_id": hub_id,
            # The console's own word for it. An input on the events captured;
            # what it numbers on a relay or a tamper event has not been seen.
            "pin": pin,
            "status": status,
        },
    }


def _pin_number(text: str | None) -> int | None:
    """An event's ``pin`` as a number, or None when it is not plausibly one.

    Bounded before it is converted: ``int`` refuses a long enough run of digits
    with a ValueError, and one frame must not be able to end the subscription.
    """
    if text and text.isascii() and text.isdecimal() and len(text) <= 4:
        return int(text)
    return None


def _metadata_text(metadata: Any, key: str) -> str | None:
    """``metadata[key]["text"]`` of an event when it is a non-empty string."""
    try:
        text = metadata[key]["text"]
    except (KeyError, TypeError, IndexError):
        return None
    return text if isinstance(text, str) and text else None


def frame_model_key(raw: str) -> str | None:
    """The ``modelKey`` a devices-WS text frame names, or None if it names none.

    Diagnostic only. ``alarm_hub_frame`` drops everything that is not a
    ``linkstation`` without a word, so a console that renamed the key, or
    stopped sending hub frames at all, looks exactly like a quiet hub (#5).
    """
    try:
        key = json.loads(raw)["item"]["modelKey"]
    except (ValueError, TypeError, KeyError, RecursionError):
        return None
    return key if isinstance(key, str) else None


def ws_close_reason(
    close_code: int | None, exception: BaseException | None
) -> str | None:
    """Return why a read loop ended, or None if the console closed it on purpose.

    ``ClientWebSocketResponse.receive`` turns a mid-read ``ClientError`` into a
    plain CLOSED message rather than an ERROR frame, so a console that rebooted
    and a console that said goodbye both fall out of ``async for`` with no
    exception at all. Afterwards the close code is what tells them apart: an
    abrupt drop leaves 1006, a real close leaves the code the peer sent.
    """
    if exception is not None:
        return str(exception)
    if close_code is None or close_code in _GRACEFUL_CLOSE_CODES:
        return None
    return f"closed abnormally (code {close_code})"


def _isolate(what: str, call: Callable[[], None]) -> None:
    """Run a caller-supplied callback so a raising one cannot end the stream.

    Both callbacks land in HA's listener dispatch, which has no per-listener
    guard, so an entity blowing up would otherwise unwind the reader: the frame
    handler would read as a socket drop, and the connect handler would escape
    ``async_subscribe_devices`` as a raw exception, past the two-error contract
    its docstring states. Its bug, its traceback; the socket carries on.

    ``except Exception`` on purpose -- ``CancelledError`` is a BaseException and
    must keep propagating, because that is how shutdown ends the read loop.
    """
    try:
        call()
    except Exception:
        _LOGGER.exception("Alarm-hub %s handler raised; ignoring it", what)


class AlarmHubAuthError(Exception):
    """Invalid or revoked API key (HTTP 401/403)."""


class AlarmHubConnectionError(Exception):
    """Network failure or non-auth error talking to the console.

    ``status`` is the HTTP status when the console answered with one, and None
    when it never answered. For a command these are not the same failure: a 4xx
    is the console saying no, while a 5xx or no answer at all leaves the outcome
    unknown.
    """

    def __init__(self, message: str, status: int | None = None) -> None:
        super().__init__(message)
        self.status = status


class AlarmHubApiClient:
    """Tiny REST client for the Protect public alarm-hub endpoints."""

    def __init__(
        self,
        host: str,
        port: int,
        api_key: str,
        session: aiohttp.ClientSession,
    ) -> None:
        self._base = f"https://{host}:{port}/proxy/protect/integration"
        self._headers = {"X-API-KEY": api_key}
        # Set once this console has shown it lacks the 7.4 updates feed, so a
        # reconnect goes straight to the feed that works.
        self._skip_updates_feed_until = 0.0
        self._session = session

    async def _request(
        self, method: str, path: str, *, parse_body: bool = True, **kwargs: Any
    ) -> Any:
        """Perform one call, mapping every way it can fail onto our two errors.

        ``parse_body=False`` returns None on any 2xx without reading the body:
        for a command endpoint the status *is* the answer, and the console has
        already acted by the time we get it, so an empty or non-JSON body must
        not be reported as the command failing.
        """
        url = f"{self._base}{path}"
        try:
            async with self._session.request(
                method, url, headers=self._headers, timeout=REQUEST_TIMEOUT, **kwargs
            ) as resp:
                if resp.status in (401, 403):
                    raise AlarmHubAuthError(f"Auth failed ({resp.status})")
                if resp.status >= 300:
                    raise AlarmHubConnectionError(
                        f"HTTP {resp.status} from {path}", resp.status
                    )
                if resp.status == 204 or not parse_body:
                    return None
                return await resp.json()
        except aiohttp.ClientError as err:
            # Covers ContentTypeError too: a 2xx that did not claim JSON.
            raise AlarmHubConnectionError(str(err)) from err
        except TimeoutError as err:
            # aiohttp raises the builtin TimeoutError, which is not a
            # ClientError, so it needs its own clause or it escapes raw.
            raise AlarmHubConnectionError(f"Timed out talking to {path}") from err
        except ValueError as err:
            # JSONDecodeError: a body that claimed JSON and was not.
            raise AlarmHubConnectionError(f"Malformed JSON from {path}: {err}") from err
        except RuntimeError as err:
            # ``ClientSession._request`` raises a bare RuntimeError("Session is
            # closed") when HA's shared session was shut down while this
            # coordinator was still live. It is neither a ClientError nor a
            # TimeoutError, so without this it lands as HA's "Unexpected error
            # fetching ... data" with a traceback. CancelledError is a
            # BaseException and still passes straight through, which is what
            # shutdown relies on.
            raise AlarmHubConnectionError(f"Session unusable: {err}") from err

    async def async_get_alarm_hubs(self) -> list[AlarmHub]:
        """Return all adopted alarm hubs with full current state.

        An empty list is a real answer (no hubs adopted); anything that is not a
        list at all is a broken console, and reporting it as "no hubs" would
        take every entity unavailable behind a successful refresh instead of
        letting HA hold the last known state.
        """
        data = await self._request("GET", "/v1/alarm-hubs")
        # The other half of the shape question: what a delta is merged *into*.
        # Two lines, because the full payload is routinely truncated by log
        # exporters and the summary is what survives.
        _LOGGER.debug("Alarm-hub snapshot: %s", data)
        if _LOGGER.isEnabledFor(logging.DEBUG) and isinstance(data, list):
            for item in data:
                _LOGGER.debug("Alarm-hub shape: %s", describe_hub_payload(item))
        if not isinstance(data, list):
            raise AlarmHubConnectionError(
                f"Expected a list from /v1/alarm-hubs, got {type(data).__name__}"
            )
        return [AlarmHub.from_json(item) for item in data if isinstance(item, dict)]

    async def async_trigger_output(
        self, hub_id: str, output_id: int, enable: bool
    ) -> None:
        """Trigger (enable=True) or clear (enable=False) an output channel."""
        await self._request(
            "POST",
            f"/v1/alarm-hubs/{hub_id}/outputs/{output_id}/trigger",
            parse_body=False,
            json={"enable": enable},
        )

    async def async_fire_webhook(self, trigger_id: str) -> None:
        """Fire an Alarm Manager alarm whose Trigger is Webhook.

        This is how the hub is armed and disarmed under the Global Alarm
        Manager, where the Integration API will not set the arm profile
        itself: the alarm is configured in Protect with Action = Arm (a profile)
        or Disarm, and this call is the thing that trips it. The id is quoted
        because it is user-typed and lands in a URL path -- a stray ``/`` or
        ``?`` must not be able to address a different endpoint with the key.

        A redirect is refused, not followed. This API never issues one, so a
        3xx is something else answering; aiohttp would turn the POST into a GET
        of wherever it points, carry X-API-KEY along even to another host, and
        hand back that page's 200 as the command having worked.
        """
        await self._request(
            "POST",
            f"/v1/alarm-manager/webhook/{quote(trigger_id, safe='')}",
            parse_body=False,
            allow_redirects=False,
        )

    async def async_subscribe_devices(
        self,
        on_alarm_hub_frame: Callable[[dict[str, Any]], None],
        on_connected: Callable[[], None] | None = None,
    ) -> None:
        """Listen on the devices WebSocket, handing alarm-hub frames to a callback.

        Opens the first of ``_WS_PATHS`` the console accepts and consumes the
        text-JSON delta stream, calling ``on_alarm_hub_frame`` with the parsed
        frame for every ``linkstation`` message, and ``on_connected`` once the
        socket is up. Neither callback can end the subscription: both are run
        through ``_isolate``, so a caller's bug is logged, not raised.

        Returns only when the console closed the socket gracefully. Raises
        ``AlarmHubAuthError`` when the key was rejected on the upgrade and
        ``AlarmHubConnectionError`` for every other ending, so the caller's
        reconnect loop can tell "this key is dead" from "the link broke, try
        again" — retrying a revoked key forever is the failure this prevents.
        """
        now = asyncio.get_running_loop().time()
        paths = _WS_PATHS[1:] if now < self._skip_updates_feed_until else _WS_PATHS
        try:
            for path in paths:
                last = path == paths[-1]
                try:
                    async with (
                        asyncio.timeout(WS_CONNECT_TIMEOUT) as connect_deadline,
                        self._session.ws_connect(
                            f"{self._base}{path}",
                            headers=self._headers,
                            heartbeat=WS_HEARTBEAT,
                        ) as ws,
                    ):
                        connect_deadline.reschedule(None)
                        opened = asyncio.get_running_loop().time()
                        _LOGGER.debug("Devices WebSocket: subscribed to %s", path)
                        if on_connected is not None:
                            _isolate("connect", on_connected)
                        try:
                            await self._read_frames(ws, on_alarm_hub_frame)
                        except AlarmHubConnectionError:
                            lived = asyncio.get_running_loop().time() - opened
                            if (
                                last
                                or ws.close_code not in _WS_CLOSE_REFUSED
                                or lived > _WS_REFUSAL_WINDOW
                            ):
                                raise
                            refusal = f"close code {ws.close_code}"
                            believed = (
                                math.inf if ws.close_code == 4404 else _WS_REFUSAL_RETRY
                            )
                        else:
                            return
                except aiohttp.WSServerHandshakeError as err:
                    # Only a 404 says the feed is absent. A 502 from a console
                    # that is restarting must not downgrade a 7.4 console to
                    # the silent feed for good.
                    if err.status != 404 or last:
                        raise
                    refusal = f"status {err.status}"
                    believed = math.inf
                self._skip_updates_feed_until = (
                    asyncio.get_running_loop().time() + believed
                )
                _LOGGER.debug(
                    "Devices WebSocket: console does not serve %s (%s), using"
                    " the older feed",
                    path,
                    refusal,
                )
        except aiohttp.WSServerHandshakeError as err:
            if err.status in (401, 403):
                raise AlarmHubAuthError(f"Auth failed ({err.status})") from err
            raise AlarmHubConnectionError(str(err)) from err
        except aiohttp.ClientError as err:
            raise AlarmHubConnectionError(str(err)) from err
        except TimeoutError as err:
            raise AlarmHubConnectionError("Timed out opening the WebSocket") from err
        except RuntimeError as err:
            # ``ws_connect`` goes through ``ClientSession._request``, so a shared
            # session closed under a live coordinator surfaces here as the same
            # bare RuntimeError the REST path sees. See ``_request``.
            raise AlarmHubConnectionError(f"Session unusable: {err}") from err

    async def async_subscribe_events(
        self,
        on_alarm_hub_frame: Callable[[dict[str, Any]], None],
        on_connected: Callable[[], None] | None = None,
    ) -> None:
        """Listen on the events WebSocket for alarm-hub events.

        Calls ``on_alarm_hub_frame`` with a hub notification (see
        ``alarm_hub_event_frame``) for each one, and ``on_connected`` once the
        socket is up. Returns when the console closed
        the socket gracefully and raises ``AlarmHubConnectionError`` for every
        other ending. A rejected key is not told apart here: the devices
        subscription sees the same rejection and asks for a new key.
        """
        try:
            async with (
                asyncio.timeout(WS_CONNECT_TIMEOUT) as connect_deadline,
                self._session.ws_connect(
                    f"{self._base}{_EVENTS_WS_PATH}",
                    headers=self._headers,
                    heartbeat=WS_HEARTBEAT,
                ) as ws,
            ):
                connect_deadline.reschedule(None)
                _LOGGER.debug("Events WebSocket: subscribed to %s", _EVENTS_WS_PATH)
                if on_connected is not None:
                    _isolate("connect", on_connected)
                await self._read_frames(
                    ws, on_alarm_hub_frame, alarm_hub_event_frame, "Events"
                )
        except (aiohttp.ClientError, TimeoutError, RuntimeError) as err:
            raise AlarmHubConnectionError(str(err) or type(err).__name__) from err

    async def _read_frames(
        self,
        ws: aiohttp.ClientWebSocketResponse,
        on_alarm_hub_frame: Callable[[dict[str, Any]], None],
        parse: Callable[[str], dict[str, Any] | None] = alarm_hub_frame,
        feed: str = "Devices",
    ) -> None:
        """Drain the socket until it ends, raising unless the end was graceful."""
        seen_model_keys: set[str | None] = set()
        seen_other_types: set[aiohttp.WSMsgType] = set()
        async for msg in ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                if _LOGGER.isEnabledFor(logging.DEBUG):
                    # Once per key per connection: which devices this socket
                    # is talking about, including the ones filtered out below.
                    model_key = frame_model_key(msg.data)
                    if model_key not in seen_model_keys:
                        seen_model_keys.add(model_key)
                        _LOGGER.debug(
                            "%s WebSocket: first frame with modelKey=%r"
                            " on this connection",
                            feed,
                            model_key,
                        )
                frame = parse(msg.data)
                if frame is not None:
                    # Logged before anything interprets it, and this is the line
                    # that settled what a frame contains. The delta path was
                    # written assuming the console puts the changed fields on
                    # the frame in the same shape the REST snapshot uses; a
                    # capture from a real UP-AlarmHub-Kit showed it puts no
                    # state on them at all. Firmware can move that again in
                    # either direction and this stays the only place anyone can
                    # tell. The README asks for debug logs on an issue; this is
                    # what makes them worth asking for.
                    _LOGGER.debug("Alarm-hub frame: %s", msg.data)
                    _isolate("frame", lambda: on_alarm_hub_frame(frame))
            elif msg.type == aiohttp.WSMsgType.ERROR:
                # Where a heartbeat timeout lands, as a ServerTimeoutError:
                # the console stopped answering pings. Carry the reason out
                # rather than letting it read as an ordinary close — that
                # distinction is the whole point of pinging.
                err = msg.data or ws.exception()
                raise AlarmHubConnectionError(str(err) if err else "socket error")
            elif msg.type in (
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.CLOSING,
            ):
                # Unreachable with aiohttp 3.13: ``__anext__`` raises
                # StopAsyncIteration for these. Kept so a future version that
                # yields them cannot spin this loop; the check below still
                # decides whether the ending was graceful.
                break
            elif msg.type not in seen_other_types:
                # Once per type per connection. A console that moved the stream
                # off text JSON (a BINARY frame, say) would otherwise look
                # exactly like one that sends nothing at all: a connected socket
                # and no modelKey line ever (#5).
                seen_other_types.add(msg.type)
                _LOGGER.debug(
                    "%s WebSocket: first %s frame on this connection",
                    feed,
                    msg.type.name,
                )
        reason = ws_close_reason(ws.close_code, ws.exception())
        if reason is not None:
            raise AlarmHubConnectionError(reason)

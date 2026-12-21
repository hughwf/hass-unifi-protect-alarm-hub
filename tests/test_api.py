"""Tier-1 tests for the API client using a fake aiohttp session."""

from __future__ import annotations

import asyncio
import json
import logging

import aiohttp
import pytest
from multidict import CIMultiDict
from yarl import URL

from custom_components.unifi_protect_alarm_hub import api
from custom_components.unifi_protect_alarm_hub.api import (
    REQUEST_TIMEOUT,
    WS_HEARTBEAT,
    AlarmHubApiClient,
    AlarmHubAuthError,
    AlarmHubConnectionError,
    alarm_hub_event_frame,
    alarm_hub_frame,
    ws_close_reason,
)


class _FakeResp:
    def __init__(self, status, payload=None, json_exc=None):
        self.status = status
        self._payload = payload
        self._json_exc = json_exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    async def json(self):
        if self._json_exc is not None:
            raise self._json_exc
        return self._payload


class _FakeSession:
    def __init__(self, resp=None, exc=None):
        self._resp = resp
        self._exc = exc
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url, kw))
        if self._exc:
            raise self._exc
        return self._resp


def _client(session):
    return AlarmHubApiClient("h", 443, "key", session)


async def test_get_alarm_hubs_parses_models():
    payload = [
        {
            "id": "ah1",
            "mac": "M",
            "state": "CONNECTED",
            "isAlarmHub": True,
            "alarmHub": {"input": {"1": {"status": "alarm"}}},
        }
    ]
    client = _client(_FakeSession(_FakeResp(200, payload)))
    hubs = await client.async_get_alarm_hubs()
    assert len(hubs) == 1
    assert hubs[0].id == "ah1"
    assert hubs[0].alarm_hub_inputs[1].status == "alarm"


async def test_401_raises_auth_error():
    client = _client(_FakeSession(_FakeResp(401)))
    with pytest.raises(AlarmHubAuthError):
        await client.async_get_alarm_hubs()


async def test_403_raises_auth_error():
    client = _client(_FakeSession(_FakeResp(403)))
    with pytest.raises(AlarmHubAuthError):
        await client.async_get_alarm_hubs()


async def test_500_raises_connection_error():
    client = _client(_FakeSession(_FakeResp(500)))
    with pytest.raises(AlarmHubConnectionError):
        await client.async_get_alarm_hubs()


async def test_non_list_response_raises_connection_error():
    """Laundering it into [] publishes "no hubs" behind a successful refresh.

    Every entity then goes unavailable with last_update_success still True,
    where a failed refresh would have kept the last known state on screen.
    A 200 with an empty body is the real-world shape: json() returns None.
    """
    for payload in (None, {"unexpected": "object"}, "hubs"):
        client = _client(_FakeSession(_FakeResp(200, payload)))
        with pytest.raises(AlarmHubConnectionError):
            await client.async_get_alarm_hubs()


async def test_empty_hub_list_stays_a_valid_answer():
    # No hubs adopted is a fact, not a failure.
    client = _client(_FakeSession(_FakeResp(200, [])))
    assert await client.async_get_alarm_hubs() == []


async def test_timeout_raises_connection_error():
    """A console that accepts TCP and never answers trips the total timer.

    aiohttp raises the builtin TimeoutError there, which is not a ClientError,
    so without its own clause it escapes as "unknown error" with a traceback.
    """
    client = _client(_FakeSession(exc=TimeoutError()))
    with pytest.raises(AlarmHubConnectionError):
        await client.async_get_alarm_hubs()
    assert asyncio.TimeoutError is TimeoutError  # they are the same class


async def test_requests_carry_a_lan_sized_timeout():
    """Inheriting aiohttp's default would freeze the config flow for 5 minutes."""
    session = _FakeSession(_FakeResp(200, []))
    await _client(session).async_get_alarm_hubs()
    _method, _url, kw = session.calls[-1]
    assert kw["timeout"] is REQUEST_TIMEOUT
    assert 0 < REQUEST_TIMEOUT.total <= 30


async def test_malformed_json_body_raises_connection_error():
    # A body that claims JSON and is not: JSONDecodeError is a ValueError with
    # no ClientError in its MRO, so it walks straight past the aiohttp except.
    bad = json.JSONDecodeError("Expecting property name", "{not json", 1)
    client = _client(_FakeSession(_FakeResp(200, json_exc=bad)))
    with pytest.raises(AlarmHubConnectionError):
        await client.async_get_alarm_hubs()


async def test_client_error_raises_connection_error():
    client = _client(_FakeSession(exc=aiohttp.ClientError("boom")))
    with pytest.raises(AlarmHubConnectionError):
        await client.async_get_alarm_hubs()


async def test_a_closed_session_raises_connection_error():
    """HA can close its shared session while the coordinator is still live.

    aiohttp raises a bare RuntimeError("Session is closed") from
    ClientSession._request -- neither ClientError nor TimeoutError -- so without
    a clause of its own it reaches HA as "Unexpected error fetching ... data"
    with a traceback. A real session, because the exception type is the point.
    """
    session = aiohttp.ClientSession()
    await session.close()
    with pytest.raises(AlarmHubConnectionError, match="Session is closed"):
        await _client(session).async_get_alarm_hubs()


async def test_cancellation_is_not_mapped_to_a_connection_error():
    # CancelledError is a BaseException, so the RuntimeError clause must not
    # reach it: shutdown depends on it unwinding the coordinator's tasks.
    client = _client(_FakeSession(exc=asyncio.CancelledError()))
    with pytest.raises(asyncio.CancelledError):
        await client.async_get_alarm_hubs()


# --- alarm_hub_frame() (pure helper, tier-1) ---


def test_alarm_hub_frame_returns_the_frame_for_linkstation():
    raw = '{"type": "update", "item": {"id": "x", "modelKey": "linkstation"}}'
    assert alarm_hub_frame(raw) == {
        "type": "update",
        "item": {"id": "x", "modelKey": "linkstation"},
    }


def test_alarm_hub_frame_keeps_the_delta_payload():
    # The changed fields are what the coordinator merges, so they must survive.
    raw = (
        '{"type": "update", "item": {"id": "x", "modelKey": "linkstation",'
        ' "alarmHub": {"input": {"6": {"status": "alarm"}}}}}'
    )
    frame = alarm_hub_frame(raw)
    assert frame["item"]["alarmHub"]["input"]["6"]["status"] == "alarm"


def test_alarm_hub_frame_none_for_other_models():
    for model in ("bridge", "chime", "camera", "sensor"):
        raw = '{"type": "update", "item": {"id": "x", "modelKey": "%s"}}' % model
        assert alarm_hub_frame(raw) is None


def test_alarm_hub_frame_keeps_every_frame_type():
    # add/remove/update all reach the coordinator; it decides between merging
    # the delta and taking a full snapshot.
    for ftype in ("add", "remove", "update"):
        raw = '{"type": "%s", "item": {"modelKey": "linkstation"}}' % ftype
        assert alarm_hub_frame(raw)["type"] == ftype


def test_alarm_hub_frame_none_for_malformed_json():
    assert alarm_hub_frame("not json") is None
    assert alarm_hub_frame("") is None
    assert alarm_hub_frame("{") is None


def test_alarm_hub_frame_none_for_missing_or_bad_item():
    assert alarm_hub_frame('{"type": "update"}') is None
    assert alarm_hub_frame('{"item": null}') is None
    assert alarm_hub_frame('{"item": {"id": "x"}}') is None
    assert alarm_hub_frame('"a string"') is None
    assert alarm_hub_frame("[1, 2, 3]") is None


async def test_trigger_output_posts_enable_body():
    session = _FakeSession(_FakeResp(200))
    client = _client(session)
    await client.async_trigger_output("ah1", 2, True)
    method, url, kw = session.calls[-1]
    assert method == "POST"
    assert url.endswith("/v1/alarm-hubs/ah1/outputs/2/trigger")
    assert kw["json"] == {"enable": True}
    assert kw["headers"]["X-API-KEY"] == "key"


async def test_trigger_output_succeeds_on_a_2xx_with_an_unparseable_body():
    """The siren has already fired by the time the body is read.

    Consoles answer this endpoint with an empty octet-stream, which json()
    rejects on mimetype alone -- reporting a command that worked as failed.
    """
    for json_exc in (
        aiohttp.ContentTypeError(
            _request_info(),
            (),
            status=200,
            message="unexpected mimetype: application/octet-stream",
        ),
        json.JSONDecodeError("Expecting value", "", 0),
    ):
        session = _FakeSession(_FakeResp(200, json_exc=json_exc))
        await _client(session).async_trigger_output("ah1", 2, True)


async def test_trigger_output_still_reports_a_rejected_command():
    # Skipping the body must not turn every status into success.
    with pytest.raises(AlarmHubAuthError):
        await _client(_FakeSession(_FakeResp(403))).async_trigger_output("ah1", 2, True)
    with pytest.raises(AlarmHubConnectionError):
        await _client(_FakeSession(_FakeResp(500))).async_trigger_output("ah1", 2, True)


# --- async_subscribe_devices() (fake-WS message dispatch) ---


class _FakeMsg:
    def __init__(self, type_, data=None):
        self.type = type_
        self.data = data


class _FakeWS:
    """Stands in for ClientWebSocketResponse.

    ``close_code``/``exception()`` mirror what aiohttp leaves behind after the
    read loop ends: 1000 for a close the console asked for, 1006 when the TCP
    connection just died. Both endings fall out of ``async for`` identically,
    which is why the client has to look at them.
    """

    def __init__(self, messages, close_code=aiohttp.WSCloseCode.OK, exc=None):
        self._messages = messages
        self.close_code = close_code
        self._exc = exc

    def exception(self):
        return self._exc

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self._gen()

    async def _gen(self):
        for m in self._messages:
            yield m


class _WSFakeSession:
    def __init__(
        self, messages, close_code=aiohttp.WSCloseCode.OK, exc=None, ws_exc=None
    ):
        self._messages = messages
        self._close_code = close_code
        self._exc = exc
        self._ws_exc = ws_exc
        self.connect_calls = []

    def ws_connect(self, url, **kw):
        self.connect_calls.append((url, kw))
        if self._exc is not None:
            raise self._exc
        return _FakeWS(self._messages, self._close_code, self._ws_exc)


class _HangingWSSession:
    """A console that accepts the TCP connection and never finishes the upgrade."""

    def ws_connect(self, url, **kw):
        return self

    async def __aenter__(self):
        await asyncio.Event().wait()

    async def __aexit__(self, *a):
        return False


class _SlowReadSession:
    """A socket that opens at once and then reads across several loop passes.

    The steady state of a healthy subscription: the upgrade is instant, the
    stream that follows is not, and every pass through the loop is a chance for
    a deadline that was left armed to fire.
    """

    close_code = aiohttp.WSCloseCode.OK

    def __init__(self, frames=3):
        self._left = frames

    def ws_connect(self, url, **kw):
        return self

    def exception(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        # Suspending is what gives a live timer its chance to run.
        await asyncio.sleep(0)
        if not self._left:
            raise StopAsyncIteration
        self._left -= 1
        return _text('{"item": {"modelKey": "linkstation"}}')


class _BlockedReadSession:
    """A socket that connects and then goes quiet -- the steady state to cancel."""

    close_code = None

    def ws_connect(self, url, **kw):
        return self

    def exception(self):
        return None

    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False

    def __aiter__(self):
        return self

    async def __anext__(self):
        await asyncio.Event().wait()


def _request_info(url="https://h:443/x"):
    # aiohttp's ClientResponseError.__str__ dereferences request_info, so the
    # fakes have to carry a real one or the mapping under test never runs.
    return aiohttp.RequestInfo(URL(url), "GET", CIMultiDict(), URL(url))


def _handshake_error(status):
    return aiohttp.WSServerHandshakeError(
        _request_info(), (), status=status, message="Invalid response status"
    )


def _text(payload):
    return _FakeMsg(aiohttp.WSMsgType.TEXT, payload)


async def test_subscribe_calls_back_only_for_linkstation_frames():
    messages = [
        _text('{"item": {"modelKey": "bridge"}}'),
        _text('{"item": {"modelKey": "linkstation"}}'),
        _text('{"item": {"modelKey": "chime"}}'),
        _text('{"item": {"modelKey": "linkstation"}}'),
    ]
    session = _WSFakeSession(messages)
    client = _client(session)

    frames = []
    await client.async_subscribe_devices(frames.append)

    assert len(frames) == 2
    url, kw = session.connect_calls[-1]
    assert url.endswith("/v1/subscribe/updates?modelKeys=linkStation")
    assert kw["headers"]["X-API-KEY"] == "key"


async def test_subscribe_falls_back_to_the_devices_feed_before_7_4():
    """A console without ``/subscribe/updates`` refuses it; the old feed still works."""
    messages = [_text('{"item": {"modelKey": "linkstation"}}')]
    session = _WSFakeSession(messages)
    real_connect = session.ws_connect

    def ws_connect(url, **kw):
        if "/subscribe/updates" in url:
            session.connect_calls.append((url, kw))
            raise _handshake_error(404)
        return real_connect(url, **kw)

    session.ws_connect = ws_connect

    frames = []
    await _client(session).async_subscribe_devices(frames.append)

    assert len(frames) == 1
    assert [url.rsplit("/", 1)[-1] for url, _ in session.connect_calls] == [
        "updates?modelKeys=linkStation",
        "devices",
    ]


async def test_subscribe_falls_back_when_the_updates_feed_closes_as_not_found():
    """What 7.3.74 does: accept the upgrade, send one frame, close with 4404."""
    session = _WSFakeSession([_text('{"item": {"modelKey": "linkstation"}}')])
    real_connect = session.ws_connect

    def ws_connect(url, **kw):
        if "/subscribe/updates" in url:
            session.connect_calls.append((url, kw))
            return _FakeWS([_text('{"error": "not found"}')], close_code=4404)
        return real_connect(url, **kw)

    session.ws_connect = ws_connect
    client = _client(session)

    frames = []
    await client.async_subscribe_devices(frames.append)
    await client.async_subscribe_devices(frames.append)

    assert len(frames) == 2
    # The second connection does not ask for the missing feed again.
    assert [url.rsplit("/", 1)[-1] for url, _ in session.connect_calls] == [
        "updates?modelKeys=linkStation",
        "devices",
        "devices",
    ]


async def test_a_restarting_console_does_not_lose_the_updates_feed():
    """A 502 is not "no such feed": the next connection must ask for it again."""
    session = _WSFakeSession([], exc=_handshake_error(502))
    client = _client(session)

    for _ in range(2):
        with pytest.raises(AlarmHubConnectionError):
            await client.async_subscribe_devices(lambda _f: None)

    assert [url.rsplit("/", 1)[-1] for url, _ in session.connect_calls] == [
        "updates?modelKeys=linkStation",
        "updates?modelKeys=linkStation",
    ]


async def test_a_4404_from_the_devices_feed_is_still_a_dropped_socket():
    session = _WSFakeSession([], close_code=4404)
    with pytest.raises(AlarmHubConnectionError, match="4404"):
        await _client(session).async_subscribe_devices(lambda _f: None)


async def test_subscribe_raises_on_error_frame():
    messages = [
        _text('{"item": {"modelKey": "linkstation"}}'),
        _FakeMsg(aiohttp.WSMsgType.ERROR),
        _text('{"item": {"modelKey": "linkstation"}}'),
    ]
    session = _WSFakeSession(messages)
    client = _client(session)

    frames = []
    with pytest.raises(AlarmHubConnectionError):
        await client.async_subscribe_devices(frames.append)

    # The frame after ERROR must not be processed; the caller reconnects.
    assert len(frames) == 1


async def test_subscribe_reports_why_a_heartbeat_timeout_dropped_the_socket():
    """aiohttp signals a missed pong as an ERROR frame, not an exception.

    Read as an ordinary close it would be logged as "closed by the console",
    which is the opposite of what happened: the console answered nothing.
    """
    timeout = aiohttp.ServerTimeoutError("No PONG received after 15.0 seconds")
    session = _WSFakeSession([_FakeMsg(aiohttp.WSMsgType.ERROR, timeout)])

    with pytest.raises(AlarmHubConnectionError, match="No PONG received"):
        await _client(session).async_subscribe_devices(lambda _frame: None)


async def test_subscribe_ignores_non_text_frames():
    messages = [
        _FakeMsg(aiohttp.WSMsgType.PING),
        _text('{"item": {"modelKey": "linkstation"}}'),
        _FakeMsg(aiohttp.WSMsgType.PONG),
    ]
    session = _WSFakeSession(messages)
    client = _client(session)

    frames = []
    await client.async_subscribe_devices(frames.append)

    assert len(frames) == 1


async def test_subscribe_sets_a_heartbeat():
    """Without pings, a socket that dies silently never errors or reconnects."""
    session = _WSFakeSession([])
    await _client(session).async_subscribe_devices(lambda _frame: None)

    _url, kw = session.connect_calls[-1]
    assert kw["heartbeat"] == WS_HEARTBEAT
    assert WS_HEARTBEAT > 0


async def test_subscribe_reports_the_connection_before_any_frame():
    # The caller resyncs on connect, so it has to land before the first delta.
    session = _WSFakeSession([_text('{"item": {"modelKey": "linkstation"}}')])
    seen = []
    await _client(session).async_subscribe_devices(
        lambda _frame: seen.append("frame"), lambda: seen.append("connected")
    )
    assert seen == ["connected", "frame"]


async def test_subscribe_without_a_connected_callback():
    session = _WSFakeSession([_text('{"item": {"modelKey": "linkstation"}}')])
    frames = []
    await _client(session).async_subscribe_devices(frames.append)
    assert len(frames) == 1


async def test_subscribe_maps_a_rejected_key_to_auth_error():
    """A revoked key on the push path must stop the retry loop, not feed it.

    aiohttp reports it as WSServerHandshakeError, which IS a ClientError, so a
    blanket connection-error mapping would hide it and the coordinator would
    retry a dead key forever instead of asking the user to reauthenticate.
    """
    for status in (401, 403):
        session = _WSFakeSession([], exc=_handshake_error(status))
        with pytest.raises(AlarmHubAuthError):
            await _client(session).async_subscribe_devices(lambda _f: None)


async def test_subscribe_maps_other_handshake_failures_to_connection_error():
    session = _WSFakeSession([], exc=_handshake_error(500))
    with pytest.raises(AlarmHubConnectionError):
        await _client(session).async_subscribe_devices(lambda _f: None)


async def test_subscribe_maps_aiohttp_errors_to_connection_error():
    # The docstring has always promised this; there was no try/except at all.
    session = _WSFakeSession([], exc=aiohttp.ClientConnectionError("no route to host"))
    with pytest.raises(AlarmHubConnectionError, match="no route"):
        await _client(session).async_subscribe_devices(lambda _f: None)


async def test_subscribe_times_out_a_handshake_that_never_finishes(monkeypatch):
    """The socket is long-lived, but opening it is not: the deadline covers only
    the upgrade, so a console that stops answering cannot park the listener."""
    monkeypatch.setattr(api, "WS_CONNECT_TIMEOUT", 0.01)
    # A deadline of the test's own, well past the one under test: without it a
    # regression that drops the connect timeout would wedge CI on this line
    # instead of reporting a failure.
    async with asyncio.timeout(5):
        with pytest.raises(AlarmHubConnectionError):
            await _client(_HangingWSSession()).async_subscribe_devices(lambda _f: None)


async def test_the_connect_deadline_stops_at_the_open_socket(monkeypatch):
    """Disarming the deadline once the socket is up is load-bearing.

    Left armed it covers the read loop too, so WS_CONNECT_TIMEOUT would cancel
    every subscription ten seconds in: the listener would raise "Timed out
    opening the WebSocket" about a socket that opened fine, reconnect, and do it
    again forever -- push permanently degraded behind a reason string pointing
    at the handshake. A deadline of zero expires on the loop's next pass, so
    this asserts the disarming instead of racing a clock.
    """
    monkeypatch.setattr(api, "WS_CONNECT_TIMEOUT", 0)
    frames = []
    await _client(_SlowReadSession()).async_subscribe_devices(frames.append)
    assert len(frames) == 3


async def test_a_closed_session_raises_connection_error_on_the_ws_path():
    # ws_connect goes through ClientSession._request, so the same bare
    # RuntimeError lands here; the reconnect loop needs it as a connection
    # error, not as the raw exception the docstring promises never escapes.
    session = aiohttp.ClientSession()
    await session.close()
    with pytest.raises(AlarmHubConnectionError, match="Session is closed"):
        await _client(session).async_subscribe_devices(lambda _f: None)


async def test_cancelling_the_listener_is_not_mapped_to_a_connection_error():
    """Shutdown cancels the WS task while it is blocked reading.

    Mapped to AlarmHubConnectionError, the reconnect loop would treat teardown
    as a dropped socket and back off instead of stopping.
    """
    connected = asyncio.Event()
    task = asyncio.create_task(
        _client(_BlockedReadSession()).async_subscribe_devices(
            lambda _f: None, connected.set
        )
    )
    await connected.wait()  # the socket is up and the reader is blocked on it
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task


async def test_subscribe_raises_when_the_socket_died_rather_than_closed():
    """A console reboot ends the read loop exactly like a graceful close.

    aiohttp turns the mid-read ClientError into a CLOSED message, so without
    the close-code check the caller is told the console hung up politely.
    """
    session = _WSFakeSession(
        [_text('{"item": {"modelKey": "linkstation"}}')],
        close_code=aiohttp.WSCloseCode.ABNORMAL_CLOSURE,
    )
    frames = []
    with pytest.raises(AlarmHubConnectionError, match="1006"):
        await _client(session).async_subscribe_devices(frames.append)
    # The frames that did arrive were still delivered.
    assert len(frames) == 1


async def test_subscribe_returns_quietly_on_a_graceful_close():
    for code in (None, 0, aiohttp.WSCloseCode.OK, aiohttp.WSCloseCode.GOING_AWAY):
        session = _WSFakeSession([], close_code=code)
        await _client(session).async_subscribe_devices(lambda _f: None)


async def test_subscribe_keeps_reading_when_the_frame_handler_raises():
    """One entity's bug must not read as a network fault.

    The callback reaches HA's async_update_listeners, which has no per-listener
    guard, so an exception there would unwind the reader and drop the socket.
    """
    messages = [
        _text('{"item": {"modelKey": "linkstation", "n": %d}}' % n) for n in range(3)
    ]
    seen = []

    def handler(frame):
        seen.append(frame["item"]["n"])
        if frame["item"]["n"] == 0:
            raise RuntimeError("entity blew up")

    await _client(_WSFakeSession(messages)).async_subscribe_devices(handler)
    assert seen == [0, 1, 2]


async def test_subscribe_keeps_reading_when_the_connect_handler_raises():
    """The connect callback needs the same isolation as the frame one.

    It schedules a resync through HA, so whatever that raises would otherwise
    escape async_subscribe_devices raw -- or, once mapped, read as a socket that
    failed to open, when in fact it opened and is delivering.
    """
    session = _WSFakeSession([_text('{"item": {"modelKey": "linkstation"}}')])
    frames = []

    def on_connected():
        raise RuntimeError("resync scheduling blew up")

    await _client(session).async_subscribe_devices(frames.append, on_connected)
    assert len(frames) == 1


async def test_a_callback_that_is_cancelled_still_unwinds_the_reader():
    """The isolation stops at Exception on purpose, and only this proves it.

    Shutdown ends the read loop by cancelling the task, and HA runs both
    callbacks synchronously inside it, so a CancelledError arriving while one is
    on the stack is teardown, not a misbehaving entity. Widened to
    BaseException, the guard would log it and read on: the socket would outlive
    the cancel and async_shutdown would wait on a task that never ends.
    """

    def cancel(*_args):
        raise asyncio.CancelledError

    frame = _text('{"item": {"modelKey": "linkstation"}}')
    with pytest.raises(asyncio.CancelledError):
        await _client(_WSFakeSession([frame])).async_subscribe_devices(cancel)
    with pytest.raises(asyncio.CancelledError):
        await _client(_WSFakeSession([frame])).async_subscribe_devices(
            lambda _f: None, cancel
        )


# --- ws_close_reason() (pure helper, tier-1) ---


def test_ws_close_reason_is_none_for_a_deliberate_close():
    assert ws_close_reason(aiohttp.WSCloseCode.OK, None) is None
    assert ws_close_reason(aiohttp.WSCloseCode.GOING_AWAY, None) is None
    assert ws_close_reason(None, None) is None
    # A close frame with no payload at all parses as code 0.
    assert ws_close_reason(0, None) is None


def test_ws_close_reason_reports_an_abnormal_closure():
    assert "1006" in ws_close_reason(aiohttp.WSCloseCode.ABNORMAL_CLOSURE, None)
    assert "1011" in ws_close_reason(aiohttp.WSCloseCode.INTERNAL_ERROR, None)


def test_ws_close_reason_prefers_a_recorded_exception():
    exc = aiohttp.ServerTimeoutError("No PONG received after 15.0 seconds")
    reason = ws_close_reason(aiohttp.WSCloseCode.ABNORMAL_CLOSURE, exc)
    assert "No PONG received" in reason


async def test_a_frame_is_logged_before_anything_interprets_it(caplog):
    """The console's own words, so an issue report can settle the frame shape.

    Everything downstream is an interpretation. If the merge ever disagrees with
    real hardware, this line is the evidence, so it has to be what arrived
    rather than what we made of it.
    """
    raw = '{"type": "update", "item": {"id": "x", "modelKey": "linkstation"}}'
    session = _WSFakeSession([_text(raw)])

    with caplog.at_level(
        logging.DEBUG, logger="custom_components.unifi_protect_alarm_hub.api"
    ):
        await _client(session).async_subscribe_devices(lambda _frame: None)

    assert raw in caplog.text


async def test_each_model_key_is_logged_once_per_connection(caplog):
    """Filtered frames leave a trace, so a renamed hub key is visible (#5)."""
    camera = '{"type": "update", "item": {"id": "c", "modelKey": "camera"}}'
    hub = '{"type": "update", "item": {"id": "x", "modelKey": "linkstation"}}'
    session = _WSFakeSession([_text(camera), _text(camera), _text(hub), _text("{")])

    with caplog.at_level(
        logging.DEBUG, logger="custom_components.unifi_protect_alarm_hub.api"
    ):
        await _client(session).async_subscribe_devices(lambda _frame: None)

    assert caplog.text.count("first frame with modelKey='camera'") == 1
    assert caplog.text.count("first frame with modelKey='linkstation'") == 1
    assert caplog.text.count("first frame with modelKey=None") == 1


async def test_each_non_text_frame_type_is_logged_once_per_connection(caplog):
    """A socket that is up but yields no text must say what it did yield (#5)."""
    session = _WSFakeSession(
        [
            _FakeMsg(aiohttp.WSMsgType.BINARY, b"\x01"),
            _FakeMsg(aiohttp.WSMsgType.BINARY, b"\x02"),
            _FakeMsg(aiohttp.WSMsgType.PING),
        ]
    )

    with caplog.at_level(
        logging.DEBUG, logger="custom_components.unifi_protect_alarm_hub.api"
    ):
        await _client(session).async_subscribe_devices(lambda _frame: None)

    assert caplog.text.count("first BINARY frame on this connection") == 1
    assert caplog.text.count("first PING frame on this connection") == 1
    assert "first frame with modelKey" not in caplog.text


async def test_a_snapshot_is_logged_for_the_same_reason(caplog):
    payload = [{"id": "ah1", "mac": "M", "isAlarmHub": True, "alarmHub": {}}]
    client = _client(_FakeSession(_FakeResp(200, payload)))

    with caplog.at_level(
        logging.DEBUG, logger="custom_components.unifi_protect_alarm_hub.api"
    ):
        await client.async_get_alarm_hubs()

    assert "ah1" in caplog.text


# Captured from Protect 7.4.119, ids shortened. A door on a wired input, and the
# shape uiprotect recorded for an input that has a camera linked to it.
_HUB_EVENT = (
    '{"item":{"id":"e1","modelKey":"event","type":"alarmHubEntryOpened",'
    '"start":1797800954243,"end":1797800954243,"device":"hub1","metadata":'
    '{"pin":{"text":"3"},"status":{"text":"alarm"},"deviceId":{"text":"hub1"},'
    '"deviceName":{"text":"Back Door"}}},"type":"add"}'
)
_HUB_EVENT_LINKED_CAMERA = (
    '{"type":"add","item":{"id":"e2","modelKey":"event","type":'
    '"alarmHubMotion","device":"camera1","metadata":{"deviceId":{"text":"hub1"}}}}'
)
_CAMERA_EVENT = (
    '{"type":"add","item":{"id":"e3","modelKey":"event","type":"motion",'
    '"start":1797799895903,"device":"camera1"}}'
)


_HUB_EVENT_BAD_DEVICE_ID = (
    '{"type":"add","item":{"modelKey":"event","type":"alarmHubMotion",'
    '"device":"hub1","metadata":{"deviceId":{"text":null}}}}'
)


_HUB_EVENT_CLOSED_UPDATE = (
    _HUB_EVENT.replace("alarmHubEntryOpened", "alarmHubEntryClosed")
    .replace('"alarm"', '"normal"')
    .replace('"type":"add"', '"type":"update"')
)


def _routed(frame):
    """The part of an events frame the coordinator routes like a devices frame."""
    return {k: v for k, v in frame.items() if k != "event"}


def test_an_alarm_hub_event_carries_what_the_console_said_for_the_bus():
    assert alarm_hub_event_frame(_HUB_EVENT)["event"] == {
        "id": "e1",
        "new": True,
        "type": "alarmHubEntryOpened",
        "hub_id": "hub1",
        "pin": 3,
        "status": "alarm",
    }
    assert alarm_hub_event_frame(_HUB_EVENT_CLOSED_UPDATE)["event"]["new"] is False


def test_a_new_alarm_hub_event_becomes_a_delta_for_its_input():
    assert _routed(alarm_hub_event_frame(_HUB_EVENT)) == {
        "type": "update",
        "item": {
            "id": "hub1",
            "modelKey": "linkstation",
            "alarmHub": {"input": {"3": {"status": "alarm"}}},
        },
    }


@pytest.mark.parametrize(
    "raw",
    [
        # An update to an event already delivered: its status is old news by
        # now, and applying it again would re-trip an input that has moved on.
        _HUB_EVENT_CLOSED_UPDATE,
        _HUB_EVENT_LINKED_CAMERA,
        _HUB_EVENT_BAD_DEVICE_ID,
        _HUB_EVENT_BAD_DEVICE_ID.replace("null", '""'),
        _HUB_EVENT.replace('"3"', '"x"'),
        _HUB_EVENT.replace("alarmHubEntryOpened", "alarmHubRelaySwitched"),
        _HUB_EVENT.replace('{"text":"alarm"}', "7"),
    ],
)
def test_an_event_that_names_no_input_is_a_bare_notification_for_its_hub(raw):
    assert _routed(alarm_hub_event_frame(raw)) == {
        "type": "update",
        "item": {"id": "hub1", "modelKey": "linkstation"},
    }


def test_a_deeply_nested_frame_is_dropped_not_raised():
    assert alarm_hub_event_frame("[" * 100_000) is None


@pytest.mark.parametrize(
    "raw",
    [
        _CAMERA_EVENT,
        "not json",
        "[]",
        '{"item": {"modelKey": "event", "type": "alarmHubMotion"}}',
        '{"item": {"modelKey": "linkstation", "id": "hub1"}}',
    ],
)
def test_other_events_are_not_alarm_hub_notifications(raw):
    assert alarm_hub_event_frame(raw) is None


def kw_heartbeat(session):
    return session.connect_calls[-1][1]["heartbeat"]


async def test_subscribe_events_calls_back_only_for_alarm_hub_events():
    session = _WSFakeSession([_text(_CAMERA_EVENT), _text(_HUB_EVENT)])

    frames = []
    connected = []
    await _client(session).async_subscribe_events(
        frames.append, lambda: connected.append(len(frames))
    )

    assert [f["item"]["id"] for f in frames] == ["hub1"]
    assert connected == [0]
    assert kw_heartbeat(session) == WS_HEARTBEAT
    url, kw = session.connect_calls[-1]
    assert url.endswith("/v1/subscribe/events")
    assert kw["headers"]["X-API-KEY"] == "key"


async def test_subscribe_events_maps_failures_to_connection_error():
    session = _WSFakeSession([], exc=aiohttp.ClientConnectionError("boom"))
    with pytest.raises(AlarmHubConnectionError):
        await _client(session).async_subscribe_events(lambda f: None)


async def test_subscribe_events_times_out_a_handshake_that_never_finishes(
    monkeypatch,
):
    monkeypatch.setattr(api, "WS_CONNECT_TIMEOUT", 0.01)
    async with asyncio.timeout(5):
        with pytest.raises(AlarmHubConnectionError):
            await _client(_HangingWSSession()).async_subscribe_events(lambda _f: None)


async def test_the_events_connect_deadline_stops_at_the_open_socket(monkeypatch):
    """Left armed, it would drop every events subscription ten seconds in."""
    monkeypatch.setattr(api, "WS_CONNECT_TIMEOUT", 0)
    await _client(_SlowReadSession()).async_subscribe_events(lambda _f: None)


async def test_subscribe_events_maps_a_closed_session_to_connection_error():
    session = _WSFakeSession([], exc=RuntimeError("Session is closed"))
    with pytest.raises(AlarmHubConnectionError):
        await _client(session).async_subscribe_events(lambda _f: None)


def test_an_alarm_hub_type_on_something_other_than_an_event_is_ignored():
    raw = _HUB_EVENT.replace('"modelKey":"event"', '"modelKey":"camera"')
    assert alarm_hub_event_frame(raw) is None


# --- async_fire_webhook() ---


async def test_fire_webhook_posts_to_the_alarm_manager_endpoint():
    session = _FakeSession(_FakeResp(200))
    await _client(session).async_fire_webhook("abc123")
    method, url, kw = session.calls[-1]
    assert method == "POST"
    assert url.endswith("/v1/alarm-manager/webhook/abc123")
    assert kw["headers"]["X-API-KEY"] == "key"


async def test_fire_webhook_quotes_a_user_typed_id():
    """The id is typed into a form and lands in a URL path. A ``/`` or ``?`` in
    it must not be able to address another endpoint with the API key."""
    session = _FakeSession(_FakeResp(200))
    await _client(session).async_fire_webhook("a/b?c#d")
    url = session.calls[-1][1]
    assert url.endswith("/v1/alarm-manager/webhook/a%2Fb%3Fc%23d")


async def test_fire_webhook_succeeds_on_a_2xx_with_an_unparseable_body():
    """The alarm has already fired by the time the body is read."""
    exc = aiohttp.ContentTypeError(
        _request_info(), (), status=200, message="unexpected mimetype"
    )
    await _client(_FakeSession(_FakeResp(200, json_exc=exc))).async_fire_webhook("x")


async def test_fire_webhook_still_reports_a_refusal():
    with pytest.raises(AlarmHubAuthError):
        await _client(_FakeSession(_FakeResp(401))).async_fire_webhook("x")
    # An unknown Trigger ID is a 404: it must fail, not look like an armed hub.
    with pytest.raises(AlarmHubConnectionError) as refused:
        await _client(_FakeSession(_FakeResp(404))).async_fire_webhook("x")
    assert refused.value.status == 404


async def test_no_answer_carries_no_status():
    """What tells "the console said no" from "the outcome is unknown"."""
    with pytest.raises(AlarmHubConnectionError) as unanswered:
        await _client(_FakeSession(exc=TimeoutError())).async_fire_webhook("x")
    assert unanswered.value.status is None


async def test_a_redirect_is_refused_not_followed():
    """Followed, a redirected POST becomes a GET of some other page, takes the
    API key with it, and comes back 200 -- a command that looks like it worked."""
    session = _FakeSession(_FakeResp(302))
    with pytest.raises(AlarmHubConnectionError) as redirected:
        await _client(session).async_fire_webhook("x")
    assert redirected.value.status == 302
    assert session.calls[-1][2]["allow_redirects"] is False


async def test_reads_are_requested_as_they_always_were():
    """Refusing redirects is for the webhook alone; nothing changes for the
    requests every existing install already makes."""
    session = _FakeSession(_FakeResp(200, []))
    await _client(session).async_get_alarm_hubs()
    assert "allow_redirects" not in session.calls[-1][2]


@pytest.mark.parametrize("pin", ["9" * 5000, "12345", "\u0663", "-1", "3.0"])
def test_a_pin_that_is_not_a_small_number_is_not_read_as_one(pin):
    """``int`` raises on a long enough run of digits, and that ended the socket."""
    frame = alarm_hub_event_frame(_HUB_EVENT.replace('"3"', f'"{pin}"'))

    assert "alarmHub" not in frame["item"]
    assert frame["event"]["pin"] is None


def test_a_devices_frame_too_deep_to_parse_is_dropped_not_raised():
    assert alarm_hub_frame("[" * 100_000) is None


async def test_a_frame_too_deep_to_parse_does_not_end_the_subscription(caplog):
    """With debug logging on, every frame is parsed once more for the log."""
    session = _WSFakeSession([_text("[" * 100_000), _text(_HUB_EVENT)])
    frames = []

    with caplog.at_level(logging.DEBUG, logger=api.__name__):
        await _client(session).async_subscribe_events(frames.append)

    assert len(frames) == 1


async def test_a_refusal_by_close_code_is_asked_again_after_an_hour(freezer):
    """A console that is still starting can close with 4500.

    That is not a feed it does not serve, and believing it for good left the
    older feed in use until the integration was reloaded.
    """
    session = _WSFakeSession([_text('{"item": {"modelKey": "linkstation"}}')])
    real_connect = session.ws_connect

    def ws_connect(url, **kw):
        if "/subscribe/updates" in url:
            session.connect_calls.append((url, kw))
            return _FakeWS([], close_code=4500)
        return real_connect(url, **kw)

    session.ws_connect = ws_connect
    client = _client(session)

    await client.async_subscribe_devices(lambda _f: None)
    await client.async_subscribe_devices(lambda _f: None)
    freezer.tick(3601)
    await client.async_subscribe_devices(lambda _f: None)

    assert [url.rsplit("/", 1)[-1] for url, _ in session.connect_calls] == [
        "updates?modelKeys=linkStation",
        "devices",
        "devices",
        "updates?modelKeys=linkStation",
        "devices",
    ]

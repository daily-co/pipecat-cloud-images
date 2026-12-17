"""How ``/ws`` closes a session's websocket once its bot is done.

Served by uvicorn, as in the image, to a real websocket client, since what is
pinned is what the peer sees on the wire. Without a close from the app,
uvicorn drops the connection with no close frame when the handler returns, and
the peer sees an abnormal closure (1006).

* **A bot that returns without closing:** the peer gets 1000.
* **A bot that closes the websocket itself** keeps its code, and nothing
  closes it a second time, even when the bot raises afterwards.
* **A bot that raises:** the peer gets 1011 with a fixed reason that carries
  none of the exception's text, and the exception is logged, not raised, as
  before. An exception that reaches the handler from the app itself also
  closes with 1011, and is still raised for the server to log.
* **A peer that leaves first:** the session ends without an error.
"""

import asyncio
import socket
import sys
import threading
import time
import types
from contextlib import suppress
from functools import wraps

import pytest
import uvicorn
from starlette.websockets import WebSocket, WebSocketDisconnect, WebSocketState
from uvicorn.protocols.utils import ClientDisconnected
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect

if "bot" not in sys.modules:
    _stub = types.ModuleType("bot")

    async def _noop_bot(args):
        return None

    _stub.bot = _noop_bot
    sys.modules["bot"] = _stub

import app  # noqa: E402

SECRET = "secret-detail-from-the-session"
HEADERS = {"X-Daily-Session-Id": "s1"}
TIMEOUT = 5


def sync(fn):
    """Run a coroutine test body. This repo has no pytest-asyncio plugin."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


def _wait_until(predicate, what):
    deadline = time.monotonic() + TIMEOUT
    while not predicate():
        if time.monotonic() > deadline:
            pytest.fail(f"timed out waiting for {what}")
        time.sleep(0.01)


class _Recorder:
    """Wraps the image's ASGI app, recording each websocket session's close
    messages and any exception its handler raised to the server."""

    def __init__(self, asgi_app):
        self._app = asgi_app
        self.closes = []
        self.errors = []
        self.done = threading.Event()

    async def __call__(self, scope, receive, send):
        if scope["type"] != "websocket":
            await self._app(scope, receive, send)
            return

        async def recording_send(message):
            if message["type"] == "websocket.close":
                self.closes.append(message)
            await send(message)

        try:
            await self._app(scope, receive, recording_send)
        except BaseException as e:
            self.errors.append(e)
            raise
        finally:
            self.done.set()


# "auto" is the image's: its server leaves the choice to uvicorn. The sans-I/O
# protocol fails a close differently once the peer has gone, and is pinned too
# so a uvicorn that switches its default changes nothing here.
@pytest.fixture(params=["auto", "websockets-sansio"])
def server(request):
    """uvicorn serving the image's app on a free port, in a thread of its own."""
    recorder = _Recorder(app.server_config.app)
    config = uvicorn.Config(
        recorder,
        host="127.0.0.1",
        port=0,
        ws=request.param,
        lifespan="off",
        log_level="warning",
        timeout_graceful_shutdown=1,
    )
    srv = uvicorn.Server(config)
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    _wait_until(lambda: srv.started, "the server to start")
    port = srv.servers[0].sockets[0].getsockname()[1]
    recorder.url = f"ws://127.0.0.1:{port}/ws"
    recorder.server = srv
    yield recorder
    srv.should_exit = True
    thread.join(TIMEOUT)


@pytest.fixture
def logs():
    lines = []
    sink = app.logger.add(lambda m: lines.append(m.record["message"]), level="DEBUG")
    yield lines
    app.logger.remove(sink)


@pytest.fixture
def release():
    """Lets a bot that waits return; set on teardown, so none outlives its test."""
    event = threading.Event()
    yield event
    event.set()


async def _wait_for(event):
    while not event.is_set():
        await asyncio.sleep(0.01)


def _session(server):
    """Run a session to its end: what the peer received, and its close."""
    received = []
    with connect(server.url, additional_headers=HEADERS, open_timeout=TIMEOUT) as client:
        try:
            while True:
                received.append(client.recv(timeout=TIMEOUT))
        except ConnectionClosed as e:
            close = e.rcvd
    assert server.done.wait(TIMEOUT), "the handler never returned"
    # No close frame is what a client reports as 1006.
    return received, (close.code, close.reason) if close else (1006, "")


class TestABotThatReturnsWithoutClosing:
    def test_the_peer_gets_a_normal_close(self, server, monkeypatch):
        async def bot(args):
            await args.websocket.send_text("hello")

        monkeypatch.setattr(app, "bot", bot)

        received, close = _session(server)

        assert received == ["hello"]
        assert close == (1000, "")
        assert server.errors == []

    def test_a_bot_that_never_touches_the_websocket(self, server, monkeypatch):
        async def bot(args):
            return None

        monkeypatch.setattr(app, "bot", bot)

        assert _session(server) == ([], (1000, ""))


class TestABotThatClosesItself:
    @pytest.mark.parametrize("then_raises", [False, True])
    def test_its_own_code_reaches_the_peer_once(self, server, monkeypatch, then_raises):
        async def bot(args):
            await args.websocket.close(code=4001, reason="Bot closed")
            if then_raises:
                raise RuntimeError(SECRET)

        monkeypatch.setattr(app, "bot", bot)

        _, close = _session(server)

        assert close == (4001, "Bot closed")
        assert [m["code"] for m in server.closes] == [4001]
        assert server.errors == []


class TestABotThatRaises:
    def test_the_peer_gets_an_error_close_without_the_exception_text(
        self, server, monkeypatch, logs
    ):
        async def bot(args):
            await args.websocket.send_text("hello")
            raise RuntimeError(SECRET)

        monkeypatch.setattr(app, "bot", bot)

        received, close = _session(server)

        assert received == ["hello"]
        assert close == (1011, "Bot error")
        assert SECRET not in close[1]
        # Logged and not raised, as before.
        assert f"Exception running bot(): {SECRET}" in logs
        assert server.errors == []

    def test_an_error_from_the_app_itself_closes_and_is_still_raised(self, server, monkeypatch):
        async def failing_run_bot(args, transport_type=None):
            raise RuntimeError(SECRET)

        monkeypatch.setattr(app, "run_bot", failing_run_bot)

        _, close = _session(server)

        assert close == (1011, "Bot error")
        assert [str(e) for e in server.errors] == [SECRET]


class TestAPeerThatLeavesFirst:
    @pytest.mark.parametrize("bot_raises", [False, True])
    @pytest.mark.parametrize("how", ["close frame", "dropped connection"])
    def test_the_session_ends_without_an_error(
        self, server, monkeypatch, release, logs, how, bot_raises
    ):
        # The bot never reads, so the app has not seen the peer go when it
        # comes to close.
        async def bot(args):
            await _wait_for(release)
            if bot_raises:
                raise RuntimeError(SECRET)

        monkeypatch.setattr(app, "bot", bot)

        client = connect(server.url, additional_headers=HEADERS, open_timeout=TIMEOUT)
        if how == "close frame":
            client.close()
        else:
            client.socket.shutdown(socket.SHUT_RDWR)
        _wait_until(lambda: not server.server.server_state.connections, "the server to see it")
        release.set()

        assert server.done.wait(TIMEOUT), "the handler never returned"
        assert server.errors == []
        assert (f"Exception running bot(): {SECRET}" in logs) == bot_raises
        with suppress(Exception):
            client.close()

    def test_a_bot_that_read_the_close_sends_none_back(self, server, monkeypatch):
        async def bot(args):
            with suppress(WebSocketDisconnect):
                while True:
                    await args.websocket.receive_text()

        monkeypatch.setattr(app, "bot", bot)

        with connect(server.url, additional_headers=HEADERS, open_timeout=TIMEOUT) as client:
            client.close()

        assert server.done.wait(TIMEOUT), "the handler never returned"
        assert server.closes == []
        assert server.errors == []


class TestTheCloseItself:
    @sync
    async def test_a_peer_gone_mid_close_does_not_raise(self):
        sent = []

        async def receive():
            raise AssertionError("the close must not read")

        async def send(message):
            sent.append(message)
            raise ClientDisconnected()

        ws = WebSocket({"type": "websocket"}, receive, send)
        ws.application_state = ws.client_state = WebSocketState.CONNECTED

        await app._close_finished_websocket(ws, 1000)

        assert [m["type"] for m in sent] == ["websocket.close"]

    @pytest.mark.parametrize(
        "application_state, client_state",
        [
            (WebSocketState.DISCONNECTED, WebSocketState.CONNECTED),
            (WebSocketState.CONNECTED, WebSocketState.DISCONNECTED),
        ],
    )
    @sync
    async def test_a_websocket_either_side_has_closed_is_left_alone(
        self, application_state, client_state
    ):
        async def unused(*_):
            raise AssertionError("nothing must be sent or read")

        ws = WebSocket({"type": "websocket"}, unused, unused)
        ws.application_state = application_state
        ws.client_state = client_state
        # Starlette refuses a second close itself, and the error it raises is
        # one the close is allowed to swallow, so the call is what is pinned.
        closes = []

        async def close(code=1000, reason=None):
            closes.append(code)

        ws.close = close

        await app._close_finished_websocket(ws, 1000)

        assert closes == []

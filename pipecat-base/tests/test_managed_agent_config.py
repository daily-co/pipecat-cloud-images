"""A session can carry a configuration for the agent, delivered at its start.

Pipecat Cloud delivers it the same ways it delivers a session's flow, and the
bot reads it as ``runner_args.managed_agent_config``:

* on ``/bot``, in an envelope ``{"body": ..., "managed_agent_config": ...}``
  marked ``X-Pcc-Start-Envelope: managed-agent-config-1``;
* on ``/ws``, in a file in ``PCC_SESSION_FILES_DIR`` that
  ``X-Pcc-Managed-Agent-Config-File`` names;
* on SmallWebRTC, by waiting beside the session body between ``/bot`` and the
  later ``/api/offer`` request that runs the bot.

The properties pinned here:

* **The configuration reaches the bot**, and the attribute is always there,
  ``None`` when the session carries none.
* **A configuration that cannot be read refuses the session** before ``bot()``
  runs, with the flow's rules: only the named file, only inside the directory.
* **A session carries a flow or a configuration, never both.**
* **Flows are unchanged**, and the configuration is never logged.
"""

import asyncio
import os
import sys
import types
from functools import wraps
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


def sync(fn):
    """Run a coroutine test body. This repo has no pytest-asyncio plugin."""

    @wraps(fn)
    def wrapper(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return wrapper


if "bot" not in sys.modules:
    _stub = types.ModuleType("bot")

    async def _noop_bot(args):
        return None

    _stub.bot = _noop_bot
    sys.modules["bot"] = _stub

import app  # noqa: E402

CONFIG = '{"version": 1, "config": {"prompt": "secret-prompt"}}'
FLOW = "initial_node: greet\nnodes:\n  greet:\n    task_messages: []\n"
MARKER = "managed-agent-config-1"
SID = "9b3f6f0e-2c7a-4d1e-9f61-0d5c1e2a7b44"
NAME = f"{SID}.managed-agent-config"
FLOW_NAME = f"{SID}.flow"
HEADER = "X-Pcc-Managed-Agent-Config-File"
FLOW_HEADER = "X-Pcc-Flow-Config-File"


@pytest.fixture(autouse=True)
def _clean_globals():
    # Everything the SmallWebRTC path stashes, so a test that leaves one
    # behind cannot seed the next one.
    keys = (
        app._BUDGET_KEY,
        app._FLOW_CONFIG_KEY,
        app._MANAGED_AGENT_CONFIG_KEY,
        "pipecat_session_body",
    )
    for key in keys:
        app.GLOBALS.pop(key, None)
    yield
    for key in keys:
        app.GLOBALS.pop(key, None)


@pytest.fixture
def volume(tmp_path, monkeypatch):
    monkeypatch.setenv(app._SESSION_FILES_DIR_ENV, str(tmp_path))
    return tmp_path


@pytest.fixture
def captured(monkeypatch):
    """Capture the session arguments a handler hands to run_bot."""
    seen = {}

    async def fake_run_bot(args, transport_type=None):
        seen["args"] = args
        seen["transport_type"] = transport_type

    monkeypatch.setattr(app, "run_bot", fake_run_bot)
    return seen


@pytest.fixture
def logs():
    lines = []
    sink = app.logger.add(lambda message: lines.append(str(message)), level="DEBUG")
    yield lines
    app.logger.remove(sink)


def _open_fds():
    """Descriptors this process holds, where the platform can list them."""
    for fd_dir in ("/proc/self/fd", "/dev/fd"):
        if os.path.isdir(fd_dir):
            return len(os.listdir(fd_dir))
    pytest.skip("no descriptor listing on this platform")


def _connect(headers=None):
    with TestClient(app.app).websocket_connect("/ws", headers=headers or {}):
        pass


class TestTheWebsocketConfigReachesTheBot:
    def test_from_the_named_file(self, volume, captured, logs):
        (volume / NAME).write_text(CONFIG, encoding="utf-8")
        _connect({HEADER: NAME, "X-Daily-Session-Id": "s1"})
        args = captured["args"]
        assert args.managed_agent_config == CONFIG
        assert args.flow_config is None
        assert not any("secret-prompt" in line for line in logs)

    def test_no_header_means_no_config(self, volume, captured):
        # Also every handshake from a platform that predates this.
        _connect({"X-Daily-Session-Id": "s1"})
        assert captured["args"].managed_agent_config is None

    def test_a_flow_session_is_unchanged_and_carries_no_config(self, volume, captured):
        (volume / FLOW_NAME).write_text(FLOW, encoding="utf-8")
        _connect({FLOW_HEADER: FLOW_NAME, "X-Daily-Session-Id": "s1"})
        args = captured["args"]
        assert args.flow_config == FLOW
        assert args.managed_agent_config is None

    def test_non_ascii_text_round_trips(self, volume, captured):
        config = '{"prompt": "ありがとう 😀"}'
        (volume / NAME).write_text(config, encoding="utf-8")
        _connect({HEADER: NAME})
        assert captured["args"].managed_agent_config == config

    def test_a_config_at_the_size_cap_round_trips(self, volume, captured):
        config = '{"prompt": "' + "x" * (1024 * 1024 - 20) + '"}'
        assert len(config.encode()) > 256 * 1024
        (volume / NAME).write_text(config, encoding="utf-8")
        _connect({HEADER: NAME})
        assert captured["args"].managed_agent_config == config


class TestAWebsocketConfigThatCannotBeReadRefusesTheSession:
    def _refused(self, headers, captured, logs):
        with pytest.raises(WebSocketDisconnect) as exc:
            _connect(headers)
        # TestClient hands the close message back verbatim. Under uvicorn the
        # sidecar sees a 403 and no code, so this pins the refusal, not 1011.
        assert exc.value.code == 1011
        assert "args" not in captured, "bot() must never run"
        assert any("Refusing websocket session" in line for line in logs)
        assert not any("secret-prompt" in line for line in logs)

    def test_a_missing_file(self, volume, captured, logs):
        self._refused({HEADER: NAME}, captured, logs)
        assert any(HEADER in line for line in logs)

    @pytest.mark.parametrize("content", [b"", b"\n", b"  \n\t \n"])
    def test_an_empty_or_blank_file(self, content, volume, captured, logs):
        (volume / NAME).write_bytes(content)
        self._refused({HEADER: NAME}, captured, logs)

    def test_a_directory_at_the_name(self, volume, captured, logs):
        (volume / NAME).mkdir()
        before = _open_fds()
        self._refused({HEADER: NAME}, captured, logs)
        assert _open_fds() <= before, "the refusal leaked a descriptor"

    def test_a_fifo_at_the_name_is_refused_without_blocking(self, volume, captured, logs):
        # Opened blocking, a FIFO with no writer would hold the event loop.
        os.mkfifo(volume / NAME)
        self._refused({HEADER: NAME}, captured, logs)

    def test_a_file_that_is_not_utf8(self, volume, captured, logs):
        (volume / NAME).write_bytes(b"\xff\xfe secret-prompt")
        self._refused({HEADER: NAME}, captured, logs)

    def test_no_configured_directory(self, monkeypatch, captured, logs):
        monkeypatch.delenv(app._SESSION_FILES_DIR_ENV, raising=False)
        self._refused({HEADER: NAME}, captured, logs)

    @pytest.mark.parametrize(
        "name",
        [
            "",
            ".",
            "..",
            "../secret.managed-agent-config",
            "sub/secret.managed-agent-config",
            "/etc/passwd",
            "a\\b.managed-agent-config",
        ],
    )
    def test_anything_but_a_bare_filename(self, name, volume, captured, logs, tmp_path_factory):
        # Put a readable file where each escape would land, so a refusal is
        # the only way the test passes.
        outside = tmp_path_factory.mktemp("outside")
        (outside / "secret.managed-agent-config").write_text(CONFIG)
        (volume / "sub").mkdir()
        (volume / "sub" / "secret.managed-agent-config").write_text(CONFIG)
        self._refused({HEADER: name}, captured, logs)

    def test_a_symlink_is_not_followed(self, volume, captured, logs, tmp_path_factory):
        outside = tmp_path_factory.mktemp("outside") / "elsewhere.managed-agent-config"
        outside.write_text(CONFIG)
        os.symlink(outside, volume / NAME)
        self._refused({HEADER: NAME}, captured, logs)

    def test_a_handshake_naming_both_files(self, volume, captured, logs):
        # Both readable, so naming both is the only reason to refuse.
        (volume / NAME).write_text(CONFIG, encoding="utf-8")
        (volume / FLOW_NAME).write_text(FLOW, encoding="utf-8")
        self._refused({HEADER: NAME, FLOW_HEADER: FLOW_NAME}, captured, logs)

    def test_the_refusal_is_attributed_to_its_session(self, volume, captured):
        records = []
        sink = app.logger.add(lambda m: records.append(m.record), level="ERROR")
        try:
            with pytest.raises(WebSocketDisconnect):
                _connect({HEADER: NAME, "X-Daily-Session-Id": "s-42"})
        finally:
            app.logger.remove(sink)
        assert any(r["extra"].get("session_id") == "s-42" for r in records)


class TestReadSessionFile:
    def test_the_error_names_the_file_not_the_config(self, volume):
        (volume / NAME).write_bytes(b"\xff secret-prompt")
        with pytest.raises(app._SessionFileError) as exc:
            app._read_session_file(NAME)
        assert NAME in str(exc.value)
        assert "secret-prompt" not in str(exc.value)
        # Neither chain: a decode error carries the bytes it failed on.
        assert exc.value.__cause__ is None
        assert exc.value.__context__ is None

    def test_the_flow_reader_reads_through_it(self, volume):
        (volume / FLOW_NAME).write_text(FLOW, encoding="utf-8")
        assert app._read_flow_config_file(FLOW_NAME) == FLOW


class TestSplitStartEnvelope:
    """Separating the session body from the configuration."""

    def test_a_marked_body_splits(self):
        envelope = {"body": {"user": "alice"}, "managed_agent_config": CONFIG}
        assert app._split_start_envelope(envelope, MARKER) == ({"user": "alice"}, None, CONFIG)

    def test_a_flow_envelope_is_unchanged(self):
        envelope = {"body": {"user": "alice"}, "flow_config": FLOW}
        assert app._split_start_envelope(envelope, "1") == ({"user": "alice"}, FLOW, None)

    def test_an_unmarked_body_shaped_like_an_envelope_is_left_alone(self):
        lookalike = {"body": {"real": "payload"}, "managed_agent_config": "nope"}
        assert app._split_start_envelope(lookalike, None) == (lookalike, None, None)

    @pytest.mark.parametrize(
        "body",
        [
            {"managed_agent_config": CONFIG},
            {"body": {"a": 1}},
            # A flow envelope under this marker is missing its half too.
            {"body": {"a": 1}, "flow_config": FLOW},
            {},
        ],
    )
    def test_a_marked_body_missing_a_half_is_refused(self, body):
        with pytest.raises(HTTPException) as excinfo:
            app._split_start_envelope(body, MARKER)
        assert excinfo.value.status_code == 400

    def test_a_flow_marker_does_not_read_a_config(self):
        # The marker decides which key is read, so a config envelope marked as
        # a flow one is missing its flow.
        with pytest.raises(HTTPException) as excinfo:
            app._split_start_envelope({"body": {}, "managed_agent_config": CONFIG}, "1")
        assert excinfo.value.status_code == 400

    @pytest.mark.parametrize("marker", [MARKER, "1"])
    def test_an_envelope_naming_both_is_refused(self, marker):
        envelope = {"body": {}, "flow_config": FLOW, "managed_agent_config": CONFIG}
        with pytest.raises(HTTPException) as excinfo:
            app._split_start_envelope(envelope, marker)
        assert excinfo.value.status_code == 400

    @pytest.mark.parametrize("marker", ["99", "2", "managed-agent-config-2", ""])
    def test_an_unknown_envelope_version_is_still_refused(self, marker):
        envelope = {"body": {}, "managed_agent_config": CONFIG}
        with pytest.raises(HTTPException) as excinfo:
            app._split_start_envelope(envelope, marker)
        assert excinfo.value.status_code == 400

    @pytest.mark.parametrize("config", [None, "", " \n\t", 42, {"version": 1}])
    def test_a_config_that_is_not_text_is_refused(self, config):
        with pytest.raises(HTTPException) as excinfo:
            app._split_start_envelope({"body": {}, "managed_agent_config": config}, MARKER)
        assert excinfo.value.status_code == 400


class TestBotRequest:
    """What the /bot handler hands the bot."""

    @sync
    async def test_a_session_carrying_nothing_has_none(self, captured):
        await app.handle_bot_request(body={"user": "alice"}, x_daily_session_id="sess-1")
        args = captured["args"]
        assert args.body == {"user": "alice"}
        assert args.managed_agent_config is None

    @sync
    async def test_a_config_reaches_the_session_arguments(self, captured, logs):
        await app.handle_bot_request(
            body={"body": {"user": "alice"}, "managed_agent_config": CONFIG},
            x_daily_session_id="sess-1",
            x_pcc_start_envelope=MARKER,
        )
        args = captured["args"]
        # The bot gets its own body, not the envelope around it.
        assert args.body == {"user": "alice"}
        assert args.managed_agent_config == CONFIG
        assert args.flow_config is None
        assert not any("secret-prompt" in line for line in logs)

    @sync
    async def test_a_daily_session_carries_the_config_too(self, captured):
        await app.handle_bot_request(
            body={"body": {}, "managed_agent_config": CONFIG},
            x_daily_room_url="https://example.daily.co/room",
            x_daily_room_token="token",
            x_daily_session_id="sess-1",
            x_pcc_start_envelope=MARKER,
        )
        args = captured["args"]
        assert args.room_url == "https://example.daily.co/room"
        assert args.managed_agent_config == CONFIG

    @sync
    async def test_a_flow_session_is_unchanged_and_carries_no_config(self, captured):
        await app.handle_bot_request(
            body={"body": {"user": "alice"}, "flow_config": FLOW},
            x_daily_session_id="sess-1",
            x_pcc_start_envelope="1",
        )
        args = captured["args"]
        assert args.body == {"user": "alice"}
        assert args.flow_config == FLOW
        assert args.managed_agent_config is None

    @sync
    async def test_an_envelope_naming_both_never_reaches_the_bot(self, captured):
        with pytest.raises(HTTPException):
            await app.handle_bot_request(
                body={"body": {}, "flow_config": FLOW, "managed_agent_config": CONFIG},
                x_daily_session_id="sess-1",
                x_pcc_start_envelope=MARKER,
            )
        assert "args" not in captured


class TestAttachManagedAgentConfig:
    """Why the configuration is assigned rather than passed to the constructor."""

    def test_assigning_works_without_the_field_on_the_class(self):
        args = SimpleNamespace(session_id="s", body=None)
        app._attach_managed_agent_config(args, CONFIG)
        assert args.managed_agent_config == CONFIG

    def test_the_attribute_is_readable_even_when_none_was_sent(self):
        args = SimpleNamespace(session_id="s", body=None)
        app._attach_managed_agent_config(args, None)
        assert args.managed_agent_config is None

    def test_every_session_arguments_type_takes_it(self):
        # The installed pipecat-ai's own classes, whichever release it is: the
        # attribute is assigned after construction on every type a handler
        # builds.
        from pipecatcloud.agent import SmallWebRTCSessionArguments

        built = [
            app.pcc_pipecat_compat.build(app.PipecatSessionArguments, session_id="s", body={}),
            app.pcc_pipecat_compat.build(
                app.DailySessionArguments, session_id="s", room_url="u", token="t", body={}
            ),
            app.pcc_pipecat_compat.build(
                app.WebSocketSessionArguments, session_id="s", websocket=None, body={}
            ),
            app.pcc_pipecat_compat.build(
                SmallWebRTCSessionArguments, session_id="s", webrtc_connection=None, body={}
            ),
        ]
        for args in built:
            app._attach_managed_agent_config(args, CONFIG)
            assert args.managed_agent_config == CONFIG


class _WaitingManager:
    async def wait_for_webrtc(self):
        return None

    def cancel_timeout(self):
        return None

    def complete_session(self):
        return None


class TestSmallWebRTCDetour:
    """The bot runs from a later request that never saw the /bot request."""

    @sync
    async def test_the_config_waits_with_the_session_body(self, monkeypatch):
        monkeypatch.setitem(app.GLOBALS, "session_manager", _WaitingManager())
        args = app.pcc_pipecat_compat.build(
            app.PipecatSessionArguments, session_id="sess-1", body={"u": 1}
        )
        app._attach_flow_config(args, None)
        app._attach_managed_agent_config(args, CONFIG)

        await app.run_bot(args, "webrtc")

        assert app.GLOBALS["pipecat_session_body"] == {"u": 1}
        assert app.GLOBALS[app._MANAGED_AGENT_CONFIG_KEY] == CONFIG
        assert app.GLOBALS[app._FLOW_CONFIG_KEY] is None

    @sync
    async def test_the_offer_side_collects_the_config_and_clears_it(self, monkeypatch):
        from pipecatcloud.agent import SmallWebRTCSessionArguments

        captured = {}

        async def fake_run_with_budget(args):
            captured["args"] = args

        monkeypatch.setattr(
            app, "SmallWebRTCSessionArguments", SmallWebRTCSessionArguments, raising=False
        )
        monkeypatch.setattr(app, "_run_bot_with_budget", fake_run_with_budget)
        monkeypatch.setitem(app.GLOBALS, "session_manager", _WaitingManager())
        monkeypatch.setitem(app.GLOBALS, "pipecat_session_body", {"u": 1})
        monkeypatch.setitem(app.GLOBALS, app._FLOW_CONFIG_KEY, None)
        monkeypatch.setitem(app.GLOBALS, app._MANAGED_AGENT_CONFIG_KEY, CONFIG)

        args = app.pcc_pipecat_compat.build(
            SmallWebRTCSessionArguments, session_id="sess-1", webrtc_connection=None, body=None
        )
        await app.run_bot(args)

        assert captured["args"].managed_agent_config == CONFIG
        assert captured["args"].flow_config is None
        assert captured["args"].body == {"u": 1}
        # Cleared when the session ends, so the next session on this pod starts
        # with none.
        assert app.GLOBALS[app._MANAGED_AGENT_CONFIG_KEY] is None
        assert app.GLOBALS["pipecat_session_body"] is None

    @sync
    async def test_an_offer_with_nothing_stashed_has_none(self, monkeypatch):
        # A session that builds its own arguments and never had a /bot
        # request still finds the attribute.
        from pipecatcloud.agent import SmallWebRTCSessionArguments

        captured = {}

        async def fake_run_with_budget(args):
            captured["args"] = args

        monkeypatch.setattr(
            app, "SmallWebRTCSessionArguments", SmallWebRTCSessionArguments, raising=False
        )
        monkeypatch.setattr(app, "_run_bot_with_budget", fake_run_with_budget)
        monkeypatch.setitem(app.GLOBALS, "session_manager", _WaitingManager())

        args = app.pcc_pipecat_compat.build(
            SmallWebRTCSessionArguments, session_id="sess-1", webrtc_connection=None, body=None
        )
        await app.run_bot(args)

        assert captured["args"].managed_agent_config is None

    @sync
    async def test_a_connection_that_never_arrives_leaves_nothing_behind(self, monkeypatch):
        class _Manager:
            async def wait_for_webrtc(self):
                raise TimeoutError("no offer arrived")

            def complete_session(self):
                return None

        monkeypatch.setitem(app.GLOBALS, "session_manager", _Manager())
        args = app.pcc_pipecat_compat.build(
            app.PipecatSessionArguments, session_id="sess-1", body={"u": 1}
        )
        app._attach_flow_config(args, None)
        app._attach_managed_agent_config(args, CONFIG)

        with pytest.raises(TimeoutError):
            await app.run_bot(args, "webrtc")

        assert app.GLOBALS[app._MANAGED_AGENT_CONFIG_KEY] is None
        assert app.GLOBALS["pipecat_session_body"] is None

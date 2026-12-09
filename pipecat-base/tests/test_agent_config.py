"""A session can carry a configuration for the agent, delivered at its start.

Pipecat Cloud delivers it the same ways it delivers a session's flow, and the
bot reads it as ``runner_args.agent_config``:

* on ``/bot``, in an envelope ``{"body": ..., "agent_config": ...}``
  marked ``X-Pcc-Start-Envelope: agent-config-1``;
* on ``/ws``, in a file in ``PCC_SESSION_FILES_DIR`` that
  ``X-Pcc-Agent-Config-File`` names;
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
MARKER = "agent-config-1"
SID = "9b3f6f0e-2c7a-4d1e-9f61-0d5c1e2a7b44"
NAME = f"{SID}.agent-config"
FLOW_NAME = f"{SID}.flow"
HEADER = "X-Pcc-Agent-Config-File"
FLOW_HEADER = "X-Pcc-Flow-Config-File"


@pytest.fixture(autouse=True)
def _clean_globals():
    # Everything the SmallWebRTC path stashes, so a test that leaves one
    # behind cannot seed the next one.
    keys = (app._BUDGET_KEY, app._WEBRTC_STASH_KEY)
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
        assert args.agent_config == CONFIG
        assert args.flow_config is None
        assert not any("secret-prompt" in line for line in logs)

    def test_no_header_means_no_config(self, volume, captured):
        # Also every handshake from a platform that predates this.
        _connect({"X-Daily-Session-Id": "s1"})
        assert captured["args"].agent_config is None

    def test_a_flow_session_is_unchanged_and_carries_no_config(self, volume, captured):
        (volume / FLOW_NAME).write_text(FLOW, encoding="utf-8")
        _connect({FLOW_HEADER: FLOW_NAME, "X-Daily-Session-Id": "s1"})
        args = captured["args"]
        assert args.flow_config == FLOW
        assert args.agent_config is None

    def test_non_ascii_text_round_trips(self, volume, captured):
        config = '{"prompt": "ありがとう 😀"}'
        (volume / NAME).write_text(config, encoding="utf-8")
        _connect({HEADER: NAME})
        assert captured["args"].agent_config == config

    def test_a_config_at_the_size_cap_round_trips(self, volume, captured):
        config = '{"prompt": "' + "x" * (1024 * 1024 - 20) + '"}'
        assert len(config.encode()) > 256 * 1024
        (volume / NAME).write_text(config, encoding="utf-8")
        _connect({HEADER: NAME})
        assert captured["args"].agent_config == config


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
            "../secret.agent-config",
            "sub/secret.agent-config",
            "/etc/passwd",
            "a\\b.agent-config",
        ],
    )
    def test_anything_but_a_bare_filename(self, name, volume, captured, logs, tmp_path_factory):
        # Put a readable file where each escape would land, so a refusal is
        # the only way the test passes.
        outside = tmp_path_factory.mktemp("outside")
        (outside / "secret.agent-config").write_text(CONFIG)
        (volume / "sub").mkdir()
        (volume / "sub" / "secret.agent-config").write_text(CONFIG)
        self._refused({HEADER: name}, captured, logs)

    def test_a_symlink_is_not_followed(self, volume, captured, logs, tmp_path_factory):
        outside = tmp_path_factory.mktemp("outside") / "elsewhere.agent-config"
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
        envelope = {"body": {"user": "alice"}, "agent_config": CONFIG}
        assert app._split_start_envelope(envelope, MARKER) == ({"user": "alice"}, None, CONFIG)

    def test_a_flow_envelope_is_unchanged(self):
        envelope = {"body": {"user": "alice"}, "flow_config": FLOW}
        assert app._split_start_envelope(envelope, "1") == ({"user": "alice"}, FLOW, None)

    def test_an_unmarked_body_shaped_like_an_envelope_is_left_alone(self):
        lookalike = {"body": {"real": "payload"}, "agent_config": "nope"}
        assert app._split_start_envelope(lookalike, None) == (lookalike, None, None)

    @pytest.mark.parametrize(
        "body",
        [
            {"agent_config": CONFIG},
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
            app._split_start_envelope({"body": {}, "agent_config": CONFIG}, "1")
        assert excinfo.value.status_code == 400

    @pytest.mark.parametrize("marker", [MARKER, "1"])
    def test_an_envelope_naming_both_is_refused(self, marker):
        envelope = {"body": {}, "flow_config": FLOW, "agent_config": CONFIG}
        with pytest.raises(HTTPException) as excinfo:
            app._split_start_envelope(envelope, marker)
        assert excinfo.value.status_code == 400
        assert excinfo.value.detail == (
            "start envelope names 'flow_config' and 'agent_config'; a session carries one"
        )

    def test_any_two_slots_are_refused_whichever_the_marker_names(self, monkeypatch):
        # Counted, not "all of them": a third slot must not let two through.
        slots = {**app._START_ENVELOPE_SLOTS, "third-1": "third_slot"}
        monkeypatch.setattr(app, "_START_ENVELOPE_SLOTS", slots)
        envelope = {"body": {}, "agent_config": CONFIG, "third_slot": "x"}
        with pytest.raises(HTTPException) as excinfo:
            app._split_start_envelope(envelope, MARKER)
        assert excinfo.value.status_code == 400

    @pytest.mark.parametrize("marker", ["99", "2", "agent-config-2", ""])
    def test_an_unknown_envelope_version_is_still_refused(self, marker):
        envelope = {"body": {}, "agent_config": CONFIG}
        with pytest.raises(HTTPException) as excinfo:
            app._split_start_envelope(envelope, marker)
        assert excinfo.value.status_code == 400

    @pytest.mark.parametrize("config", [None, "", " \n\t", 42, {"version": 1}])
    def test_a_config_that_is_not_text_is_refused(self, config):
        with pytest.raises(HTTPException) as excinfo:
            app._split_start_envelope({"body": {}, "agent_config": config}, MARKER)
        assert excinfo.value.status_code == 400


class TestBotRequest:
    """What the /bot handler hands the bot."""

    @sync
    async def test_a_session_carrying_nothing_has_none(self, captured):
        await app.handle_bot_request(body={"user": "alice"}, x_daily_session_id="sess-1")
        args = captured["args"]
        assert args.body == {"user": "alice"}
        assert args.agent_config is None

    @sync
    async def test_a_config_reaches_the_session_arguments(self, captured, logs):
        await app.handle_bot_request(
            body={"body": {"user": "alice"}, "agent_config": CONFIG},
            x_daily_session_id="sess-1",
            x_pcc_start_envelope=MARKER,
        )
        args = captured["args"]
        # The bot gets its own body, not the envelope around it.
        assert args.body == {"user": "alice"}
        assert args.agent_config == CONFIG
        assert args.flow_config is None
        assert not any("secret-prompt" in line for line in logs)

    @sync
    async def test_a_daily_session_carries_the_config_too(self, captured):
        await app.handle_bot_request(
            body={"body": {}, "agent_config": CONFIG},
            x_daily_room_url="https://example.daily.co/room",
            x_daily_room_token="token",
            x_daily_session_id="sess-1",
            x_pcc_start_envelope=MARKER,
        )
        args = captured["args"]
        assert args.room_url == "https://example.daily.co/room"
        assert args.agent_config == CONFIG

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
        assert args.agent_config is None

    @sync
    async def test_an_envelope_naming_both_never_reaches_the_bot(self, captured):
        with pytest.raises(HTTPException):
            await app.handle_bot_request(
                body={"body": {}, "flow_config": FLOW, "agent_config": CONFIG},
                x_daily_session_id="sess-1",
                x_pcc_start_envelope=MARKER,
            )
        assert "args" not in captured


class TestAttachAgentConfig:
    """Why the configuration is assigned rather than passed to the constructor."""

    def test_assigning_works_without_the_field_on_the_class(self):
        args = SimpleNamespace(session_id="s", body=None)
        app._attach_agent_config(args, CONFIG)
        assert args.agent_config == CONFIG

    def test_the_attribute_is_readable_even_when_none_was_sent(self):
        args = SimpleNamespace(session_id="s", body=None)
        app._attach_agent_config(args, None)
        assert args.agent_config is None

    def test_every_session_arguments_type_takes_it(self):
        # The installed pipecat-ai's own classes, whichever release it is: the
        # attribute is assigned after construction on every type a handler
        # builds. A MoQ session is built only where the installed pipecat-ai
        # and pipecatcloud define its type; elsewhere /bot refuses it first.
        from pipecatcloud.agent import SmallWebRTCSessionArguments

        try:
            from pipecatcloud.agent import MOQSessionArguments
        except ImportError:
            MOQSessionArguments = None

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
        if MOQSessionArguments is not None:
            built.append(
                app.pcc_pipecat_compat.build(
                    MOQSessionArguments,
                    session_id="s",
                    relay_url="https://relay.example/s?token=abcdefgh",
                    namespace="n",
                    participant_id=app.pcc_pipecat_compat.MOQ_BOT_ID,
                    peer_id=app.pcc_pipecat_compat.MOQ_PEER_ID,
                    body={},
                )
            )
        for args in built:
            app._attach_agent_config(args, CONFIG)
            assert args.agent_config == CONFIG


# ------------------------------------------------------------
# SmallWebRTC: the /bot request waits, and its session's offer runs the bot
# ------------------------------------------------------------
CONFIG_A = '{"config": "for session a"}'
CONFIG_B = '{"config": "for session b"}'


@pytest.fixture
def manager(monkeypatch):
    """pipecatcloud's own session manager, so the waits are the real ones."""
    from pipecatcloud import SmallWebRTCSessionManager

    real = SmallWebRTCSessionManager(timeout_seconds=30)
    monkeypatch.setitem(app.GLOBALS, "session_manager", real)
    return real


@pytest.fixture
def offers(monkeypatch):
    """The arguments each offer's bot is run with, in order."""
    from pipecatcloud.agent import SmallWebRTCSessionArguments

    seen = []

    async def fake_run_with_budget(args):
        seen.append(args)

    # app only binds this name when the SmallWebRTC feature is enabled; the
    # branch under test is the same either way.
    monkeypatch.setattr(
        app, "SmallWebRTCSessionArguments", SmallWebRTCSessionArguments, raising=False
    )
    monkeypatch.setattr(app, "_run_bot_with_budget", fake_run_with_budget)
    return seen


@pytest.fixture
def budgets(monkeypatch):
    """The session budget each offer's bot is run under, in order."""
    from pipecatcloud.agent import SmallWebRTCSessionArguments

    seen = []
    read_budget = app._session_budget_seconds

    def recording_read():
        budget = read_budget()
        seen.append(budget)
        return budget

    async def idle_bot(args):
        return None

    monkeypatch.setattr(
        app, "SmallWebRTCSessionArguments", SmallWebRTCSessionArguments, raising=False
    )
    monkeypatch.setattr(app, "_session_budget_seconds", recording_read)
    monkeypatch.setattr(app, "bot", idle_bot)
    return seen


def _webrtc_start(session_id, config, budget=None):
    """A webrtc /bot request carrying an agent configuration, as a task."""
    return asyncio.create_task(
        app.handle_bot_request(
            body={"body": {"for": session_id}, "agent_config": config},
            x_daily_session_id=session_id,
            x_daily_transport_type="webrtc",
            x_pcc_max_session_seconds=budget,
            x_pcc_start_envelope=MARKER,
        )
    )


def _offer(session_id):
    """What /api/offer hands run_bot for a connection."""
    from pipecatcloud.agent import SmallWebRTCSessionArguments

    args = app.pcc_pipecat_compat.build(
        SmallWebRTCSessionArguments, session_id=session_id, webrtc_connection=None, body=None
    )
    return app.run_bot(args)


async def _until_waiting(manager):
    for _ in range(100):
        if manager.is_waiting():
            return
        await asyncio.sleep(0)
    raise AssertionError("the /bot request never started waiting")


def _stash():
    return app.GLOBALS.get(app._WEBRTC_STASH_KEY)


class TestSmallWebRTCDetour:
    """The bot runs from a later request that never saw the /bot request."""

    @sync
    async def test_the_config_waits_for_its_own_offer_and_is_dropped_after(self, manager, offers):
        start = _webrtc_start("sess-a", CONFIG_A)
        await _until_waiting(manager)
        assert _stash() == app._WebRTCStash("sess-a", {"for": "sess-a"}, None, CONFIG_A, None)

        await _offer("sess-a")
        await asyncio.wait_for(start, 5)

        assert offers[0].agent_config == CONFIG_A
        assert offers[0].body == {"for": "sess-a"}
        assert offers[0].flow_config is None
        # Dropped when the session ends, so the pod's next session starts clean.
        assert _stash() is None
        assert not manager.is_waiting()

    @sync
    async def test_a_second_session_cannot_take_the_waiting_ones_place(self, manager, offers, logs):
        # Session A waits for its connection; a /bot request for B arrives.
        start_a = _webrtc_start("sess-a", CONFIG_A)
        await _until_waiting(manager)
        a_stash = _stash()

        with pytest.raises(HTTPException) as refused:
            await _webrtc_start("sess-b", CONFIG_B)
        assert refused.value.status_code == 409
        # Refused without touching A's stash.
        assert _stash() is a_stash
        assert manager.is_waiting()

        await _offer("sess-a")
        await asyncio.wait_for(start_a, 5)

        assert offers[0].agent_config == CONFIG_A
        assert offers[0].body == {"for": "sess-a"}
        assert not any("for session b" in line for line in logs)

    @pytest.mark.parametrize("refused_budget", ["3600", None])
    @sync
    async def test_a_refused_session_leaves_the_waiting_ones_budget(
        self, manager, budgets, refused_budget
    ):
        # The /bot handler sets the budget before anything can refuse the
        # request, so B's refusal comes after it has replaced A's.
        start_a = _webrtc_start("sess-a", CONFIG_A, budget="60")
        await _until_waiting(manager)

        with pytest.raises(HTTPException) as refused:
            await _webrtc_start("sess-b", CONFIG_B, budget=refused_budget)
        assert refused.value.status_code == 409

        await _offer("sess-a")
        await asyncio.wait_for(start_a, 5)

        assert budgets == [60.0]

    @sync
    async def test_a_late_offer_from_an_earlier_session_gets_nothing(
        self, manager, offers, monkeypatch
    ):
        # The pod has moved on to session 2 when an offer for session 1 lands.
        start_2 = _webrtc_start("sess-2", CONFIG_B)
        await _until_waiting(manager)
        cancelled = []
        cancel_timeout = manager.cancel_timeout
        monkeypatch.setattr(
            manager, "cancel_timeout", lambda: cancelled.append(True) or cancel_timeout()
        )

        await _offer("sess-1")

        late = offers[0]
        assert late.agent_config is None
        assert late.flow_config is None
        assert late.body is None
        # Session 2 is untouched: still waiting, its timeout still running,
        # and its stash still its own, even after session 1's bot ended.
        assert cancelled == []
        assert manager.is_waiting()
        assert _stash().session_id == "sess-2"

        await _offer("sess-2")
        await asyncio.wait_for(start_2, 5)
        assert offers[1].agent_config == CONFIG_B
        assert _stash() is None

    @sync
    async def test_the_session_id_is_matched_ignoring_case(self, manager, offers):
        start = _webrtc_start("9B3F6F0E-2C7A-4D1E-9F61-0D5C1E2A7B44", CONFIG_A)
        await _until_waiting(manager)

        await _offer("9b3f6f0e-2c7a-4d1e-9f61-0d5c1e2a7b44")
        await asyncio.wait_for(start, 5)

        assert offers[0].agent_config == CONFIG_A

    @sync
    async def test_a_run_that_names_no_session_still_hands_over(self, manager, offers):
        # Outside Pipecat Cloud, neither request need name a session.
        start = _webrtc_start(None, CONFIG_A)
        await _until_waiting(manager)

        await _offer(None)
        await asyncio.wait_for(start, 5)

        assert offers[0].agent_config == CONFIG_A

    @pytest.mark.parametrize(
        "stashed, offered, matches",
        [
            ("sess-a", "sess-a", True),
            ("SESS-A", "sess-a", True),
            ("sess-a", "sess-b", False),
            ("sess-a", None, False),
            (None, "sess-a", False),
            (None, None, True),
        ],
    )
    def test_which_offers_a_stash_belongs_to(self, stashed, offered, matches):
        assert app._WebRTCStash(stashed, None, None, CONFIG, None).belongs_to(offered) is matches

    @sync
    async def test_an_offer_with_nothing_stashed_has_none(self, manager, offers):
        # A session that builds its own arguments and never had a /bot
        # request still finds the attribute.
        await _offer("sess-1")
        assert offers[0].agent_config is None

    @sync
    async def test_a_connection_that_never_arrives_leaves_nothing_behind(self, monkeypatch):
        from pipecatcloud import SmallWebRTCSessionManager

        monkeypatch.setitem(
            app.GLOBALS, "session_manager", SmallWebRTCSessionManager(timeout_seconds=0)
        )
        with pytest.raises(TimeoutError):
            await _webrtc_start("sess-a", CONFIG_A)
        assert _stash() is None

    @sync
    async def test_a_cancelled_wait_leaves_nothing_behind(self, manager):
        start = _webrtc_start("sess-a", CONFIG_A)
        await _until_waiting(manager)

        start.cancel()
        with pytest.raises(asyncio.CancelledError):
            await start

        assert _stash() is None
        assert not manager.is_waiting()

    @sync
    async def test_ending_a_session_leaves_another_sessions_wait_alone(self, manager):
        # What every complete_session() call goes through, the WhatsApp error
        # exits included.
        start = _webrtc_start("sess-2", CONFIG_B)
        await _until_waiting(manager)

        app._end_webrtc_wait(manager, "sess-1")
        assert manager.is_waiting()
        assert _stash().session_id == "sess-2"

        app._end_webrtc_wait(manager, "SESS-2")
        await asyncio.wait_for(start, 5)
        assert _stash() is None
        assert not manager.is_waiting()

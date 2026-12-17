#!/usr/bin/env python

import pcc_early_sigterm

# A SIGTERM during startup — anywhere in the imports below, the customer's bot
# module included — must terminate the process, not be discarded. Installed
# before anything else so the window it covers starts here; deferred to uvicorn
# right before the server starts.
pcc_early_sigterm.install()

import pcc_pipecat_compat
import pcc_structured_logs

# Structured log capture (no-op unless PCC_LOG_DIR is set) must install before
# the customer's bot module is imported below — bot code may print at import
# time, and those lines must flow through the capture to reach the log lane.
# Capture leaves loguru untouched: bot modules may remove its default handler
# or add console handlers at import. Their output is captured directly.
pcc_structured_logs.install()

# An image whose pipecat-ai cannot serve a session refuses to start, with the
# reason, rather than failing each session once it serves. pipecat-ai itself
# is checked here, before the bot module; the session types right after it.
pcc_pipecat_compat.check_pipecat()

import asyncio
import base64
import hashlib
import inspect
import json
import logging
import os
import platform
import stat
from contextlib import asynccontextmanager, suppress
from os import environ
from typing import Annotated, Callable, Dict, List, NamedTuple, NoReturn, Optional, Union
from urllib.parse import unquote_plus, urlsplit

import aiohttp
import bot as bot_module
from bot import bot

# Before app.py imports the session types below, so a pipecatcloud that cannot
# load them with this pipecat-ai is refused with the reason (a bot module that
# imports them itself has already failed above, with the traceback). Its
# warnings are logged once logging is set up below.
_session_types = pcc_pipecat_compat.check_session_types()

import pcc_capabilities
import pcc_events
import pcc_memory
from fastapi import BackgroundTasks, FastAPI, Header, HTTPException, Query, Request, WebSocket
from fastapi.responses import JSONResponse
from fastapi.websockets import WebSocketDisconnect, WebSocketState
from feature_manager import FeatureKeys, FeatureManager
from loguru import logger
from pipecatcloud.agent import (
    DailySessionArguments,
    PipecatSessionArguments,
    SessionArguments,
    WebSocketSessionArguments,
)
from pipecatcloud_system import add_lifespan_to_app, app
from waiting_server import Config, WaitingServer

# ------------------------------------------------------------
# Health check functions (readyz can be overridden by customer bot.py)
# ------------------------------------------------------------
ReadyzResult = Union[bool, dict]


def _default_readyz() -> bool:
    """Default readiness check - always returns True."""
    return True


# Try to import customer-defined readyz function, fall back to default
readyz_func: Callable[[], ReadyzResult] = getattr(bot_module, "readyz", _default_readyz)


async def _call_readyz_func(func: Callable[[], ReadyzResult]) -> ReadyzResult:
    """Call readyz function, handling both sync and async."""
    try:
        if asyncio.iscoroutinefunction(func) or inspect.iscoroutinefunction(func):
            return await func()
        else:
            return func()
    except Exception as e:
        logger.warning(f"Health check function raised exception: {e}")
        return {"ready": False, "error": str(e)}


# Global state dictionary
GLOBALS = {}

# Initialize feature manager. A SmallWebRTC session type that does not build
# turns SmallWebRTC off, as its absence does, rather than failing each session.
# MoQ is off, with the check's reason, unless its session arguments build.
_unavailable_features: Dict[FeatureKeys, str] = {}
_smallwebrtc_unbuildable = _session_types.unbuildable.get("SmallWebRTCSessionArguments")
if _smallwebrtc_unbuildable:
    _unavailable_features[FeatureKeys.SMALL_WEBRTC_SESSION] = _smallwebrtc_unbuildable
if _session_types.moq_unavailable:
    _unavailable_features[FeatureKeys.MOQ_SESSION] = _session_types.moq_unavailable
feature_manager = FeatureManager(unavailable=_unavailable_features or None)
log_features_summary = environ.get("PCC_LOG_FEATURES_SUMMARY", "False").lower() == "true"
if log_features_summary:
    feature_manager.log_features_summary()

# Which kinds of session this image rules out, for the platform to read once
# per deployment (pcc_capabilities), built from what was found above. A fault building it
# leaves the image serving without it, which the platform reads as an image
# that does not report, rather than stopping one that can serve sessions. Why
# is logged below, once logging is set up.
_capabilities_warning: Optional[str] = None
_reported: Optional[Dict[str, Dict]] = None
try:
    _entries = pcc_capabilities.entries(feature_manager)
    _capabilities = pcc_capabilities.render(_entries)
    _reported = _entries
except Exception as e:
    _capabilities_warning = f"Not reporting capabilities: {e}"
    _capabilities = None


def _moq_unavailable_from(reported: Optional[Dict[str, Dict]]) -> Optional[str]:
    """Why this image refuses a MoQ session, or None when it serves one.

    What it reports for transport.moq, so that Pipecat Cloud, which refuses
    the MoQ sessions an image rules out before they start, and this image's own
    backstop never disagree. An image that reports nothing serves none.
    """
    entry = (reported or {}).get("transport.moq")
    if entry and entry["available"]:
        return None
    return (entry or {}).get("reason") or "this image reports no MoQ support"


_moq_unavailable = _moq_unavailable_from(_reported)
_moq_session_type: Optional[type] = None
if _moq_unavailable is None:
    from pipecatcloud.agent import MOQSessionArguments

    _moq_session_type = MOQSessionArguments

server_config = Config(
    float(environ.get("SHUTDOWN_TIMEOUT", 7200)),
    # The document is served in front of the app, where nothing the bot module
    # adds to it can take the path over.
    pcc_capabilities.serve(app, _capabilities),
    host="0.0.0.0",
    port=int(environ.get("PORT", 8080)),
)
server = WaitingServer(server_config)

session_logger_format = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | "
    "{level: <8} | "
    "{name}:{function}:{line} | "
    "{extra[session_id]} - {message}"
)
log_level = environ.get("PIPECAT_LOG_LEVEL", "DEBUG").upper()
logger.remove()
# Console goes to the saved real stderr when capture is active, so framework
# records reach the lane once as structured app records, without raw copies.
# PCC_LOG_CONSOLE_JSON=true writes each record as a JSON line instead of this
# format.
pcc_structured_logs.add_console_sink(logger, log_level, session_logger_format)
# Structured JSONL file sink for the log-collection lane (no-op when disabled).
pcc_structured_logs.add_file_sink(logger, log_level)
logger.configure(extra={"session_id": "NONE"})

for _warning in _session_types.warnings:
    logger.warning(_warning)
if _capabilities_warning:
    logger.warning(_capabilities_warning)
# Set by the image published under the deprecated tags (see the Dockerfile).
if environ.get("PCC_TAG_DEPRECATION"):
    logger.warning(environ["PCC_TAG_DEPRECATION"])


# Filter out noisy Kubernetes probe requests from uvicorn access logs
class HealthCheckFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return "/livez" not in msg and "/readyz" not in msg


logging.getLogger("uvicorn.access").addFilter(HealthCheckFilter())

image_version = environ.get("IMAGE_VERSION", "unknown")

# What each session reports about the runtime it ran on, so the versions in use
# can be counted over time, and a feature only old versions need dropped once
# nothing runs them. None of it changes while the process lives.
_RUNTIME_INFO = {
    "pipecat_version": pcc_pipecat_compat.installed_version("pipecat-ai") or "unknown",
    "python_version": platform.python_version(),
    "image_version": image_version,
    "arch": platform.machine(),
}

# Publishes in flight, held so a task is not collected before it has sent.
_publishing: set = set()


def _publish_session_info() -> None:
    """Publish the runtime this session runs on, without holding up its bot.

    Sent in the background: an unreachable publisher waits out its timeout on
    every record, and the bot should not wait with it.
    """
    task = asyncio.create_task(pcc_events.publish_event("session_info", _RUNTIME_INFO))
    _publishing.add(task)
    task.add_done_callback(_publishing.discard)


# How long a session's end may hold up the pod once bot() has returned. The
# publisher is the pod's own sidecar, which answers in milliseconds when it is up.
_SESSION_END_TIMEOUT_SECONDS = 2


async def _publish_session_end() -> None:
    """Publish that the session's bot has returned, waiting at most a moment.

    Awaited before the pod is freed, since a free pod may be stopped at once and
    this is the record that says the session is complete.
    """
    try:
        await asyncio.wait_for(
            pcc_events.publish_event("session_end"), _SESSION_END_TIMEOUT_SECONDS
        )
    except asyncio.TimeoutError:
        logger.warning("[pcc-observability] session_end not published: the publisher timed out")


# Header carrying the session budget Pipecat Cloud has configured for this
# service (`maxSessionDuration`). Enforcing it here is the only way the cap can
# actually stop the bot: the platform can close its own request to us, but when
# a session is started by an HTTP request the bot goes on to connect its own
# media transport (a Daily room, say), so closing that request is invisible to
# bot() and the session simply carries on.
#
# There is deliberately no default. Only the platform knows the configured
# value, so an absent header means "not supplied" and nothing is enforced.
# Guessing would cut sessions short for anyone configured above the guess.
MAX_SESSION_SECONDS_HEADER = "X-PCC-Max-Session-Seconds"

_BUDGET_KEY = "pcc_session_budget"
_warned_no_budget = False

# A session may name the Pipecat Flows config it runs. Pipecat Cloud then sends
# the /bot request as an envelope, {"body": ..., "flow_config": ...}, marked by
# this header; without the marker the request body is the session body and
# nothing else, which is every request sent before flows could be named.
#
# The marker is what tells the two apart, rather than the shape of the JSON: a
# session body that itself holds "body" and "flow_config" keys is a plausible
# thing for a caller to send, and inferring would take their own data apart.
_START_ENVELOPE_VERSION = "1"

# A session may instead carry a configuration for the agent, which Pipecat
# Cloud delivers the same ways as a flow: on /bot in an envelope of its own,
# {"body": ..., "agent_config": ...}, under this marker, and on the
# websocket transport in a session file. The text is the bot's to read; this
# app only hands it on. A session carries a flow or a configuration, not both.
_AGENT_CONFIG_ENVELOPE_VERSION = "agent-config-1"

# The session argument each envelope version carries.
_START_ENVELOPE_SLOTS = {
    _START_ENVELOPE_VERSION: "flow_config",
    _AGENT_CONFIG_ENVELOPE_VERSION: "agent_config",
}

# On the websocket transport the platform reaches this app through a WebSocket
# handshake, which has no body and holds about 8KB per header line — too small
# for a flow. So the platform writes the session's flow to a file on a volume
# it mounts in this container, and names the file in this header. The value
# is a bare filename, only ever opened inside the directory the platform names
# in ``PCC_SESSION_FILES_DIR``; this app never lists that directory, so it
# reads exactly the session's own file and nothing a previous session left.
_FLOW_CONFIG_FILE_HEADER = "X-Pcc-Flow-Config-File"
# A session's agent configuration arrives the same way, in a file of its own
# that this header names.
_AGENT_CONFIG_FILE_HEADER = "X-Pcc-Agent-Config-File"
_SESSION_FILES_DIR_ENV = "PCC_SESSION_FILES_DIR"


class _SessionFileError(Exception):
    """The handshake names a session file this app cannot read."""


def _decode_utf8(data: bytes) -> Optional[str]:
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return None


def _read_session_file(name: str) -> str:
    """Read the session file a handshake header names, as text.

    Raises:
        _SessionFileError: The name is not a bare filename, the directory is
            not configured, or the file is missing, unreadable or empty. The
            caller refuses the session then, rather than run the bot without
            the text its caller believes was accepted. The message names the
            file, never its contents.
    """
    directory = environ.get(_SESSION_FILES_DIR_ENV)
    if not directory:
        raise _SessionFileError(f"{_SESSION_FILES_DIR_ENV} is not set")
    if not name or name in (".", "..") or "/" in name or "\\" in name or "\0" in name:
        raise _SessionFileError(f"{name!r} is not a bare filename")
    path = os.path.join(directory, name)
    text = _decode_utf8(_read_regular_file(path))
    # Raised outside any except block: a UnicodeDecodeError carries the bytes
    # it failed on, and `from None` would only hide it, not drop it.
    if text is None:
        raise _SessionFileError(f"{path} is not UTF-8 text")
    # Blank as well as empty: a file of whitespace would reach the bot as
    # text and load as no document at all.
    if not text.strip():
        raise _SessionFileError(f"{path} is empty")
    return text


def _read_flow_config_file(name: str) -> str:
    """Read the flow the handshake points at.

    Raises:
        _SessionFileError: As ``_read_session_file`` says. Running the session
            anyway would use the flow the image ships with while the caller
            believes theirs was accepted.
    """
    return _read_session_file(name)


def _read_regular_file(path: str) -> bytes:
    """Read ``path`` if it is a regular file, never blocking and never leaking.

    O_NOFOLLOW refuses a symlink at the name rather than following it out of
    the directory. O_NONBLOCK refuses to wait on a FIFO, which would otherwise
    hold the event loop until something opened its write end. Anything that
    is not a regular file is refused, and the descriptor is always closed.
    """
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_NOFOLLOW", 0))
    except OSError as e:
        raise _SessionFileError(f"cannot read {path}: {e.strerror}") from None
    try:
        # The OSError carries a path and an errno, never file contents, so
        # `from None` leaving it on __context__ is harmless here.
        try:
            is_regular = stat.S_ISREG(os.fstat(fd).st_mode)
            chunks = []
            while is_regular:
                chunk = os.read(fd, 65536)
                if not chunk:
                    break
                chunks.append(chunk)
        except OSError as e:
            raise _SessionFileError(f"cannot read {path}: {e.strerror}") from None
        if not is_regular:
            raise _SessionFileError(f"{path} is not a regular file")
        return b"".join(chunks)
    finally:
        os.close(fd)


class _SessionRun:
    """A running bot() call plus the reason it was stopped, if it was.

    Cancellation is routed through here rather than cancelling the task
    directly so that the reason survives, and so that a caller cancelling the
    session is distinguishable from this process being torn down.
    """

    def __init__(self, task: "asyncio.Task"):
        self.task = task
        self.cancel_reason: Optional[str] = None

    def cancel(self, reason: str) -> bool:
        """Stop the bot. Returns False if it had already finished."""
        if self.task.done():
            return False
        self.cancel_reason = reason
        self.task.cancel()
        return True


# Sessions currently running bot(), keyed by session id. The session budget is
# the only caller today; a platform "stop this session" request would reuse the
# same primitive.
_active_sessions: Dict[str, _SessionRun] = {}


def _session_budget_seconds() -> Optional[float]:
    """The platform's session budget for the current session, if it supplied one."""
    global _warned_no_budget
    budget = GLOBALS.get(_BUDGET_KEY)
    if budget is None and not _warned_no_budget:
        _warned_no_budget = True
        logger.info(
            "No session budget supplied by the platform "
            f"({MAX_SESSION_SECONDS_HEADER} absent); the maximum session "
            "duration will not be enforced inside this process."
        )
    return budget


def _parse_budget(raw: Optional[str]) -> Optional[float]:
    if raw is None:
        return None
    try:
        budget = float(raw)
    except ValueError:
        logger.warning(f"Ignoring malformed {MAX_SESSION_SECONDS_HEADER}: {raw!r}")
        return None
    if budget <= 0:
        logger.warning(f"Ignoring non-positive {MAX_SESSION_SECONDS_HEADER}: {raw!r}")
        return None
    return budget


def _cancellation_requested_on_self() -> bool:
    """Has something cancelled the task running this coroutine?

    Distinguishes "we cancelled the bot" from "someone cancelled us", which
    matters while the bot is unwinding after the budget fired.
    """
    task = asyncio.current_task()
    return bool(task and task.cancelling())


async def _run_bot_with_budget(args: SessionArguments) -> None:
    """Run bot(args), stopping it if it outlives the platform's session budget.

    Cancelling is a graceful shutdown for a Pipecat pipeline, not a hard kill:
    WorkerRunner absorbs the CancelledError and unwinds the pipeline normally
    (CancelFrame through the processors, cleanup() on each). A bot that lets the
    CancelledError propagate instead is also fine — either way this returns and
    the caller's HTTP response is sent, which is what tells the platform the pod
    is free again.
    """
    session_id = args.session_id
    run = _SessionRun(asyncio.create_task(bot(args)))
    if session_id:
        _active_sessions[session_id] = run

    budget = _session_budget_seconds()
    deadline_task: Optional[asyncio.Task] = None
    if budget is not None:

        async def _deadline():
            await asyncio.sleep(budget)
            run.cancel(f"maximum session duration reached ({budget:g}s)")

        deadline_task = asyncio.create_task(_deadline())

    try:
        await run.task
    except asyncio.CancelledError:
        # Only swallow the cancellation we asked for. Anything else means this
        # process is going away, and the caller needs to see that.
        #
        # cancel_reason alone is not enough to tell them apart: it stays set for
        # the rest of the session, so a teardown arriving while the bot is still
        # unwinding would look like our own deadline. We cancel the *bot* task
        # and never this one, so a pending cancellation against this task can
        # only have come from outside.
        if run.cancel_reason is None or _cancellation_requested_on_self():
            raise
    finally:
        if deadline_task is not None:
            deadline_task.cancel()
        if session_id:
            _active_sessions.pop(session_id, None)

    # Checked after the await as well as in the except: a Pipecat bot absorbs
    # the cancellation and returns normally, so the exception arm alone would
    # miss the common case.
    if run.cancel_reason:
        logger.warning(f"Bot session stopped: {run.cancel_reason}")


if feature_manager.is_enabled(FeatureKeys.SMALL_WEBRTC_SESSION):
    from pipecatcloud import SmallWebRTCSessionManager
    from pipecatcloud.agent import SmallWebRTCSessionArguments

    # Initialize session manager in the global dictionary
    GLOBALS["session_manager"] = SmallWebRTCSessionManager(timeout_seconds=120)


# A SmallWebRTC session is started by two requests. Its /bot request carries
# the session's body, flow, agent configuration and budget, but only waits for
# the connection; the bot runs from the later /api/offer request, which never
# saw any of them. So the /bot request leaves them here for its own session's
# offer, from when it starts waiting until the wait ends.
_WEBRTC_STASH_KEY = "pipecat_webrtc_stash"


class _WebRTCStash(NamedTuple):
    """What a waiting SmallWebRTC /bot request leaves for its session's offer."""

    session_id: Optional[str]
    body: object
    flow_config: Optional[str]
    agent_config: Optional[str]
    budget: Optional[float]

    def belongs_to(self, session_id: Optional[str]) -> bool:
        """Whether a request for ``session_id`` is this stash's session.

        Ids are compared ignoring case, since the platform checks an id's form
        without fixing its case. Two absent ids match: that is a run outside
        Pipecat Cloud that names no session on either request, where the
        platform names the session on both.
        """
        if self.session_id is None or session_id is None:
            return self.session_id is None and session_id is None
        return self.session_id.lower() == session_id.lower()


async def _wait_for_webrtc(session_manager, args: SessionArguments) -> None:
    """Leave the session's stash for its offer, and wait for its connection.

    Raises:
        HTTPException: Another session's /bot request is already waiting. Its
            stash is left as it is: replacing it would hand this session's
            body and configuration to that session's bot.
        TimeoutError: The connection never arrived.
    """
    if session_manager.is_waiting():
        logger.error(
            f"Refusing WebRTC session {args.session_id}: "
            "another session is already waiting for its connection"
        )
        raise HTTPException(
            status_code=409, detail="another WebRTC session is waiting for its connection"
        )
    logger.info("Will wait for the webrtc_connection to be set!")
    stash = _WebRTCStash(
        session_id=args.session_id,
        body=args.body,
        flow_config=getattr(args, "flow_config", None),
        agent_config=getattr(args, "agent_config", None),
        # This request's handler set it, and nothing since has let another
        # request run.
        budget=GLOBALS.get(_BUDGET_KEY),
    )
    GLOBALS[_WEBRTC_STASH_KEY] = stash
    try:
        await session_manager.wait_for_webrtc()
    except TimeoutError as e:
        logger.error(f"Timeout waiting for WebRTC connection: {e}")
        raise
    finally:
        # However the wait ends (the session over, the connection never
        # arriving, this request cancelled), nothing will collect the stash
        # after it, and leaving it would hand this session's body, flow and
        # configuration to whichever session the pod takes next, including
        # one that builds its own arguments and had no /bot request. Only this
        # request's own, in case another has taken its place.
        if GLOBALS.get(_WEBRTC_STASH_KEY) is stash:
            GLOBALS[_WEBRTC_STASH_KEY] = None


def _collect_webrtc_stash(session_manager, args: SessionArguments) -> None:
    """Hand an offer what its session's /bot request stashed.

    Only an offer for the stash's own session collects it, and stops the wait's
    timeout. Any other gets none of it: an offer for a session that has ended,
    reaching a pod that has moved on to another, would otherwise run that
    session's configuration for this caller. The attributes are set either way.
    """
    stash = GLOBALS.get(_WEBRTC_STASH_KEY)
    if stash is not None and not stash.belongs_to(args.session_id):
        logger.warning(
            f"WebRTC connection for session {args.session_id} arrived while another "
            "session waits for its own; it gets nothing that session stashed"
        )
        stash = None
    else:
        logger.info("Received the webrtc_connection from Pipecat Cloud, cancelling the timeout")
        session_manager.cancel_timeout()
    if stash is not None:
        if not args.body:
            args.body = stash.body
        # The bot reads its budget from GLOBALS, where any /bot request since
        # this session's, a refused one included, may have replaced it.
        GLOBALS[_BUDGET_KEY] = stash.budget
    if getattr(args, "flow_config", None) is None:
        _attach_flow_config(args, stash.flow_config if stash else None)
    if getattr(args, "agent_config", None) is None:
        _attach_agent_config(args, stash.agent_config if stash else None)


def _end_webrtc_wait(session_manager, session_id: Optional[str]) -> None:
    """Release the /bot request waiting for ``session_id``'s connection, and
    drop what it stashed.

    Every call to ``complete_session()`` goes through here. When another
    session's /bot request is the one waiting, it is left alone: ending this
    session must not end that one.
    """
    stash = GLOBALS.get(_WEBRTC_STASH_KEY)
    if stash is not None and not stash.belongs_to(session_id):
        return
    session_manager.complete_session()
    GLOBALS[_WEBRTC_STASH_KEY] = None


async def run_bot(args: SessionArguments, transport_type: Optional[str] = None) -> bool:
    """Run a session's bot.

    Returns whether bot() raised. The exception is logged here rather than
    raised, so this is how /ws learns to close its websocket with an error.
    """
    metadata = {"session_id": args.session_id, **_RUNTIME_INFO}
    with (
        logger.contextualize(session_id=args.session_id),
        # Attribute captured print()/stdout output to this session too.
        pcc_structured_logs.session_scope(args.session_id),
    ):
        logger.info(f"Starting bot session with metadata: {json.dumps(metadata)}")
        logger.debug(f"Transport type: {transport_type}")

        session_manager = GLOBALS.get("session_manager")
        if session_manager:
            if isinstance(args, PipecatSessionArguments) and transport_type == "webrtc":
                await _wait_for_webrtc(session_manager, args)
                return False
            if isinstance(args, SmallWebRTCSessionArguments):
                _collect_webrtc_stash(session_manager, args)

        # Here rather than on arrival, so a session is reported once: the
        # SmallWebRTC request that only waits for the connection has returned
        # above, and the bot runs from the offer's own call.
        _publish_session_info()

        bot_raised = False
        try:
            await _run_bot_with_budget(args)
        except Exception as e:
            bot_raised = True
            # A MoQ session's bot dials a relay URL that carries its token, and
            # an error from the bot or its transport may quote it.
            relay_url = getattr(args, "relay_url", None)
            logger.error(f"Exception running bot(): {_without_relay_url(str(e), relay_url)}")
        finally:
            logger.info(f"Stopping bot session with metadata: {json.dumps(metadata)}")
            # Nested so a cancellation landing while the record is sent still
            # frees the session: skipping it would hand this session's body,
            # flow and configuration to the pod's next one.
            try:
                await _publish_session_end()
            finally:
                session_manager = GLOBALS.get("session_manager")
                if session_manager:
                    _end_webrtc_wait(session_manager, args.session_id)
                await _release_session_memory()
        return bot_raised


# When bot() returns, tasks cancelled by the session's teardown still reference
# the session until the event loop runs their callbacks. Yielding a few turns
# (one is usually enough) lets the collection free it.
_RELEASE_LOOP_TURNS = 3


async def _release_session_memory() -> None:
    """Return the finished session's memory to the OS before the pod is freed.

    Awaited inside run_bot() so that it runs before the pod can start its next
    session, during which it would be skipped. It holds the pod for the release
    itself, 30-90 ms.
    """
    if not pcc_memory.ENABLED:
        return
    for _ in range(_RELEASE_LOOP_TURNS):
        await asyncio.sleep(0)
    # A session running in this process would stall for the collection's pause.
    if _active_sessions:
        logger.debug("Another session is running; not releasing session memory.")
        return
    pcc_memory.release_session_memory()


# ------------------------------------------------------------
# Health check routes (Kubernetes probes)
# ------------------------------------------------------------
@app.get("/readyz")
async def readyz():
    """Kubernetes readiness probe endpoint.

    Override by defining a `readyz()` function in your bot.py that returns either:
    - bool: True for ready, False for not ready
    - dict: Must contain "ready" key (bool), can include additional info
    """
    result = await _call_readyz_func(readyz_func)

    # Handle bool return type
    if isinstance(result, bool):
        if result:
            return JSONResponse(content={"status": "ok"}, status_code=200)
        return JSONResponse(content={"status": "not ready"}, status_code=503)

    # Handle dict return type
    if isinstance(result, dict):
        is_ready = result.get("ready", False)
        status_code = 200 if is_ready else 503
        return JSONResponse(content=result, status_code=status_code)

    # Unexpected return type
    logger.warning(f"readyz() returned unexpected type: {type(result)}")
    return JSONResponse(
        content={"status": "error", "error": "invalid readyz return type"}, status_code=503
    )


@app.get("/livez")
async def livez():
    """Kubernetes liveness probe endpoint."""
    return JSONResponse(content={"status": "ok"}, status_code=200)


def _split_start_envelope(body: dict, marker: Optional[str]):
    """Separate the session body from the flow or agent configuration the
    session carries.

    Returns the body to hand the bot, the flow config and the agent
    configuration. Each of the last two is None when the session carries none,
    and at most one of them is set.

    Args:
        body: The parsed request body.
        marker: The envelope header, absent on a request that carries neither.

    Raises:
        HTTPException: The request is marked as an envelope but is not one, or
            is one that carries both. Refusing beats running the bot on a body
            its caller never sent, on the flow the image ships with while the
            caller believes theirs was accepted, or without the configuration
            its caller sent.
    """
    if marker is None:
        return body, None, None
    field = _START_ENVELOPE_SLOTS.get(marker)
    if field is None:
        raise HTTPException(
            status_code=400,
            detail=f"unsupported start envelope version {marker!r}",
        )
    if not isinstance(body, dict) or "body" not in body or field not in body:
        raise HTTPException(
            status_code=400,
            detail=f"start envelope needs both 'body' and '{field}'",
        )
    named = [slot for slot in _START_ENVELOPE_SLOTS.values() if slot in body]
    if len(named) > 1:
        # Only a builder's error names more than one, and taking any of them
        # would run the session on text its caller did not mean it to.
        raise HTTPException(
            status_code=400,
            detail=f"start envelope names {' and '.join(repr(slot) for slot in named)}; "
            "a session carries one",
        )
    text = body[field]
    if not isinstance(text, str) or not text.strip():
        # A null or non-text flow would be dropped on the way to the session
        # arguments and the bot would run the flow its image ships with, which
        # is the outcome this refusal exists to prevent. A blank one would
        # load as no document at all. An agent configuration the same: the bot
        # would run without one.
        raise HTTPException(
            status_code=400,
            detail=f"start envelope '{field}' must be non-empty text",
        )
    if field == "flow_config":
        return body["body"], text, None
    return body["body"], None, text


def _attach_flow_config(args: SessionArguments, flow_config: Optional[str]) -> None:
    """Put the session's flow on its arguments, where the bot reads it.

    Always set, and ``None`` when the session named no flow, so that reading
    ``runner_args.flow_config`` works whatever pipecat-ai the image is built
    against. The field arrives on Pipecat's ``RunnerArguments`` only from the
    release that added it, and that version is the image author's choice rather
    than ours; leaving the attribute off for a session that named no flow would
    make the usual::

        FlowConfig.from_yaml(runner_args.flow_config)
        if runner_args.flow_config
        else FlowConfig.from_file(...)

    raise ``AttributeError`` on an older pipecat-ai for every such session. On a
    newer one this assigns what the field already defaults to.

    Set after construction rather than passed to it, because a constructor
    keyword would fail outright on that older release.
    """
    args.flow_config = flow_config


def _attach_agent_config(args: SessionArguments, agent_config: Optional[str]) -> None:
    """Put the session's agent configuration on its arguments, where the bot
    reads it.

    Always set, and ``None`` when the session carries none, so that reading
    ``runner_args.agent_config`` never raises ``AttributeError``. No
    pipecat-ai ``RunnerArguments`` declares the field, so it is attached the
    way ``_attach_flow_config`` attaches a flow on a release that predates
    that one: after construction, since a constructor keyword would fail.
    """
    args.agent_config = agent_config


# The transport-type value of a Media over QUIC session.
_MOQ_TRANSPORT = "moq"


def _refuse_moq_session(session_id: Optional[str], reason: str) -> NoReturn:
    """Refuse a MoQ session's start, before bot() runs, with the reason.

    A backstop: Pipecat Cloud refuses a MoQ session at its start for an image
    that reports it cannot serve one, so this is reached only when a session
    gets here anyway.
    """
    message = f"Refusing MoQ session {session_id}: {reason}"
    with logger.contextualize(session_id=session_id):
        logger.error(message)
    raise HTTPException(status_code=400, detail=message)


def _moq_session_arguments(
    session_id: Optional[str],
    relay_url: Optional[str],
    namespace: Optional[str],
    body,
):
    """Build a MoQ session's arguments, or refuse its start.

    The relay URL carries the session's token, so it never reaches a log line
    or the refusal: an error's text is scrubbed of it, and the refusal is
    raised outside the except block, so the error does not ride along on it.
    """
    if _moq_session_type is None:
        _refuse_moq_session(session_id, _moq_unavailable or "MoQ is unavailable in this image")
    if not relay_url or not namespace:
        _refuse_moq_session(
            session_id,
            "its start carries no relay URL or namespace (X-Moq-Relay-Url, X-Moq-Namespace)",
        )
    # Worked out before the build, so nothing in the except block below can
    # raise and carry the unscrubbed error along.
    secrets = _relay_url_secrets(relay_url)
    try:
        return pcc_pipecat_compat.build(
            _moq_session_type,
            session_id=session_id,
            relay_url=relay_url,
            namespace=namespace,
            participant_id=pcc_pipecat_compat.MOQ_BOT_ID,
            peer_id=pcc_pipecat_compat.MOQ_PEER_ID,
            body=body,
        )
    except Exception as e:
        detail = f"{type(e).__name__}: {e}"
        for secret in secrets:
            detail = detail.replace(secret, "<relay URL>")
        detail = pcc_capabilities.text(detail)
    _refuse_moq_session(session_id, f"its session arguments did not build ({detail})")


# A part of the URL this short is no token, and replacing it everywhere would
# blank every stray "1" in an error.
_MIN_SECRET_CHARS = 8


def _relay_url_secrets(relay_url: str) -> List[str]:
    """The relay URL, and every part of it that carries the token, longest
    first: an error may quote the query, or one value, alone, as written in
    the URL or decoded. A URL that does not parse is replaced whole."""
    parts: List[str] = []
    try:
        url = urlsplit(relay_url)
        parts += [url.query, url.fragment]
        for pair in url.query.split("&"):
            value = pair.partition("=")[2]
            parts += [value, unquote_plus(value)]
    except ValueError:
        pass
    secrets = {relay_url, *(part for part in parts if len(part) >= _MIN_SECRET_CHARS)}
    # Longest first, so a part never leaves a piece of the whole behind.
    return sorted(secrets, key=len, reverse=True)


def _without_relay_url(text: str, relay_url: Optional[str]) -> str:
    """``text`` with the relay URL, and every part of it that carries the
    token, replaced. Unchanged for a session that has no relay URL.

    Never raises: it runs in except blocks, where an error of its own would
    carry the unscrubbed one along. A relay URL it cannot read, which only a
    bot that replaced its own could hand it, withholds the text instead.
    """
    if not relay_url:
        return text
    try:
        for secret in _relay_url_secrets(relay_url):
            text = text.replace(secret, "<relay URL>")
        return text
    except Exception:
        return "<withheld: it could not be checked for the relay URL>"


# ------------------------------------------------------------
# Basic routes (always available)
# ------------------------------------------------------------
@app.post("/bot")
async def handle_bot_request(
    body: dict,
    x_daily_room_url: Annotated[str | None, Header()] = None,
    x_daily_room_token: Annotated[str | None, Header()] = None,
    x_daily_session_id: Annotated[str | None, Header()] = None,
    x_daily_transport_type: Annotated[str | None, Header()] = None,
    x_pcc_max_session_seconds: Annotated[str | None, Header()] = None,
    x_pcc_start_envelope: Annotated[str | None, Header()] = None,
    x_moq_relay_url: Annotated[str | None, Header()] = None,
    x_moq_namespace: Annotated[str | None, Header()] = None,
):
    # Left in GLOBALS rather than passed down because SmallWebRTC runs the bot
    # from a different request: this one only waits for the WebRTC connection,
    # and the actual bot() call happens in the /api/offer background task,
    # which never sees these headers. Any /bot request arriving in between, even
    # one that is then refused, sets this again, so the wait also keeps its
    # session's budget in _WebRTCStash, and its offer puts it back.
    GLOBALS[_BUDGET_KEY] = _parse_budget(x_pcc_max_session_seconds)

    body, flow_config, agent_config = _split_start_envelope(body, x_pcc_start_envelope)

    if x_daily_transport_type == _MOQ_TRANSPORT:
        args = _moq_session_arguments(x_daily_session_id, x_moq_relay_url, x_moq_namespace, body)
    elif x_daily_room_url and x_daily_room_token:
        args = pcc_pipecat_compat.build(
            DailySessionArguments,
            session_id=x_daily_session_id,
            room_url=x_daily_room_url,
            token=x_daily_room_token,
            body=body,
        )
    else:
        args = pcc_pipecat_compat.build(
            PipecatSessionArguments,
            session_id=x_daily_session_id,
            body=body,
        )
    _attach_flow_config(args, flow_config)
    _attach_agent_config(args, agent_config)

    await run_bot(args, x_daily_transport_type)

    return {}


async def _refuse_websocket_session(ws: WebSocket, session_id: Optional[str], reason: str) -> None:
    """Refuse a websocket session's handshake before accepting it.

    The server logs nothing for a rejected handshake, so the refusal is
    logged here, attributed to its session.
    """
    # contextualize only: session_scope sets a process-wide slot and clears it
    # on exit, which would cut short the attribution of a session already
    # running on this pod.
    with logger.contextualize(session_id=session_id):
        # Attributed to the handler that refuses, as it was before this helper.
        logger.opt(depth=1).error(f"Refusing websocket session {session_id}: {reason}")
    # uvicorn answers a close before accept with HTTP 403 and drops the code,
    # so a 403 is what this refusal looks like on the wire. The code is here
    # for a server that does pass one on.
    await ws.close(code=1011)


# How /ws closes a session that failed: bot() raised, or this app did while
# running it. The reason is fixed, since an exception's text can carry the
# session's data.
_WS_ERROR_CLOSE_CODE = 1011
_WS_ERROR_CLOSE_REASON = "Bot error"


async def _close_finished_websocket(ws: WebSocket, code: int, reason: str = "") -> None:
    """Close a session's websocket once its bot is done, unless either side
    already has.

    Left open, the server drops the connection without a close frame when the
    handler returns, which the peer sees as an abnormal closure (1006) even
    when the bot returned normally. A bot that closed the websocket itself
    keeps the code it closed with.
    """
    if (
        ws.application_state != WebSocketState.CONNECTED
        or ws.client_state != WebSocketState.CONNECTED
    ):
        return
    # The peer can be gone without the bot having read its close, and the
    # server then fails the close: Starlette reports that as
    # WebSocketDisconnect (OSError, should the server's error arrive
    # unwrapped), and uvicorn's sans-I/O websocket protocol raises
    # RuntimeError for a connection it has already closed. The session is
    # over either way.
    with suppress(WebSocketDisconnect, OSError, RuntimeError):
        await ws.close(code=code, reason=reason)


@app.websocket("/ws")
async def handle_websocket(
    ws: WebSocket,
    x_daily_session_id: Annotated[str | None, Header()] = None,
    x_pcc_flow_config_file: Annotated[str | None, Header()] = None,
    x_pcc_agent_config_file: Annotated[str | None, Header()] = None,
    body: str = Query(None),
):
    # Read before accepting, so a flow or agent configuration that cannot be
    # read refuses the handshake and bot() never runs.
    flow_config = None
    agent_config = None
    if x_pcc_flow_config_file is not None and x_pcc_agent_config_file is not None:
        # Only a builder's error names both, and taking either would run the
        # session on text its caller did not mean it to.
        await _refuse_websocket_session(
            ws,
            x_daily_session_id,
            f"it names both {_FLOW_CONFIG_FILE_HEADER} and "
            f"{_AGENT_CONFIG_FILE_HEADER}; a session carries one",
        )
        return
    if x_pcc_flow_config_file is not None:
        try:
            flow_config = _read_flow_config_file(x_pcc_flow_config_file)
        except _SessionFileError as e:
            await _refuse_websocket_session(
                ws,
                x_daily_session_id,
                f"{_FLOW_CONFIG_FILE_HEADER} names a file this app cannot use: {e}",
            )
            return
    if x_pcc_agent_config_file is not None:
        try:
            agent_config = _read_session_file(x_pcc_agent_config_file)
        except _SessionFileError as e:
            await _refuse_websocket_session(
                ws,
                x_daily_session_id,
                f"{_AGENT_CONFIG_FILE_HEADER} names a file this app cannot use: {e}",
            )
            return

    await ws.accept()

    try:
        decoded_body = None
        if body:
            try:
                # Decode base64 and parse as JSON to a dict
                decoded_bytes = base64.b64decode(body)
                decoded_string = decoded_bytes.decode("utf-8")
                decoded_body = json.loads(decoded_string)
            except (base64.binascii.Error, UnicodeDecodeError, json.JSONDecodeError) as e:
                logger.error(f"Failed to decode body parameter: {e}")

        args = pcc_pipecat_compat.build(
            WebSocketSessionArguments,
            session_id=x_daily_session_id,
            websocket=ws,
            body=decoded_body,
        )
        _attach_flow_config(args, flow_config)
        _attach_agent_config(args, agent_config)

        bot_raised = await run_bot(args)
    except Exception:
        # Still raised, for the server to log; the peer gets an error close
        # instead of a connection dropped without one.
        await _close_finished_websocket(ws, _WS_ERROR_CLOSE_CODE, _WS_ERROR_CLOSE_REASON)
        raise

    if bot_raised:
        await _close_finished_websocket(ws, _WS_ERROR_CLOSE_CODE, _WS_ERROR_CLOSE_REASON)
    else:
        await _close_finished_websocket(ws, 1000)


# ------------------------------------------------------------
# Optional: SmallWebRTC route only if pipecat is available
# ------------------------------------------------------------
def setup_smallwebrtc_routes():
    """Setup SmallWebRTC routes if available."""
    if not feature_manager.is_enabled(FeatureKeys.SMALLWEBRTC_TRANSPORT):
        return

    # We import it here so that if aiortc is not installed, we catch the ImportError now,
    # preventing an error from showing up in the console later.
    from aiortc import MediaStreamTrack
    from pipecat.transports.smallwebrtc.connection import IceServer
    from pipecat.transports.smallwebrtc.request_handler import (
        ConnectionMode,
        SmallWebRTCRequest,
        SmallWebRTCRequestHandler,
    )
    from pipecatcloud.agent import SmallWebRTCSessionArguments

    ESP32_ENABLED = environ.get("ESP32_ENABLED", "False").lower() == "true"
    ESP32_HOST = environ.get("ESP32_HOST", None)
    ICE_CONFIG_URL = environ.get("ICE_CONFIG_URL", "http://localhost:9090/ice-servers")

    logger.debug(f"ESP32_ENABLED: {ESP32_ENABLED}")
    small_webrtc_handler = SmallWebRTCRequestHandler(
        connection_mode=ConnectionMode.SINGLE,
        esp32_mode=ESP32_ENABLED,
        host=ESP32_HOST,
    )

    async def get_ice_config() -> Optional[List[IceServer]]:
        """
        Retrieves ICE configuration from the configured endpoint.

        Returns:
            Optional[List[IceServer]]: Optional list containing ice_servers
        """
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as session:
                async with session.request(
                    "GET",
                    ICE_CONFIG_URL,
                    headers=None,
                    data=None,
                ) as resp:
                    if resp.status != 200:
                        raise HTTPException(
                            status_code=500, detail="Failed to fetch ICE configuration."
                        )

                    response_body = await resp.read()
                    data = json.loads(response_body.decode("utf-8"))

                    ice_config_data = data.get("iceConfig", {})
                    ice_servers_data = ice_config_data.get("iceServers", [])

                    ice_servers = []
                    for server_data in ice_servers_data:
                        ice_server = IceServer(
                            urls=server_data.get("urls", []),
                            username=server_data.get("username", ""),
                            credential=server_data.get("credential", ""),
                        )
                        ice_servers.append(ice_server)

                    return ice_servers

        except Exception as e:
            logger.error(f"Failed to fetch ICE configuration from {ICE_CONFIG_URL}: {e}")
            return [IceServer(urls="stun:stun.l.google.com:19302")]

    @app.post("/api/offer")
    async def offer(
        req: Request,
        background_tasks: BackgroundTasks,
        x_daily_session_id: Annotated[str | None, Header()] = None,
    ):
        """Handle WebRTC offer requests via SmallWebRTCRequestHandler."""
        # Updating the ice servers
        ice_servers = await get_ice_config()
        small_webrtc_handler._ice_servers = ice_servers

        body = await req.json()
        request = SmallWebRTCRequest.from_dict(body)

        async def webrtc_connection_callback(connection):
            runner_args = pcc_pipecat_compat.build(
                SmallWebRTCSessionArguments,
                session_id=x_daily_session_id,
                webrtc_connection=connection,
                body=request.request_data,
            )
            background_tasks.add_task(run_bot, runner_args)

        # Delegate handling to SmallWebRTCRequestHandler
        answer = await small_webrtc_handler.handle_web_request(
            request=request,
            webrtc_connection_callback=webrtc_connection_callback,
        )
        return answer

    # Setup ICE candidate route if available
    if feature_manager.is_enabled(FeatureKeys.SMALLWEBRTC_PATCH):
        from pipecat.transports.smallwebrtc.request_handler import SmallWebRTCPatchRequest

        @app.patch("/api/offer")
        async def ice_candidate(request: SmallWebRTCPatchRequest):
            """Handle WebRTC new ice candidate requests."""
            logger.debug(f"Received patch request: {request}")
            await small_webrtc_handler.handle_patch_request(request)
            return {"status": "success"}

    # Setup WhatsApp routes since they depend on SmallWebRTC
    setup_whatsapp_routes(get_ice_config)


# ------------------------------------------------------------
# Optional: WhatsApp routes only if pipecat is available
# ------------------------------------------------------------
def setup_whatsapp_routes(get_ice_config_func):
    """Setup WhatsApp routes if available."""
    if not feature_manager.is_enabled(FeatureKeys.WHATSAPP):
        return

    from pipecat.transports.smallwebrtc.connection import SmallWebRTCConnection
    from pipecat.transports.whatsapp.api import WhatsAppWebhookRequest
    from pipecat.transports.whatsapp.client import WhatsAppClient
    from pipecatcloud.agent import SmallWebRTCSessionArguments

    WHATSAPP_TOKEN = environ.get("WHATSAPP_TOKEN")
    WHATSAPP_PHONE_NUMBER_ID = environ.get("WHATSAPP_PHONE_NUMBER_ID")
    WHATSAPP_APP_SECRET = environ.get("WHATSAPP_APP_SECRET")

    whatsapp_client: Optional[WhatsAppClient] = None

    @asynccontextmanager
    async def whatsapp_lifespan(app: FastAPI):
        """Manage application lifespan and WhatsApp client resources."""
        nonlocal whatsapp_client
        async with aiohttp.ClientSession() as session:
            whatsapp_client = WhatsAppClient(
                whatsapp_token=WHATSAPP_TOKEN,
                phone_number_id=WHATSAPP_PHONE_NUMBER_ID,
                whatsapp_secret=WHATSAPP_APP_SECRET,
                session=session,
            )
            logger.info("WhatsApp client initialized successfully")

            try:
                yield  # Run the application
            finally:
                # Cleanup WhatsApp client resources
                if whatsapp_client:
                    logger.info("Cleaning up WhatsApp client resources...")
                    try:
                        await whatsapp_client.terminate_all_calls()
                        logger.info("WhatsApp client cleanup completed")
                    except Exception as e:
                        logger.error(f"Error during WhatsApp client cleanup: {e}")

    # Add the WhatsApp lifespan to the app
    add_lifespan_to_app(whatsapp_lifespan)

    @app.post(
        "/whatsapp",
        summary="Handle WhatsApp webhook events",
        description="Processes incoming WhatsApp messages and call events",
    )
    async def whatsapp_webhook(
        body: WhatsAppWebhookRequest,
        background_tasks: BackgroundTasks,
        request: Request,
        x_hub_signature_256: str = Header(None),
        x_daily_session_id: Annotated[str | None, Header()] = None,
    ):
        """Handle incoming WhatsApp webhook events.

        For call events, establishes WebRTC connections and spawns bot instances
        in the background to handle real-time communication.

        Args:
            x_daily_session_id: Header parameter containing session ID
            body: Parsed WhatsApp webhook request body
            background_tasks: FastAPI background tasks manager

        Returns:
            dict: Success response with processing status

        Raises:
            HTTPException:
                400 for invalid request format or object type
                500 for internal processing errors
        """
        # Validate webhook object type
        if body.object != "whatsapp_business_account":
            logger.warning(f"Invalid webhook object type: {body.object}")
            raise HTTPException(status_code=400, detail="Invalid object type")

        logger.debug(f"Processing WhatsApp webhook: {body}")

        # (connection, call=None) works for both old and new pipecat:
        # old pipecat calls connection_callback(connection) → call stays None;
        # new pipecat calls connection_callback(connection, call) → call carries caller metadata.
        async def connection_callback(connection: SmallWebRTCConnection, call=None):
            caller = getattr(call, "from_", "unknown") if call else "unknown"
            logger.debug(
                f"WhatsApp connection_callback invoked: session_id={x_daily_session_id} caller={caller}"
            )
            runner_args = pcc_pipecat_compat.build(
                SmallWebRTCSessionArguments,
                session_id=x_daily_session_id,
                webrtc_connection=connection,
                body=call,
            )
            background_tasks.add_task(run_bot, runner_args)

        try:
            # Update ice servers if get_ice_config function is available
            if get_ice_config_func:
                ice_servers = await get_ice_config_func()
                whatsapp_client._ice_servers = ice_servers

            # Process the webhook request
            raw_body = await request.body()
            raw_body_sha256 = hashlib.sha256(raw_body).hexdigest() if raw_body else "empty"
            logger.debug(
                f"WhatsApp webhook signature check: "
                f"raw_body_length={len(raw_body) if raw_body else 0} "
                f"raw_body_sha256={raw_body_sha256} "
                f"x_hub_signature_256={x_hub_signature_256}"
            )

            result = await whatsapp_client.handle_webhook_request(
                body,
                connection_callback,
                sha256_signature=x_hub_signature_256,
                raw_body=raw_body,
            )
            logger.debug(f"Webhook processed successfully: {result}")
            return {"status": "success", "message": "Webhook processed successfully"}
        except ValueError as ve:
            logger.warning(f"Invalid webhook request format: {ve}")
            session_manager = GLOBALS.get("session_manager")
            if session_manager:
                logger.info("Completing session due to invalid webhook request")
                _end_webrtc_wait(session_manager, x_daily_session_id)
            raise HTTPException(status_code=400, detail=f"Invalid request: {str(ve)}")
        except Exception as e:
            logger.error(f"Internal error processing webhook: {e}")
            session_manager = GLOBALS.get("session_manager")
            if session_manager:
                logger.info("Completing session due to internal error processing webhook")
                _end_webrtc_wait(session_manager, x_daily_session_id)
            raise HTTPException(status_code=500, detail="Internal server error processing webhook")


# ------------------------------------------------------------
# Optional: Observability observers via PIPECAT_SETUP_FILES
# ------------------------------------------------------------
def setup_pcc_observers():
    """Configure observability observers if available."""
    if not feature_manager.is_enabled(FeatureKeys.OBSERVABILITY_OBSERVERS):
        return

    setup_file = "/app/pcc_observers.py"
    existing = environ.get("PIPECAT_SETUP_FILES", "")
    if existing:
        environ["PIPECAT_SETUP_FILES"] = f"{existing}:{setup_file}"
    else:
        environ["PIPECAT_SETUP_FILES"] = setup_file


# Setup conditional routes and features
setup_pcc_observers()
setup_smallwebrtc_routes()


# ------------------------------------------------------------
# Entrypoint
# ------------------------------------------------------------
if __name__ == "__main__":
    # Startup is done; uvicorn owns SIGTERM from here. It installs its own
    # handler in serve(), drains live sessions, then re-raises the signal — the
    # early handler absorbs that once should_exit says uvicorn has handled it,
    # so run() returns and the interpreter exits the way it always has.
    pcc_early_sigterm.defer_to_server(lambda: server.should_exit)
    try:
        server.run()
    except KeyboardInterrupt:
        pass

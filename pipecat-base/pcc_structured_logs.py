"""Structured log emission for Pipecat Cloud bot pods.

The log-collection lane is active only when the ``PCC_LOG_DIR`` environment
variable is set (the PCC operator sets it when a region's log-collection lane
is enabled). Without it, ``install()`` and the lane's other entry points are
no-ops and the runner behaves exactly as before.

The framework's console sink (``add_console_sink``) is added either way. It
renders app.py's text format, or, with ``PCC_LOG_CONSOLE_JSON=true``, one JSON
object per framework record instead, for log collectors that parse JSON lines
(see ``_console_json_line``). It writes to the real stderr in both formats.

Two lanes feed one JSONL file (``$PCC_LOG_DIR/bot.jsonl``), which an in-pod
shipper tails:

- **framework lane** — after app.py configures logging, a loguru sink
  serializes ``logger.*`` calls at or above ``PIPECAT_LOG_LEVEL``.
- **capture lane** — ``install()`` dup2's a pipe over the process's stdout and
  stderr file descriptors; pump threads write the original bytes through to
  the real streams (``kubectl logs`` and any node collector see exactly what
  they saw before) and write each captured line directly to the JSONL writer.
  Because the customer's bot runs inside this
  process, this captures raw ``print()`` output and C-extension writes too.

Record schema (one JSON object per line; the shipper adds pod-constant fields
like namespace/service/deployment):

    @timestamp  RFC 3339 emit time
    stream      "app" (framework logger) | "stdout" | "stderr"
    level       loguru level name (app lane only; raw streams have no level)
    session_id  active session (omitted when none) — app-lane lines carry the
                loguru context value; captured lines are stamped with the
                module-level current session, the latest to start on the pod
    line        the log line body

Capture never dispatches through loguru, so customer console handlers cannot
feed it back into its own pipes. ``install()`` leaves those handlers alone:
import-time logs reach the file as raw console output. After bot import,
app.py adds the structured framework sink and renders its console output to
``console_stream()`` (the saved real stderr), avoiding a second captured copy.
Additional customer console handlers produce their own raw records.
``PIPECAT_LOG_LEVEL`` does not filter import-time logging: until app.py's
post-import setup, the customer's handlers control which messages are emitted
(loguru's default handler accepts DEBUG and above).

Crash durability: after app.py configures framework logging, its file sink
writes and flushes synchronously into the OS page cache, so framework-lane
lines survive a hard process death (``os._exit``, SIGKILL) the instant the
``logger.*`` call returns. Capture-lane lines, including import-time console
logging, have one unavoidable async hop —
the pump thread must read the pipe before the process dies — so a ``print()``
in the final microseconds before a hard exit is best-effort. Bots that want
guaranteed dying words should use the configured framework logger.
"""

import codecs
import json
import logging
import os
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from os import environ

# Emission cap per captured line; passthrough is unaffected (raw bytes are
# always forwarded verbatim).
_MAX_LINE_BYTES = 16 * 1024

# The most a JSON console line may take, all of it, in UTF-8 after escaping:
# under the 16,384 bytes at which a container runtime splits a log line, so
# no record has to be put back together. A longer one loses the middle of its
# `line` to this marker.
_CONSOLE_LINE_LIMIT = 16_000
_CONSOLE_TRIM_MARKER = " ...[truncated]... "
# Longer values are left out (a session id) or cut (a level name, a source),
# so the envelope always leaves room for the marker and the cap holds for any
# input.
_CONSOLE_FIELD_CHARS = 256
# What each ASCII character takes inside a JSON string as json writes it, by
# ensure_ascii (only DEL differs: raw, or \u007f).
_ASCII_ESCAPED_BYTES = {
    ascii_only: [len(json.dumps(chr(code), ensure_ascii=ascii_only)) - 2 for code in range(128)]
    for ascii_only in (False, True)
}

_LOG_FILE_NAME = "bot.jsonl"
_ROTATION_BYTES = 64_000_000  # safety valve; the shipper tails continuously
_RETENTION = 1  # rotated files to keep
_WRITE_RETRY_SECONDS = 5.0

_log_dir = environ.get("PCC_LOG_DIR")
_installed = False
_console_stream = None  # TextIO on the saved real stderr, once installed
_current_session_id = None  # set by run_bot; the latest session to start on this pod
_clear_timer = None
_writer = None
_writer_lock = threading.Lock()

# Held for each write this module makes to the saved real stderr: the JSON
# console sink's, the stderr pump's passthrough, and the status lines. A pipe
# write is atomic only up to PIPE_BUF (4 KiB on Linux), so without it
# forwarded bytes could land inside a JSON line of up to 16,000. Only the
# write is held: a holder waits on nothing but that pipe, where the writers it
# holds up would wait anyway. Nothing under it logs or writes to a captured
# descriptor, so it never waits on a pump. Reentrant, for a signal handler
# whose thread holds it. The sink and the status lines look it up at each
# write, since a forked child replaces it (below); pumps, which no child has,
# take it at install.
_console_lock = threading.RLock()


def _replace_console_lock():
    # In a forked child: the thread that held the lock at fork, a pump say,
    # doesn't exist there, so the child's copy could stay held for good. The
    # child has no pumps, and takes a fresh lock.
    global _console_lock
    _console_lock = threading.RLock()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_replace_console_lock)

# The session the running code belongs to. A websocket pod can take its next
# session while the last one is still finishing, so the slot above can name either.
_session_context: ContextVar[str | None] = ContextVar("pcc_session", default=None)

# What the platform set, read as this module loads. app.py imports it before the
# customer's bot, so a bot calling load_dotenv(override=True) can't loosen it.
_platform_exclude_content = environ.get("PCC_EXCLUDE_CONTENT", "")

# The console format, read as this module loads for the same reason: what the
# deployment's environment says holds, whatever the bot's import does to it.
# Off unless set to "true".
_console_json = environ.get("PCC_LOG_CONSOLE_JSON", "").strip().lower() == "true"

# How long the session slot lingers after a session ends. The pump threads
# emit captured lines asynchronously, so output written in a session's final
# instants (a crashing bot's last words — the case that matters most) is still
# in the pipe when the session exits; an immediate clear would strip its
# attribution. A new session cancels the linger and takes over immediately.
_SESSION_LINGER_SECONDS = 0.25


def enabled() -> bool:
    """True when PCC_LOG_DIR is set and structured emission is in effect."""
    return bool(_log_dir)


def set_current_session(session_id):
    """Record the latest session to start on this pod (None to clear).

    Captured stdout/stderr lines are attributed to this session. They arrive with
    no context to say otherwise, so while one session finishes and the next starts
    they go to the next.

    Clearing is deferred by a short linger (see _SESSION_LINGER_SECONDS) so
    in-flight captured output keeps its attribution; setting is immediate.
    """
    global _current_session_id, _clear_timer
    if _clear_timer is not None:
        _clear_timer.cancel()
        _clear_timer = None
    if session_id is None:

        def _clear():
            global _current_session_id, _clear_timer
            _current_session_id = None
            _clear_timer = None

        _clear_timer = threading.Timer(_SESSION_LINGER_SECONDS, _clear)
        _clear_timer.daemon = True
        _clear_timer.start()
    else:
        _current_session_id = session_id


def current_session():
    """The session a line or a record belongs to, or None between sessions.

    Code running for a session names that session, even once a newer one has
    started on the pod. Anything else gets the slot `set_current_session` keeps.
    """
    return _session_context.get() or _current_session_id


def platform_exclude_content():
    """What the platform set `PCC_EXCLUDE_CONTENT` to when this process started."""
    return _platform_exclude_content


@contextmanager
def session_scope(session_id):
    """Attribute output and records to *session_id* for the block's span.

    Stack this alongside ``logger.contextualize`` in run_bot; the finally
    guarantees the slot clears on every exit path (including early returns),
    unless a newer session has taken it.
    """
    token = _session_context.set(session_id)
    set_current_session(session_id)
    try:
        yield
    finally:
        if _current_session_id == session_id:
            set_current_session(None)
        _session_context.reset(token)


def console_stream():
    """The real stderr stream, bypassing capture for framework console output.

    Using this for the framework's console sink avoids capturing a second
    copy of its structured app records. Customer handlers may still use
    ``sys.stderr`` safely. Returns None before capture is installed.
    """
    return _console_stream


def console_filter(record) -> bool:
    """Keep explicitly tagged raw records off the framework console sink.

    Capture writes directly to the file now, so it never reaches this filter.
    """
    return "pcc_stream" not in record["extra"]


def _app_session_id(extra):
    """The session a framework record names, or None.

    "NONE" is app.py's default outside a session, so it names none.
    """
    session_id = extra.get("session_id")
    if session_id and session_id != "NONE":
        return session_id
    return None


def _utc_time(moment) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _escaped_bytes(char: str, ascii_only: bool) -> int:
    """What *char* takes inside a JSON console line, in bytes."""
    code = ord(char)
    if code < 128:
        return _ASCII_ESCAPED_BYTES[ascii_only][code]
    if ascii_only:
        return 12 if code > 0xFFFF else 6  # \uXXXX, or a surrogate pair of them
    if 0xD800 <= code <= 0xDFFF:
        return 6  # a lone surrogate, written as \udcxx (see _encode_console)
    return len(char.encode("utf-8"))


def _encode_console(payload, ascii_only: bool) -> bytes:
    # This line replaces the text one, so a value the bot bound that JSON
    # can't encode is written as its str rather than lose the line. A lone
    # surrogate (an undecodable file name, say) has no UTF-8 form; it becomes
    # a \u escape, so the bytes measured are the bytes written.
    text = json.dumps({"pcc": payload}, ensure_ascii=ascii_only, separators=(",", ":"), default=str)
    return text.encode("utf-8", errors="backslashreplace")


def _trim_middle(line: str, room: int, ascii_only: bool) -> str:
    """*line*'s head and tail around the marker, taking at most *room* bytes
    escaped, half for each end; the tail gets what the head leaves."""
    head_end = used = 0
    for char in line:
        cost = _escaped_bytes(char, ascii_only)
        if used + cost > room // 2:
            break
        used += cost
        head_end += 1
    tail_start = len(line)
    while tail_start > head_end:
        cost = _escaped_bytes(line[tail_start - 1], ascii_only)
        if used + cost > room:
            break
        used += cost
        tail_start -= 1
    return line[:head_end] + _CONSOLE_TRIM_MARKER + line[tail_start:]


def _fit_console_line(payload, ascii_only: bool) -> bytes:
    """*payload* as a JSON console line within _CONSOLE_LINE_LIMIT bytes.

    An over-long ``line`` keeps its head and its tail, each about half the
    room, and loses the middle. The tail holds an exception's type and
    message unless that last line alone is longer than its half. What the
    trim may take is computed from the escaped sizes, then checked by
    measuring.
    """
    line = payload["line"]
    # Every character takes at least a byte: a line this long is over without
    # encoding it, which matters for a record of megabytes.
    if len(line) <= _CONSOLE_LINE_LIMIT:
        encoded = _encode_console(payload, ascii_only)
        if len(encoded) <= _CONSOLE_LINE_LIMIT:
            return encoded
    payload["line"] = _CONSOLE_TRIM_MARKER
    room = _CONSOLE_LINE_LIMIT - len(_encode_console(payload, ascii_only))
    while True:
        payload["line"] = _trim_middle(line, max(room, 0), ascii_only)
        encoded = _encode_console(payload, ascii_only)
        over = len(encoded) - _CONSOLE_LINE_LIMIT
        # _escaped_bytes counts what json writes, so the first pass fits.
        # Measuring again means a miscount shortens the line rather than
        # writing one past the limit. The envelope's fields are bounded
        # (_CONSOLE_FIELD_CHARS), so the marker alone always fits.
        if over <= 0 or room <= 0:
            return encoded
        room -= over


def _console_json_line(message, ascii_only: bool = False) -> str:
    """One framework record as a JSON console line, without its newline.

    ``{"pcc": {"time", "stream", "level", "source", "session_id", "line"}}``. Only
    ``pcc`` sits at the top level, so a collector that merges a line's keys
    into its own record, and stamps that record's ``@timestamp`` itself, has
    nothing to collide with. With *ascii_only*, everything past ASCII is a
    JSON escape, for a stream that doesn't write UTF-8.

    - ``time``: the record's, RFC 3339 in UTC with microseconds.
    - ``stream``: always ``"app"``; only framework records come this way.
    - ``level``: the Loguru level name, cut to _CONSOLE_FIELD_CHARS.
    - ``source``: where the record was logged, ``module:function:line`` as
      the text format shows it, cut to _CONSOLE_FIELD_CHARS.
    - ``session_id``: as the file lane has it, omitted outside a session, and
      omitted when longer than _CONSOLE_FIELD_CHARS (no index keeps one).
      Always a string: an index that maps it as a keyword rejects a record
      whose session id is an object.
    - ``line``: the message and any exception, as a standard traceback
      without variable values (see add_console_sink). The middle goes when
      the whole line would pass _CONSOLE_LINE_LIMIT.
    """
    try:
        record = message.record
        # As app.py's text format renders {name}:{function}:{line}.
        source = f"{record['name']}:{record['function']}:{record['line']}"
        payload = {
            "time": _utc_time(record["time"]),
            "stream": "app",
            "level": record["level"].name[:_CONSOLE_FIELD_CHARS],
            "source": source[:_CONSOLE_FIELD_CHARS],
        }
        session_id = _app_session_id(record["extra"])
        if session_id and len(str(session_id)) <= _CONSOLE_FIELD_CHARS:
            payload["session_id"] = str(session_id)
        # The sink's "{message}" format, to which Loguru appends its terminator
        # and the formatted exception. A raw record is its message alone.
        payload["line"] = str(message).removesuffix("\n")
        return _fit_console_line(payload, ascii_only).decode("utf-8")
    except Exception:
        # Never let serialization break logging; a marker shaped like any
        # other record instead, as _serialize writes for the file lane.
        marker = {
            "time": _utc_time(datetime.now(timezone.utc)),
            "stream": "app",
            "level": "ERROR",
        }
        if _current_session_id:
            marker["session_id"] = _current_session_id
        marker["line"] = "<pcc_structured_logs: serialization failed>"
        return json.dumps({"pcc": marker})


def _writes_utf8(stream) -> bool:
    try:
        return codecs.lookup(stream.encoding).name == "utf-8"
    except (AttributeError, TypeError, LookupError):
        return False


def add_console_sink(target_logger, level: str, text_format: str):
    """Add the framework's console sink to *target_logger*; returns its id.

    It writes to ``console_stream()`` once capture is installed, otherwise to
    ``sys.stderr``: the real stderr either way, so the capture never collects
    a second copy. It renders *text_format*, unless ``PCC_LOG_CONSOLE_JSON``
    is ``true``: then each record is one JSON line instead (see
    ``_console_json_line``).
    """
    real_stderr = console_stream()
    stream = real_stderr or sys.stderr
    if not _console_json:
        return target_logger.add(stream, format=text_format, level=level, filter=console_filter)
    # The size cap counts UTF-8. A stream that writes anything else (a
    # customer's PYTHONIOENCODING, say) gets pure ASCII, which every such
    # encoding writes byte for byte, so what is counted is what is written.
    ascii_only = not _writes_utf8(stream)
    # Shared with the stderr pump when this is the real stderr it forwards to.
    # Without capture there is no pump; and should capture start later,
    # sys.stderr would be a pipe that only a pump holding this lock drains.
    locked = real_stderr is not None

    def _write(message):
        # One write per record, under the handler's lock, flushed as Loguru
        # flushes a stream sink. The line is built before the lock is taken,
        # and the lock is the module's at this moment: a forked child's own.
        line = _console_json_line(message, ascii_only) + "\n"
        with _console_lock if locked else nullcontext():
            stream.write(line)
            stream.flush()

    return target_logger.add(
        _write,
        # A string format, so Loguru appends the formatted exception
        # (_console_json_line takes the terminator off).
        format="{message}",
        level=level,
        filter=console_filter,
        colorize=False,
        # A standard traceback: from where it was caught, and no variable
        # values. A local can hold a platform-held token, and these lines are
        # collected into what the customer reads. The text sink is unchanged.
        backtrace=False,
        diagnose=False,
    )


def _serialize(record) -> str:
    try:
        extra = record["extra"]
        stream = extra.get("pcc_stream", "app")
        payload = {"@timestamp": record["time"].isoformat(), "stream": stream}
        if stream == "app":
            payload["level"] = record["level"].name
            session_id = _app_session_id(extra)
            if session_id:
                payload["session_id"] = session_id
        else:
            if _current_session_id:
                payload["session_id"] = _current_session_id
        payload["line"] = record["message"]
        return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    except Exception:
        # Never let serialization break logging; emit a marker record instead
        # — one shaped like every other record, so the query that
        # is actually opened can find it. A @timestamp: a store that stamps
        # entries with the record time — Cloud Logging — would otherwise file
        # this line at the moment it was SHIPPED, hours late after a backlog
        # restart and outside any time-range query, and a checkpoint-less
        # re-read would not dedup it. The current session: every store kind
        # filters a session query on session_id, so a marker without one is
        # unreachable from the per-session view no matter what its timestamp
        # says; the module slot is what the raw lane stamps from, and nothing
        # about the malformed record can make it unreadable. A level: the
        # record's own is one of the things that may have raised, but a line
        # that could not be serialised is an error, and without one a store
        # that maps level to severity files it BELOW debug.
        marker = {
            "@timestamp": datetime.now().astimezone().isoformat(),
            "stream": "app",
            "level": "ERROR",
        }
        if _current_session_id:
            marker["session_id"] = _current_session_id
        marker["line"] = "<pcc_structured_logs: serialization failed>"
        return json.dumps(marker)


def write_record(level: str, line: str) -> None:
    """Append one app-lane record to bot.jsonl without going through loguru.

    For a line that must reach the lane whatever loguru's handlers are at that
    moment: a bot module may have replaced them, and before ``install()`` the
    file sink does not exist yet. One ``os.write`` of one JSON line, no
    Python-level lock. No-op when the lane is off; an unwritable directory is
    ignored.
    """
    if not _log_dir:
        return
    payload = {
        "@timestamp": datetime.now().astimezone().isoformat(),
        "stream": "app",
        "level": level,
    }
    if _current_session_id:
        payload["session_id"] = _current_session_id
    payload["line"] = line
    data = (json.dumps(payload, ensure_ascii=False, separators=(",", ":")) + "\n").encode(
        "utf-8", errors="backslashreplace"
    )
    try:
        os.makedirs(_log_dir, exist_ok=True)
        fd = os.open(
            os.path.join(_log_dir, _LOG_FILE_NAME), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o644
        )
        try:
            _write_all(fd, data)
        finally:
            os.close(fd)
    except OSError:
        pass


def _report_file_status(message):
    # Never report a writer failure through a captured descriptor or loguru:
    # that diagnostic would itself be captured and fail to write again.
    try:
        stream = _console_stream or sys.stderr
        with _console_lock:
            stream.write(f"pcc_structured_logs: {message}\n")
            stream.flush()
    except Exception:
        pass


def _report_file_error(error, *, retry=False):
    status = (
        f"structured file emission paused; retrying on the next record after {_WRITE_RETRY_SECONDS:g}s"
        if retry
        else "structured file emission disabled"
    )
    _report_file_status(f"cannot write log file in {_log_dir!r}: {error}; {status}")


class _JsonlWriter(RotatingFileHandler):
    """One synchronous, rotating writer shared by app and capture threads.

    This handler is not attached to the standard-library logger hierarchy.
    Loguru only owns its adapter, so removing Loguru handlers cannot close
    this writer or stop capture. Emergency exit records deliberately bypass
    its lock (see write_record and pcc_early_sigterm).

    After a write error, records are dropped during a five-second cooldown.
    The next record retries synchronously on a fresh stream; no background
    timer or replay queue is needed. Failures and recovery are reported to
    the real stderr, never into capture.
    """

    def __init__(self, path):
        super().__init__(
            path,
            maxBytes=_ROTATION_BYTES,
            backupCount=_RETENTION,
            encoding="utf-8",
            errors="backslashreplace",
        )
        self._retry_at = None

    def write_line(self, serialized: str):
        record = logging.LogRecord("pcc_structured_logs", 0, "", 0, serialized, (), None)
        # handle() serializes rotation, writes and flushes across both pumps
        # and every framework producer. Calling emit() directly would not.
        self.handle(record)

    def emit(self, record):
        recovering = self._retry_at is not None
        if recovering and time.monotonic() < self._retry_at:
            return
        self._retry_at = None
        try:
            if recovering:
                self.stream = self._open()
                # A failed write can leave an incomplete JSON fragment. End
                # that damaged line without truncating any bytes, so it cannot
                # swallow the first recovered record. Emergency appends do not
                # take this lock, so repairing by truncation would be unsafe.
                with open(self.baseFilename, "rb") as existing:
                    existing.seek(0, os.SEEK_END)
                    if existing.tell():
                        existing.seek(-1, os.SEEK_END)
                        if existing.read(1) != b"\n":
                            self.stream.write("\n")
                            self.stream.flush()
            super().emit(record)
        except Exception:
            self.handleError(record)
        # The standard handler consumes write errors through handleError(),
        # which schedules another retry. A normal return alone is not success.
        if recovering and self._retry_at is None:
            _report_file_status(f"structured file emission resumed in {_log_dir!r}")

    def handleError(self, record):
        # Called with the handler lock held. Suppress writes and diagnostics
        # until the next retry, while pumps keep forwarding console bytes.
        error = sys.exc_info()[1]
        self._retry_at = time.monotonic() + _WRITE_RETRY_SECONDS
        stream, self.stream = self.stream, None
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass  # a failed flush/close must not poison the next stream
        _report_file_error(error, retry=True)


def _get_writer():
    global _writer
    if not _log_dir:
        return None
    with _writer_lock:
        if _writer is None:
            try:
                os.makedirs(_log_dir, exist_ok=True)
                _writer = _JsonlWriter(os.path.join(_log_dir, _LOG_FILE_NAME))
            except OSError as error:
                _report_file_error(error)
        return _writer


def add_file_sink(target_logger, level: str):
    """Add the JSONL file sink to *target_logger*; no-op when disabled.

    ``level`` applies to the app lane only — captured raw lines have no level
    and always pass. Returns the sink id, or None when disabled/failed.
    """
    writer = _get_writer()
    if writer is None:
        return None
    try:
        min_level_no = target_logger.level(level).no
    except ValueError:
        min_level_no = 0

    def _file_filter(record) -> bool:
        if "pcc_stream" in record["extra"]:
            return True
        return record["level"].no >= min_level_no

    return target_logger.add(
        lambda message: writer.write_line(_serialize(message.record)),
        format="{message}",
        filter=_file_filter,
        level=0,
        # The shared writer flushes on the emitting thread, preserving dying
        # words even when os._exit/SIGKILL immediately follows logger.*().
        enqueue=False,
    )


class _LineAssembler:
    """Incremental byte-stream -> line splitter with an emission size cap.

    Overlong lines are emitted truncated once, then discarded until the next
    newline (the passthrough still carries the full original bytes).
    """

    def __init__(self, max_line_bytes: int = _MAX_LINE_BYTES):
        self._max = max_line_bytes
        self._buf = b""
        self._discarding = False

    def feed(self, chunk: bytes):
        lines = []
        self._buf += chunk
        while True:
            nl = self._buf.find(b"\n")
            if nl == -1:
                if self._discarding:
                    self._buf = b""
                elif len(self._buf) > self._max:
                    lines.append(self._decode(self._buf[: self._max]) + " ...[truncated]")
                    self._buf = b""
                    self._discarding = True
                break
            line, self._buf = self._buf[:nl], self._buf[nl + 1 :]
            if self._discarding:
                # Tail of a line whose head was already emitted truncated.
                self._discarding = False
                continue
            if len(line) > self._max:
                line = line[: self._max]
            lines.append(self._decode(line))
        return lines

    @staticmethod
    def _decode(raw: bytes) -> str:
        return raw.decode("utf-8", errors="replace").rstrip("\r")


def _write_all(fd: int, data: bytes):
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _passthrough_lock(saved_fd: int, saved_stderr: int):
    """The lock a pump forwards to *saved_fd* under.

    ``_console_lock`` when *saved_fd* is the real stderr, or the same file
    (``2>&1``, a terminal), where the JSON console sink writes. A separate
    stdout gets none, so a stalled stdout never holds up the sink.
    """
    if os.path.samestat(os.fstat(saved_fd), os.fstat(saved_stderr)):
        return _console_lock
    return nullcontext()


def _pump(read_fd: int, passthrough_fd: int, stream_name: str, writer, passthrough_lock):
    assembler = _LineAssembler()
    while True:
        try:
            chunk = os.read(read_fd, 65536)
        except OSError:
            break
        if not chunk:
            break
        try:
            # Only the write is locked: waiting for a chunk to end its line
            # could hold the sink up for as long as a progress bar runs.
            with passthrough_lock:
                _write_all(passthrough_fd, chunk)
        except OSError:
            pass  # keep emitting even if the real stream is gone
        for line in assembler.feed(chunk):
            writer.write_line(
                _serialize(
                    {
                        "time": datetime.now().astimezone(),
                        "extra": {"pcc_stream": stream_name},
                        "message": line,
                    }
                )
            )


def install():
    """Capture stdout/stderr without changing the customer's loguru handlers.

    Must run before the customer's bot module is imported (it may print at
    import time). No-op when PCC_LOG_DIR is unset or already installed.

    Import-time logging is captured as raw console output, preserving the
    default handler for bot modules that remove it themselves. Framework
    structured logging is configured by app.py after the bot module imports.
    """
    global _installed, _console_stream
    if not _log_dir or _installed:
        return
    writer = _get_writer()
    if writer is None:
        return
    _installed = True

    # Save the real streams before capturing. One dup for byte passthrough,
    # one wrapped for loguru console sinks.
    saved_stdout = os.dup(1)
    saved_stderr = os.dup(2)
    _console_stream = os.fdopen(os.dup(2), "w", buffering=1, encoding="utf-8", errors="replace")

    for fd, saved_fd, name in ((1, saved_stdout, "stdout"), (2, saved_stderr, "stderr")):
        read_fd, write_fd = os.pipe()
        os.dup2(write_fd, fd)
        os.close(write_fd)
        threading.Thread(
            target=_pump,
            args=(read_fd, saved_fd, name, writer, _passthrough_lock(saved_fd, saved_stderr)),
            name=f"pcc-log-pump-{name}",
            daemon=True,
        ).start()

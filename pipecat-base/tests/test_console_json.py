"""The framework console sink: app.py's text format, or JSON lines when opted in."""

import io
import json
import os
import re
import signal
import subprocess
import sys
import threading
import time
import warnings
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pcc_structured_logs
import pytest
from loguru import logger

PIPECAT_BASE_DIR = Path(__file__).resolve().parent.parent

# app.py's console format.
TEXT_FORMAT = (
    "{time:YYYY-MM-DD HH:mm:ss.SSS} | "
    "{level: <8} | "
    "{name}:{function}:{line} | "
    "{extra[session_id]} - {message}"
)
UTC_TIME = r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\.\d{6}Z"
LIMIT = pcc_structured_logs._CONSOLE_LINE_LIMIT
MARKER = " ...[truncated]... "


class Utf8Stream(io.StringIO):
    encoding = "utf-8"  # as the real stderr is in the image


class AsciiStream(io.StringIO):
    encoding = "ascii"  # as under PYTHONIOENCODING=ascii


@pytest.fixture
def console(monkeypatch):
    stream = Utf8Stream()
    monkeypatch.setattr(pcc_structured_logs, "console_stream", lambda: stream)
    monkeypatch.setattr(pcc_structured_logs, "_console_json", True)
    return stream


@pytest.fixture
def ascii_console(monkeypatch):
    stream = AsciiStream()
    monkeypatch.setattr(pcc_structured_logs, "console_stream", lambda: stream)
    monkeypatch.setattr(pcc_structured_logs, "_console_json", True)
    return stream


@contextmanager
def console_sink(level="DEBUG"):
    sink_id = pcc_structured_logs.add_console_sink(logger, level, TEXT_FORMAT)
    try:
        yield
    finally:
        logger.remove(sink_id)


def records(stream):
    # Split on newlines only: JSON leaves U+2028 raw, which splitlines() splits on.
    return [json.loads(line) for line in stream.getvalue().split("\n")[:-1]]


def lines(stream):
    return [record["pcc"]["line"] for record in records(stream)]


def test_record_shape(console):
    # 17:04:05 at +02:00 is 15:04:05 UTC.
    moment = datetime(2026, 12, 4, 17, 4, 5, 123456, tzinfo=timezone(timedelta(hours=2)))
    where = {"name": "bot", "function": "run_bot", "line": 42}
    with console_sink(), logger.contextualize(session_id="sess-1"):
        logger.patch(lambda record: record.update(time=moment, **where)).info("hello")
    assert console.getvalue() == (
        '{"pcc":{"time":"2026-12-04T15:04:05.123456Z","stream":"app",'
        '"level":"INFO","source":"bot:run_bot:42","session_id":"sess-1","line":"hello"}}\n'
    )


def test_source_is_rendered_as_the_text_format_renders_it(console):
    text = io.StringIO()
    reference = logger.add(text, format="{name}:{function}:{line}")
    try:
        with console_sink():
            logger.info("here")
            # A module without a __name__, as exec'd code can be.
            logger.patch(lambda record: record.update(name=None)).info("nameless")
    finally:
        logger.remove(reference)
    here, nameless = text.getvalue().splitlines()
    assert here.startswith(f"{__name__}:test_source_is_rendered_as_the_text_format_renders_it:")
    assert nameless.startswith("None:")
    assert [r["pcc"]["source"] for r in records(console)] == [here, nameless]


def test_time_is_the_record_time_in_utc(console):
    with console_sink():
        logger.info("now")
    [record] = records(console)
    assert list(record) == ["pcc"]
    assert re.fullmatch(UTC_TIME, record["pcc"]["time"])
    logged = datetime.strptime(record["pcc"]["time"], "%Y-%m-%dT%H:%M:%S.%fZ")
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    assert abs(now - logged) < timedelta(seconds=10)


@pytest.mark.parametrize("bound", [{"session_id": "NONE"}, {"session_id": ""}, {}])
def test_session_id_is_omitted_outside_a_session(console, bound):
    with console_sink():
        logger.bind(**bound).info("outside")
    [record] = records(console)
    assert list(record["pcc"]) == ["time", "stream", "level", "source", "line"]


def test_session_id_comes_from_the_session_context(console):
    with console_sink():
        with logger.contextualize(session_id="sess-ctx"):
            logger.info("inside")
        logger.bind(session_id="NONE").info("after")
    inside, after = records(console)
    assert inside["pcc"]["session_id"] == "sess-ctx"
    assert "session_id" not in after["pcc"]


def test_level_name_and_level_filter(console):
    with console_sink(level="INFO"):
        logger.debug("below the level")
        logger.warning("a warning")
        logger.log("SUCCESS", "a success")
    assert [(r["pcc"]["level"], r["pcc"]["line"]) for r in records(console)] == [
        ("WARNING", "a warning"),
        ("SUCCESS", "a success"),
    ]


SECRET = "local-secret-value-5f3a"


def failing_call():
    token = SECRET
    raise ValueError("boom" if token else "")


def test_exception_is_a_standard_traceback_without_variable_values(console):
    # The control: Loguru's diagnose, on by default and kept by the text sink,
    # shows the local's value.
    shown = io.StringIO()
    control = logger.add(shown, format="{message}", backtrace=False, diagnose=True)
    try:
        with console_sink():
            try:
                failing_call()
            except ValueError:
                logger.exception("handled")
    finally:
        logger.remove(control)
    assert SECRET in shown.getvalue()
    [line] = lines(console)
    assert SECRET not in line
    assert line.startswith("handled\nTraceback (most recent call last):\n")
    assert 'raise ValueError("boom" if token else "")' in line
    assert line.endswith("ValueError: boom")
    # From where it was caught: this test's frame and failing_call's, with no
    # backtrace markers above them.
    assert line.count('File "') == 2
    assert "> File" not in line
    assert len(console.getvalue().split("\n")) == 2


def test_multiline_message_stays_one_line(console):
    with console_sink():
        logger.info("first\nsecond\r\nthird")
    assert console.getvalue().count("\n") == 1
    assert lines(console) == ["first\nsecond\r\nthird"]


def test_braces_and_unicode_survive_unescaped(console):
    message = 'snowman \u2603, robot \U0001f916, {braces}, "quotes"'
    with console_sink():
        logger.info(message)
    assert lines(console) == [message]
    assert "\u2603" in console.getvalue()


def test_lone_surrogate_is_written_as_an_escape(console):
    with console_sink():
        logger.info("bad \udcff name")
    assert "\\udcff" in console.getvalue()
    console.getvalue().encode("utf-8")  # nothing unencodable is written
    assert lines(console) == ["bad \udcff name"]


def written(stream):
    """The bytes of each line written, without its newline."""
    return [line.encode("utf-8") for line in stream.getvalue().split("\n")[:-1]]


def test_line_at_the_limit_is_kept_and_one_byte_over_is_trimmed(console):
    with console_sink():
        logger.info("")
    [envelope] = written(console)
    console.seek(0)
    console.truncate()
    message = "x" * (LIMIT - len(envelope))
    with console_sink():
        logger.info(message)
        logger.info(message + "x")
    at_limit, over = written(console)
    assert len(at_limit) == LIMIT
    assert json.loads(at_limit)["pcc"]["line"] == message
    assert len(over) <= LIMIT
    head, tail = json.loads(over)["pcc"]["line"].split(MARKER)
    assert head == "x" * len(head) and tail == "x" * len(tail)


def test_long_traceback_keeps_its_exception_at_the_end(console):
    with console_sink():
        try:
            try:
                raise KeyError("k" * 40_000)
            except KeyError as cause:
                raise ValueError("the final words") from cause
        except ValueError:
            logger.exception("handled")
    [line_bytes] = written(console)
    assert len(line_bytes) <= LIMIT
    head, tail = json.loads(line_bytes)["pcc"]["line"].split(MARKER)
    assert head.startswith("handled\nTraceback (most recent call last):")
    assert "The above exception was the direct cause" in tail
    assert tail.endswith("ValueError: the final words")


# Quotes, a backslash, control characters, DEL (raw in UTF-8, escaped in
# ASCII), non-ASCII up to four bytes, a line separator JSON leaves raw, and a
# lone surrogate: most cost more escaped.
ESCAPED = '"\\\x01\x1f\x7f\n\t\u2603\U0001f916\u2028\udcff'


def test_heavily_escaped_line_stays_within_the_limit(console):
    message = ESCAPED * 3000
    with console_sink(), logger.contextualize(session_id="sess-escaped"):
        logger.info(message)
    [line_bytes] = written(console)
    # Within the limit, and no more than one character's escape short of it.
    assert LIMIT - 6 <= len(line_bytes) <= LIMIT
    record = json.loads(line_bytes)["pcc"]
    assert record["session_id"] == "sess-escaped"
    head, tail = record["line"].split(MARKER)
    assert head and tail
    assert message.startswith(head) and message.endswith(tail)


def test_del_counts_as_the_one_byte_it_is_written_as(console):
    message = "\x7f" * 20_000
    with console_sink():
        logger.info(message)
    [line_bytes] = written(console)
    assert LIMIT - 1 <= len(line_bytes) <= LIMIT


def test_ascii_stream_is_written_as_escapes_within_the_limit(ascii_console):
    message = ESCAPED * 3000
    with console_sink():
        logger.info("robot \U0001f916")
        logger.info(message)
    short, long = ascii_console.getvalue().split("\n")[:-1]
    # Every byte is ASCII, so any ASCII-compatible encoding writes what was counted.
    assert short.isascii() and long.isascii()
    assert json.loads(short)["pcc"]["line"] == "robot \U0001f916"
    # A four-byte character is the widest escape, a surrogate pair: 12 bytes.
    assert LIMIT - 12 <= len(long) <= LIMIT
    head, tail = json.loads(long)["pcc"]["line"].split(MARKER)
    assert head and tail
    assert message.startswith(head) and message.endswith(tail)


@pytest.mark.parametrize(
    ("encoding", "utf8"),
    [("utf-8", True), ("UTF8", True), ("ascii", False), ("latin-1", False), (None, False)],
)
def test_only_a_utf8_stream_gets_raw_non_ascii(encoding, utf8):
    stream = SimpleNamespace(encoding=encoding)
    assert pcc_structured_logs._writes_utf8(stream) is utf8


def test_a_huge_line_is_never_encoded_whole(console, monkeypatch):
    sizes = []
    encode = pcc_structured_logs._encode_console

    def measured(payload, ascii_only):
        sizes.append(len(payload["line"]))
        return encode(payload, ascii_only)

    monkeypatch.setattr(pcc_structured_logs, "_encode_console", measured)
    with console_sink():
        logger.info("x" * 1_000_000)
    [line_bytes] = written(console)
    assert len(line_bytes) <= LIMIT
    assert sizes and max(sizes) < LIMIT


def test_an_oversized_session_id_is_left_out(console):
    with console_sink():
        logger.bind(session_id="s" * 20_000).info("kept")
        logger.bind(session_id="s" * 256).info("kept too")
    [over, at_bound] = written(console)
    assert len(over) <= LIMIT
    record = json.loads(over)["pcc"]
    assert list(record) == ["time", "stream", "level", "source", "line"]
    assert (record["stream"], record["level"], record["line"]) == ("app", "INFO", "kept")
    assert json.loads(at_bound)["pcc"]["session_id"] == "s" * 256


def fake_message(text, *, level="INFO", name="bot", function="run_bot", session_id=None):
    class Message(str):
        record = {
            "time": datetime.now(timezone.utc),
            "level": SimpleNamespace(name=level),
            "name": name,
            "function": function,
            "line": 42,
            "extra": {"session_id": session_id} if session_id else {},
        }

    return Message(text)


def test_an_oversized_level_name_is_cut():
    out = pcc_structured_logs._console_json_line(fake_message("x" * 20_000, level="L" * 17_000))
    assert len(out.encode("utf-8")) <= LIMIT
    record = json.loads(out)["pcc"]
    assert record["level"] == "L" * 256
    assert MARKER in record["line"]


def test_a_long_source_is_cut_and_the_line_still_fits(console):
    where = {"name": "m" * 20_000, "function": "f" * 20_000, "line": 7}
    with console_sink():
        logger.patch(lambda record: record.update(**where)).info("short")
        logger.patch(lambda record: record.update(**where)).info("x" * 20_000)
    short, long = written(console)
    assert json.loads(short)["pcc"]["source"] == "m" * 256
    assert json.loads(short)["pcc"]["line"] == "short"
    assert LIMIT - 1 <= len(long) <= LIMIT
    record = json.loads(long)["pcc"]
    assert record["source"] == "m" * 256
    head, tail = record["line"].split(MARKER)
    assert head == "x" * len(head) and tail == "x" * len(tail)
    assert len(head) > 7000 and len(tail) > 7000


def test_the_widest_envelope_still_leaves_the_line_room():
    # Every bounded field at its 256-character bound, each character the
    # widest escape there is, on a stream that takes ASCII only.
    robots = "\U0001f916" * 300
    message = fake_message(
        ESCAPED * 3000, level=robots, name=robots, function=robots, session_id=robots[:256]
    )
    out = pcc_structured_logs._console_json_line(message, ascii_only=True)
    assert out.isascii()
    assert LIMIT - 12 <= len(out) <= LIMIT
    record = json.loads(out)["pcc"]
    assert record["level"] == record["source"] == record["session_id"] == robots[:256]
    head, tail = record["line"].split(MARKER)
    assert head and tail
    assert (ESCAPED * 3000).startswith(head) and (ESCAPED * 3000).endswith(tail)


class DiscardingWriter:
    def write_line(self, serialized):
        pass


def test_forwarded_stderr_never_lands_inside_a_json_line(monkeypatch):
    # The real stderr is a pipe read more slowly than it is written, so a
    # long JSON line has to wait for room part way through: the moment the
    # stderr pump's forwarded bytes could get in, but for the shared lock.
    real_read, real_write = os.pipe()
    captured_read, captured_write = os.pipe()
    stream = os.fdopen(os.dup(real_write), "w", buffering=1, encoding="utf-8")
    monkeypatch.setattr(pcc_structured_logs, "console_stream", lambda: stream)
    monkeypatch.setattr(pcc_structured_logs, "_console_json", True)
    received = bytearray()

    def drain():
        while chunk := os.read(real_read, 1024):
            received.extend(chunk)
            time.sleep(0.0002)

    # Output the bot writes to stderr, for as long as the records are logged.
    noise_line = b"#" * 1000 + b"\n"
    logged = threading.Event()
    noise_lines = 0

    def make_noise():
        nonlocal noise_lines
        while not logged.is_set():
            pcc_structured_logs._write_all(captured_write, noise_line)
            noise_lines += 1

    pump = threading.Thread(
        target=pcc_structured_logs._pump,
        args=(
            captured_read,
            real_write,
            "stderr",
            DiscardingWriter(),
            pcc_structured_logs._passthrough_lock(real_write, real_write),
        ),
        daemon=True,
    )
    reader = threading.Thread(target=drain, daemon=True)
    noise = threading.Thread(target=make_noise, daemon=True)
    try:
        pump.start()
        reader.start()
        noise.start()
        with console_sink():
            for _ in range(40):
                logger.info("x" * 15_000)
    finally:
        logged.set()
        noise.join(30)
        os.close(captured_write)
        pump.join(30)
        os.close(real_write)
        stream.close()
    reader.join(30)
    os.close(captured_read)
    os.close(real_read)
    assert not (noise.is_alive() or pump.is_alive() or reader.is_alive())

    # Every JSON line parses whole, up to its own newline, and every forwarded
    # byte arrived.
    output = bytes(received)
    starts = [match.start() for match in re.finditer(rb'\{"pcc":', output)]
    assert len(starts) == 40
    for start in starts:
        line = output[start : output.index(b"\n", start)]
        assert json.loads(line)["pcc"]["line"] == "x" * 15_000
    assert noise_lines and output.count(b"#") == noise_lines * 1000


@pytest.mark.skipif(not hasattr(os, "fork"), reason="needs fork")
def test_a_forked_child_logs_though_the_lock_was_held_at_fork(console):
    # A pump forwarding at the moment the bot forks a worker: the thread that
    # holds the lock doesn't exist in the child.
    held, release = threading.Event(), threading.Event()

    def hold():
        with pcc_structured_logs._console_lock:
            held.set()
            release.wait(30)

    holder = threading.Thread(target=hold, daemon=True)
    holder.start()
    try:
        assert held.wait(5)
        with console_sink():
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", DeprecationWarning)  # forking with threads
                pid = os.fork()
            if pid == 0:
                code = 1
                try:
                    logger.info("from the child")
                    code = 0
                finally:
                    os._exit(code)
            deadline = time.monotonic() + 5
            while not (status := os.waitpid(pid, os.WNOHANG))[0]:
                if time.monotonic() > deadline:
                    os.kill(pid, signal.SIGKILL)
                    os.waitpid(pid, 0)
                    pytest.fail("the forked child hung on its first record")
                time.sleep(0.02)
        assert os.waitstatus_to_exitcode(status[1]) == 0
    finally:
        release.set()
        holder.join(5)


def test_only_the_real_stderr_shares_the_console_lock():
    stderr_read, stderr_write = os.pipe()
    stdout_read, stdout_write = os.pipe()
    also_stderr = os.dup(stderr_write)
    try:
        lock = pcc_structured_logs._console_lock
        assert pcc_structured_logs._passthrough_lock(stderr_write, stderr_write) is lock
        # 2>&1 or a terminal: one file behind both descriptors.
        assert pcc_structured_logs._passthrough_lock(also_stderr, stderr_write) is lock
        assert pcc_structured_logs._passthrough_lock(stdout_write, stderr_write) is not lock
    finally:
        for fd in (stderr_read, stderr_write, stdout_read, stdout_write, also_stderr):
            os.close(fd)


def test_raw_record_is_its_message(console):
    with console_sink():
        logger.opt(raw=True).info("raw text\n")
    assert lines(console) == ["raw text"]


def test_color_markup_is_stripped(console):
    with console_sink():
        logger.opt(colors=True).info("<red>red</red> text")
    assert lines(console) == ["red text"]
    assert "\x1b[" not in console.getvalue()


def test_captured_lines_stay_off_the_console(console):
    with console_sink():
        logger.bind(pcc_stream="stdout").info("captured")
    assert console.getvalue() == ""


def test_unencodable_session_value_is_written_as_text(console):
    class SessionId:
        def __str__(self):
            return "sess-object"

    with console_sink():
        logger.bind(session_id=SessionId()).info("kept")
        logger.bind(session_id={"an": "object"}).info("as text")
        logger.bind(session_id=42).info("a number")
    kept, as_text, number = records(console)
    assert kept["pcc"]["session_id"] == "sess-object"
    assert kept["pcc"]["line"] == "kept"
    # Never an object or a number: the index maps session_id as a keyword.
    assert as_text["pcc"]["session_id"] == "{'an': 'object'}"
    assert number["pcc"]["session_id"] == "42"


def test_serialization_failure_yields_a_marker_record():
    class Broken(str):
        record = {"extra": {}}

    with pcc_structured_logs.session_scope("sess-marker"):
        out = json.loads(pcc_structured_logs._console_json_line(Broken("x")))
    assert list(out) == ["pcc"]
    assert list(out["pcc"]) == ["time", "stream", "level", "session_id", "line"]
    assert re.fullmatch(UTC_TIME, out["pcc"]["time"])
    assert out["pcc"]["stream"] == "app"
    assert out["pcc"]["level"] == "ERROR"
    assert out["pcc"]["session_id"] == "sess-marker"
    assert "serialization failed" in out["pcc"]["line"]


def test_without_capture_it_writes_to_stderr(monkeypatch, capsys):
    monkeypatch.setattr(pcc_structured_logs, "_console_json", True)
    monkeypatch.setattr(pcc_structured_logs, "_console_stream", None)
    with console_sink():
        logger.info("to stderr")
    out, err = capsys.readouterr()
    assert '"line":"to stderr"' not in out
    [line] = [line for line in err.splitlines() if '"line":"to stderr"' in line]
    assert json.loads(line)["pcc"]["line"] == "to stderr"


def test_off_writes_the_text_format_unchanged(monkeypatch):
    stream = io.StringIO()
    monkeypatch.setattr(pcc_structured_logs, "console_stream", lambda: stream)
    monkeypatch.setattr(pcc_structured_logs, "_console_json", False)
    today = io.StringIO()
    # app.py's console sink before the JSON format existed.
    reference = logger.add(
        today, format=TEXT_FORMAT, level="INFO", filter=pcc_structured_logs.console_filter
    )
    try:
        with console_sink(level="INFO"):
            logger.bind(session_id="NONE").info("outside a session")
            logger.bind(session_id="NONE").debug("below the level")
            with logger.contextualize(session_id="sess-1"):
                logger.warning("in a session {braces}")
                try:
                    raise ValueError("boom")
                except ValueError:
                    logger.exception("handled")
            logger.bind(session_id="NONE", pcc_stream="stdout").info("captured")
    finally:
        logger.remove(reference)
    written = stream.getvalue()
    assert written == today.getvalue()
    assert "NONE - outside a session\n" in written
    assert "sess-1 - in a session {braces}\n" in written
    assert "ValueError: boom" in written
    assert "below the level" not in written and "captured" not in written
    assert '"pcc"' not in written


@pytest.mark.parametrize(
    ("value", "expected"),
    [(None, False), ("true", True), (" TRUE ", True), ("false", False), ("1", False), ("", False)],
)
def test_only_true_turns_it_on(value, expected):
    env = {k: v for k, v in os.environ.items() if k != "PCC_LOG_CONSOLE_JSON"}
    if value is not None:
        env["PCC_LOG_CONSOLE_JSON"] = value
    proc = subprocess.run(
        [sys.executable, "-c", "import pcc_structured_logs as m; print(m._console_json)"],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        cwd=str(PIPECAT_BASE_DIR),
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == str(expected)

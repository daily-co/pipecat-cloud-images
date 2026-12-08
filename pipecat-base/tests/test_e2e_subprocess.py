"""End-to-end proof in a subprocess (install() rewires real fds — never do
that inside the pytest process).

The child mimics app.py's structure: install → logger setup (console with
filter + file sink) → a session (contextualize + session_scope) emitting a
framework line and a print, plus stderr and out-of-session output. Asserts:

- passthrough: the child's real stdout/stderr still carry everything
  (kubectl-logs equivalence), with no duplicated console rendering;
- the JSONL file carries every line with the right stream/level/session.
"""

import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

PIPECAT_BASE_DIR = Path(__file__).resolve().parent.parent

CHILD = textwrap.dedent(
    """
    import sys

    import pcc_structured_logs
    pcc_structured_logs.install()

    from loguru import logger

    logger.remove()
    logger.add(
        pcc_structured_logs.console_stream() or sys.stderr,
        format="{extra[session_id]} - {message}",
        level="DEBUG",
        filter=pcc_structured_logs.console_filter,
    )
    pcc_structured_logs.add_file_sink(logger, "DEBUG")
    logger.configure(extra={"session_id": "NONE"})

    with (
        logger.contextualize(session_id="sess-e2e"),
        pcc_structured_logs.session_scope("sess-e2e"),
    ):
        logger.info("framework line")
        print("printed in session")
        sys.stderr.write("stderr in session\\n")
        sys.stdout.flush()
        sys.stderr.flush()

    # The session slot lingers briefly after session end (so in-flight captured
    # output keeps its attribution); wait it out before the unattributed line.
    import time
    time.sleep(pcc_structured_logs._SESSION_LINGER_SECONDS + 0.2)

    print("printed outside session")
    sys.stdout.flush()

    time.sleep(0.3)   # let the pump threads drain the pipes
    logger.remove()
    """
)


def run_child(tmp_path):
    return subprocess.run(
        [sys.executable, "-c", CHILD],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PCC_LOG_DIR": str(tmp_path)},
        cwd=str(PIPECAT_BASE_DIR),
    )


def test_end_to_end(tmp_path):
    proc = run_child(tmp_path)
    assert proc.returncode == 0, proc.stderr

    # --- passthrough: kubectl-logs equivalence ---
    assert "printed in session" in proc.stdout
    assert "printed outside session" in proc.stdout
    assert "stderr in session" in proc.stderr
    # Framework line rendered once by the console sink (on real stderr).
    assert proc.stderr.count("sess-e2e - framework line") == 1
    # Captured lines are NOT re-rendered by the console sink (filter works):
    # each appears exactly once across the real streams.
    assert proc.stdout.count("printed in session") == 1
    assert proc.stderr.count("printed in session") == 0

    # --- the structured lane ---
    records = [
        json.loads(line) for line in (tmp_path / "bot.jsonl").read_text().splitlines() if line
    ]
    assert len(records) == 4
    assert len({r["line"] for r in records}) == len(records)
    by_line = {r["line"]: r for r in records}

    fw = by_line["framework line"]
    assert fw["stream"] == "app"
    assert fw["level"] == "INFO"
    assert fw["session_id"] == "sess-e2e"
    assert fw["@timestamp"]

    printed = by_line["printed in session"]
    assert printed["stream"] == "stdout"
    assert "level" not in printed
    assert printed["session_id"] == "sess-e2e"

    err = by_line["stderr in session"]
    assert err["stream"] == "stderr"
    assert err["session_id"] == "sess-e2e"

    outside = by_line["printed outside session"]
    assert outside["stream"] == "stdout"
    assert "session_id" not in outside


CRASH_CHILD = textwrap.dedent(
    """
    import os
    import sys
    import time

    import pcc_structured_logs
    pcc_structured_logs.install()

    from loguru import logger

    logger.remove()
    logger.add(
        pcc_structured_logs.console_stream() or sys.stderr,
        format="{extra[session_id]} - {message}",
        level="DEBUG",
        filter=pcc_structured_logs.console_filter,
    )
    pcc_structured_logs.add_file_sink(logger, "DEBUG")
    logger.configure(extra={"session_id": "NONE"})

    with (
        logger.contextualize(session_id="sess-crash"),
        pcc_structured_logs.session_scope("sess-crash"),
    ):
        logger.info("pre-crash line")
        print("crash-tail stdout marker", flush=True)
        time.sleep(0.05)  # one pump-thread beat: the capture lane's async hop
        logger.error("these are the dying words")
        os._exit(17)  # hard death: no atexit, no flush, no loguru teardown
    """
)


def test_crash_tail_survives_hard_exit(tmp_path):
    """Framework-lane lines written in the final microseconds before
    os._exit must be on disk (synchronous line-buffered writes to the page
    cache) — with enqueue=True this deterministically loses the dying words.
    The captured stdout marker gets one pump beat (50ms) — the capture lane's
    documented best-effort hop — and must also survive."""
    proc = subprocess.run(
        [sys.executable, "-c", CRASH_CHILD],
        capture_output=True,
        text=True,
        timeout=30,
        env={**os.environ, "PCC_LOG_DIR": str(tmp_path)},
        cwd=str(PIPECAT_BASE_DIR),
    )
    assert proc.returncode == 17

    records = [
        json.loads(line) for line in (tmp_path / "bot.jsonl").read_text().splitlines() if line
    ]
    assert len(records) == 3
    assert len({r["line"] for r in records}) == len(records)
    by_line = {r["line"]: r for r in records}

    # The last framework record before death — the whole point of this test.
    dying = by_line["these are the dying words"]
    assert dying["level"] == "ERROR"
    assert dying["session_id"] == "sess-crash"

    assert by_line["pre-crash line"]["session_id"] == "sess-crash"

    marker = by_line["crash-tail stdout marker"]
    assert marker["stream"] == "stdout"
    assert marker["session_id"] == "sess-crash"


# app.py's console setup through add_console_sink, which PCC_LOG_CONSOLE_JSON
# switches to JSON lines. Nothing but the console sink writes to stderr here.
CONSOLE_CHILD = textwrap.dedent(
    """
    import sys
    import time

    import pcc_structured_logs
    pcc_structured_logs.install()

    from loguru import logger

    logger.remove()
    pcc_structured_logs.add_console_sink(logger, "DEBUG", "{extra[session_id]} - {message}")
    pcc_structured_logs.add_file_sink(logger, "DEBUG")
    logger.configure(extra={"session_id": "NONE"})

    logger.info("before the session")
    with (
        logger.contextualize(session_id="sess-json"),
        pcc_structured_logs.session_scope("sess-json"),
    ):
        logger.info("framework line")
        try:
            raise ValueError("boom")
        except ValueError:
            logger.exception("handled")
        print("printed in session")
        sys.stdout.flush()

    time.sleep(0.3)   # let the pump threads drain the pipes
    logger.remove()
    """
)


def run_console_child(tmp_path, *, log_dir, console_json):
    env = {k: v for k, v in os.environ.items() if k not in ("PCC_LOG_DIR", "PCC_LOG_CONSOLE_JSON")}
    if log_dir:
        env["PCC_LOG_DIR"] = str(tmp_path)
    if console_json:
        env["PCC_LOG_CONSOLE_JSON"] = "true"
    proc = subprocess.run(
        [sys.executable, "-c", CONSOLE_CHILD],
        capture_output=True,
        text=True,
        timeout=30,
        env=env,
        cwd=str(PIPECAT_BASE_DIR),
    )
    assert proc.returncode == 0, proc.stderr
    return proc


def file_records(tmp_path):
    return [json.loads(line) for line in (tmp_path / "bot.jsonl").read_text().splitlines() if line]


@pytest.mark.parametrize("log_dir", [True, False], ids=["log-lane", "no-log-lane"])
def test_json_console_replaces_the_text_line(tmp_path, log_dir):
    proc = run_console_child(tmp_path, log_dir=log_dir, console_json=True)

    # Every stderr line is one JSON record, each framework record exactly once,
    # with no text rendering beside it.
    console = [json.loads(line) for line in proc.stderr.splitlines()]
    assert all(list(record) == ["pcc"] for record in console)
    by_line = {record["pcc"]["line"].split("\n")[0]: record["pcc"] for record in console}
    assert len(console) == len(by_line) == 3
    assert "session_id" not in by_line["before the session"]
    assert by_line["framework line"]["session_id"] == "sess-json"
    assert by_line["framework line"]["level"] == "INFO"
    handled = by_line["handled"]
    assert handled["level"] == "ERROR"
    assert handled["session_id"] == "sess-json"
    assert handled["line"].startswith("handled\nTraceback")
    assert handled["line"].endswith("ValueError: boom")
    assert "sess-json - framework line" not in proc.stderr

    # Raw output stays as it was.
    assert proc.stdout == "printed in session\n"

    if not log_dir:
        assert list(tmp_path.iterdir()) == []
        return
    # The file lane has each framework record once, as before, and never
    # captured the JSON console line.
    records = file_records(tmp_path)
    assert [(r["stream"], r.get("session_id"), r["line"]) for r in records] == [
        ("app", None, "before the session"),
        ("app", "sess-json", "framework line"),
        ("app", "sess-json", "handled"),
        ("stdout", "sess-json", "printed in session"),
    ]
    assert not any('"pcc"' in r["line"] for r in records)


def test_unset_keeps_the_text_console_and_the_file_lane(tmp_path):
    (tmp_path / "off").mkdir()
    (tmp_path / "on").mkdir()
    off = run_console_child(tmp_path / "off", log_dir=True, console_json=False)
    on = run_console_child(tmp_path / "on", log_dir=True, console_json=True)

    assert off.stderr.count("NONE - before the session\n") == 1
    assert off.stderr.count("sess-json - framework line\n") == 1
    assert off.stderr.count("sess-json - handled\n") == 1
    assert "ValueError: boom" in off.stderr
    assert '"pcc"' not in off.stderr
    assert off.stdout == on.stdout == "printed in session\n"

    # The file lane's records are the same either way, timestamps aside.
    def shape(records):
        return [{k: v for k, v in r.items() if k != "@timestamp"} for r in records]

    assert shape(file_records(tmp_path / "off")) == shape(file_records(tmp_path / "on"))


# The real app.py, which sets the console sink up as an image does, over a
# stub of the customer's bot module.
APP_CHILD = textwrap.dedent(
    """
    import sys
    import types

    stub = types.ModuleType("bot")

    async def bot(args):
        return None

    stub.bot = bot
    sys.modules["bot"] = stub

    import app
    from loguru import logger

    logger.info("wired through app")
    logger.info("robot \\U0001f916")
    logger.info("\\u2603" * 7000)
    """
)
# app.py's session_logger_format, for a record logged outside a session.
APP_TEXT_LINE = re.compile(
    rb"\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \| INFO     \| "
    rb"__main__:<module>:\d+ \| NONE - wired through app"
)


def run_app_child(tmp_path, *, log_dir, console_json, io_encoding=None):
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("PCC_LOG_DIR", "PCC_LOG_CONSOLE_JSON", "PYTHONIOENCODING")
    }
    if log_dir:
        env["PCC_LOG_DIR"] = str(tmp_path)
    if console_json:
        env["PCC_LOG_CONSOLE_JSON"] = "true"
    if io_encoding:
        env["PYTHONIOENCODING"] = io_encoding
    proc = subprocess.run(
        [sys.executable, "-c", APP_CHILD],
        capture_output=True,
        timeout=60,
        env=env,
        cwd=str(PIPECAT_BASE_DIR),
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    return proc


def console_records(stderr: bytes):
    return [json.loads(line) for line in stderr.split(b"\n") if line.startswith(b'{"pcc":')]


@pytest.mark.parametrize("log_dir", [True, False], ids=["log-lane", "no-log-lane"])
@pytest.mark.parametrize("console_json", [True, False], ids=["json", "text"])
def test_app_sets_the_console_format_from_the_variable(tmp_path, console_json, log_dir):
    proc = run_app_child(tmp_path, log_dir=log_dir, console_json=console_json)
    wired = [line for line in proc.stderr.split(b"\n") if b"wired through app" in line]
    assert len(wired) == 1
    # Where the record was logged, as the text line shows it between its bars.
    wired_at = APP_CHILD.splitlines().index('logger.info("wired through app")') + 1
    source = f"__main__:<module>:{wired_at}"
    if console_json:
        record = json.loads(wired[0])["pcc"]
        assert (record["stream"], record["level"], record["source"], record["line"]) == (
            "app",
            "INFO",
            source,
            "wired through app",
        )
        assert "session_id" not in record
        # Every framework record is JSON; none is in the text format.
        assert b"| NONE - " not in proc.stderr
        lines = {r["pcc"]["line"] for r in console_records(proc.stderr)}
        assert "robot \U0001f916" in lines
    else:
        assert APP_TEXT_LINE.fullmatch(wired[0])
        assert f"| {source} |".encode() in wired[0]
        assert b'{"pcc":' not in proc.stderr
    if log_dir:
        records = file_records(tmp_path)
        assert [r["stream"] for r in records if r["line"] == "wired through app"] == ["app"]
        assert not any('"pcc"' in r["line"] for r in records)


def test_app_json_console_on_a_non_utf8_stderr(tmp_path):
    # No log lane, so the sink writes to sys.stderr, here an ASCII stream.
    proc = run_app_child(tmp_path, log_dir=False, console_json=True, io_encoding="ascii")
    proc.stderr.decode("ascii")  # every byte written is ASCII
    written = [line for line in proc.stderr.split(b"\n") if line.startswith(b'{"pcc":')]
    assert written and all(len(line) <= 16_000 for line in written)
    lines = [json.loads(line)["pcc"]["line"] for line in written]
    assert "robot \U0001f916" in lines
    [snowmen] = [line for line in lines if line.startswith("☃")]
    assert " ...[truncated]... " in snowmen

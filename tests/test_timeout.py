"""Tests for the per-run timeout, driven by a real fake-CLI process."""

import asyncio
import sys
import textwrap
import time

import pytest

from gemini_agent_sdk import ErrorEvent, GeminiCli, GeminiOptions, InitEvent

INIT = '{"type": "init", "session_id": "s1", "model": "fake"}'
RESULT = '{"type": "result", "response": "Done"}'

# A process that appends to a file for as long as it is alive.
HEARTBEAT = """
import signal, sys, time
if sys.argv[2] == "stubborn":
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
for _ in range(200):
    with open(sys.argv[1], "a") as f:
        f.write(".")
    time.sleep(0.05)
"""


def make_cli(tmp_path, body, timeout):
    """Create a fake `gemini` executable that runs the Python code in body."""
    script = tmp_path / "fake_gemini.py"
    script.write_text(
        "import subprocess, sys, time\n"
        "def emit(line): print(line, flush=True)\n" + textwrap.dedent(body)
    )
    if sys.platform == "win32":
        launcher = tmp_path / "gemini.cmd"
        launcher.write_text(f'@"{sys.executable}" "{script}" %*\n')
    else:
        # No `exec`, so the CLI is a child of the launcher, as on Windows.
        launcher = tmp_path / "gemini"
        launcher.write_text(f'#!/bin/sh\n"{sys.executable}" "{script}" "$@"\nexit $?\n')
        launcher.chmod(0o755)
    return GeminiCli(GeminiOptions(gemini_path=str(launcher), timeout=timeout))


def spawn_heartbeat(tmp_path, mode="normal"):
    """Fake-CLI code that starts a heartbeat child, and the file it writes."""
    child = tmp_path / "heartbeat.py"
    child.write_text(HEARTBEAT)
    beat = tmp_path / "beat.txt"
    code = (
        f"subprocess.Popen([sys.executable, {str(child)!r}, {str(beat)!r}, {mode!r}])\n"
        "import os\n"
        f"while not os.path.exists({str(beat)!r}): time.sleep(0.02)\n"
    )
    return code, beat


async def assert_stopped(beat):
    assert beat.exists(), "the child process never started"
    await asyncio.sleep(0.3)
    size = beat.stat().st_size
    await asyncio.sleep(0.5)
    assert beat.stat().st_size == size, "the child process is still running"


@pytest.mark.asyncio
async def test_timeout_ends_run_with_fatal_error(tmp_path):
    cli = make_cli(
        tmp_path, f"emit({INIT!r}); time.sleep(8); emit({RESULT!r})", timeout=2
    )
    start = time.monotonic()
    events = [event async for event in cli.run("hi")]

    assert time.monotonic() - start < 6
    assert isinstance(events[0], InitEvent)
    assert events[1:] == [
        ErrorEvent(
            message="Gemini CLI run timed out after 2 seconds and was stopped",
            fatal=True,
        )
    ]


@pytest.mark.asyncio
async def test_run_sync_reports_timeout_and_keeps_result(tmp_path):
    """A CLI that answers but never exits still times out; the answer is kept."""
    cli = make_cli(tmp_path, f"emit({RESULT!r}); time.sleep(8)", timeout=2)
    result = await cli.run_sync("hi")

    assert result.response == "Done"
    assert isinstance(result.events[-1], ErrorEvent)
    assert "timed out" in result.events[-1].message


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode",
    [
        "normal",
        pytest.param(
            "stubborn",
            marks=pytest.mark.skipif(
                sys.platform == "win32", reason="SIGTERM cannot be ignored on Windows"
            ),
        ),
    ],
)
async def test_timeout_ends_child_processes(tmp_path, mode):
    code, beat = spawn_heartbeat(tmp_path, mode)
    cli = make_cli(tmp_path, code + "time.sleep(8)", timeout=2)
    events = [event async for event in cli.run("hi")]

    assert "timed out" in events[-1].message
    await assert_stopped(beat)


@pytest.mark.asyncio
async def test_timeout_applies_while_consumer_is_busy(tmp_path):
    code, beat = spawn_heartbeat(tmp_path)
    cli = make_cli(tmp_path, code + f"emit({INIT!r}); time.sleep(8)", timeout=2)
    stream = cli.run("hi")
    assert isinstance(await anext(stream), InitEvent)

    await asyncio.sleep(3)  # busy handling the event, not reading the stream
    await assert_stopped(beat)
    assert "timed out" in (await anext(stream)).message


@pytest.mark.asyncio
async def test_finished_run_is_not_a_timeout_for_slow_consumer(tmp_path):
    cli = make_cli(tmp_path, f"emit({INIT!r}); emit({RESULT!r})", timeout=3)
    events = []
    async for event in cli.run("hi"):
        events.append(event)
        await asyncio.sleep(2)

    assert [type(e).__name__ for e in events] == ["InitEvent", "ResultEvent"]


@pytest.mark.asyncio
async def test_none_means_no_limit(tmp_path):
    cli = make_cli(tmp_path, f"time.sleep(1); emit({RESULT!r})", timeout=None)
    result = await cli.run_sync("hi")

    assert result.response == "Done"
    assert len(result.events) == 1


@pytest.mark.asyncio
async def test_closing_stream_early_ends_child_processes(tmp_path):
    code, beat = spawn_heartbeat(tmp_path)
    cli = make_cli(tmp_path, code + f"emit({INIT!r}); time.sleep(8)", timeout=None)
    stream = cli.run("hi")
    await anext(stream)
    await stream.aclose()

    await assert_stopped(beat)

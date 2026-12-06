# Tests for LocalCommandRunner.

import locale
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time

from dataclasses import dataclass, field
from unittest import mock

from ccai import testbase

from ccai.interfaces.icommandrunner import SecretArg, runner_capabilities

from ccai.sysman.linux.redhat.aspects.persistence import (
    STDIN_FED_STDOUT_PLACEHOLDER,
    PersistenceAspect,
    PersistenceAspectConfig,
)

from ccai.sysman.linux.redhat.aspects.base import IExecutionAspect
from ccai.sysman.linux.redhat.runners.local import (
    LocalCommandRunner,
    LocalRunnerConfig,
)
from ccai.sysman.linux.redhat.runners.models import ExecutionContext, RunResult


@dataclass
class _RecordingAspect:
    """
        Simple aspect that records the order and values of before/after
        callbacks for use in assertions.
    """
    name: str
    events: list
    enabled: bool = True

    def before_execute(self, context: ExecutionContext) -> None:
        self.events.append(("before", self.name))
        return

    def after_execute(
        self,
        context: ExecutionContext,
        result: RunResult,
    ) -> RunResult:
        self.events.append(("after", self.name))
        return result


def test_run_invokes_subprocess_with_expected_args():
    """
        run() must call subprocess.run with the given argv and cwd.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["echo", "hi"], returncode=0, stdout="hi\n", stderr=""
    )
    with mock.patch("subprocess.run", return_value=completed) as run_mock:
        result = runner.run(["echo", "hi"], cwd="/tmp")

    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout, "hi\n")
    testbase.assert_equal(result.transport, "local")
    testbase.assert_true(result.duration_ms is not None)
    run_mock.assert_called_once()
    call_args = run_mock.call_args
    testbase.assert_equal(call_args.args[0], ["echo", "hi"])
    testbase.assert_equal(call_args.kwargs["cwd"], "/tmp")
    return


def test_elevated_prepends_sudo():
    """
        elevated=True must result in sudo being prepended to the argv.
    """
    runner = LocalCommandRunner(LocalRunnerConfig(sudo_path="/usr/bin/sudo"))
    completed = subprocess.CompletedProcess(
        args=["sudo", "-n", "ls"], returncode=0, stdout="", stderr=""
    )
    with mock.patch("subprocess.run", return_value=completed) as run_mock:
        runner.run(["ls"], elevated=True)
    called_args = run_mock.call_args.args[0]
    testbase.assert_equal(called_args[:3], ["/usr/bin/sudo", "-n", "ls"])
    return


def test_env_merged_with_process_environ():
    """
        Caller env must be merged with os.environ and overrides must win.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["env"], returncode=0, stdout="", stderr=""
    )
    with mock.patch.dict("os.environ", {"EXISTING": "1"}, clear=False):
        with mock.patch("subprocess.run", return_value=completed) as run_mock:
            runner.run(["env"], env={"OVERRIDE": "value"})
    env_passed = run_mock.call_args.kwargs["env"]
    testbase.assert_true("EXISTING" in env_passed)
    testbase.assert_equal(env_passed["OVERRIDE"], "value")
    return


def test_timeout_produces_timed_out_result():
    """
        A subprocess TimeoutExpired must produce a RunResult with timed_out=True.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    expired = subprocess.TimeoutExpired(cmd=["sleep", "10"], timeout=1.0)
    with mock.patch("subprocess.run", side_effect=expired):
        result = runner.run(["sleep", "10"], timeout=1.0)
    testbase.assert_true(result.timed_out)
    testbase.assert_equal(result.exit_code, -1)
    testbase.assert_false(result.success)
    return


def test_dry_run_skips_subprocess():
    """
        dry_run must suppress subprocess invocation and return a synthetic success.
    """
    runner = LocalCommandRunner(LocalRunnerConfig(dry_run=True))
    with mock.patch("subprocess.run") as run_mock:
        result = runner.run(["rm", "-rf", "/"])
    testbase.assert_true(result.dry_run)
    testbase.assert_equal(result.exit_code, 0)
    run_mock.assert_not_called()
    return


def test_aspect_invocation_order():
    """
        Aspects must be invoked in registration order before execute and
        reverse order after execute.
    """
    events: list = []
    aspect_a = _RecordingAspect(name="A", events=events)
    aspect_b = _RecordingAspect(name="B", events=events)
    runner = LocalCommandRunner(LocalRunnerConfig())
    runner.add_aspect(aspect_a)
    runner.add_aspect(aspect_b)
    completed = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout="", stderr=""
    )
    with mock.patch("subprocess.run", return_value=completed):
        runner.run(["echo"])
    expected_order = [
        ("before", "A"),
        ("before", "B"),
        ("after", "B"),
        ("after", "A"),
    ]
    testbase.assert_equal(events, expected_order)
    return


def test_disabled_aspect_skipped():
    """
        An aspect with enabled=False must not participate in execution.
    """
    events: list = []
    aspect = _RecordingAspect(name="X", events=events, enabled=False)
    runner = LocalCommandRunner(LocalRunnerConfig())
    runner.add_aspect(aspect)
    completed = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout="", stderr=""
    )
    with mock.patch("subprocess.run", return_value=completed):
        runner.run(["echo"])
    testbase.assert_equal(events, [])
    return


def test_remove_aspect():
    """
        remove_aspect must unregister an aspect so it does not fire.
    """
    events: list = []
    aspect = _RecordingAspect(name="R", events=events)
    runner = LocalCommandRunner(LocalRunnerConfig())
    runner.add_aspect(aspect)
    runner.remove_aspect(aspect)
    completed = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout="", stderr=""
    )
    with mock.patch("subprocess.run", return_value=completed):
        runner.run(["echo"])
    testbase.assert_equal(events, [])
    return


def test_aspect_before_raises_aborts_execution():
    """
        An exception raised from before_execute must abort subprocess invocation.
    """
    class RaisingAspect:
        enabled = True

        def before_execute(self, context: ExecutionContext) -> None:
            raise RuntimeError("abort")

        def after_execute(
            self,
            context: ExecutionContext,
            result: RunResult,
        ) -> RunResult:
            return result

    runner = LocalCommandRunner(LocalRunnerConfig())
    runner.add_aspect(RaisingAspect())
    raised = False
    with mock.patch("subprocess.run") as run_mock:
        try:
            runner.run(["echo"])
        except RuntimeError:
            raised = True
    testbase.assert_true(raised)
    run_mock.assert_not_called()
    return


def test_get_metrics_returns_initial_metrics():
    """
        Local runners track execution metrics (parity with SSHCommandRunner).
        A freshly-constructed runner has zeroed counters.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    metrics = runner.get_metrics()
    testbase.assert_true(metrics is not None)
    testbase.assert_equal(metrics.success_count, 0)
    testbase.assert_equal(metrics.failure_count, 0)
    testbase.assert_equal(metrics.timeout_count, 0)
    testbase.assert_equal(metrics.total_duration_ms, 0.0)
    testbase.assert_equal(metrics.min_duration_ms, None)
    testbase.assert_equal(metrics.max_duration_ms, None)
    return


def test_metrics_increment_on_successful_run():
    """
        A successful run increments success_count and populates
        duration statistics.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout="ok", stderr=""
    )
    with mock.patch("subprocess.run", return_value=completed):
        runner.run(["echo"])
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.success_count, 1)
    testbase.assert_equal(metrics.failure_count, 0)
    testbase.assert_true(metrics.min_duration_ms is not None)
    testbase.assert_true(metrics.max_duration_ms is not None)
    testbase.assert_true(metrics.avg_duration_ms is not None)
    return


def test_metrics_increment_on_failed_run():
    """
        A non-zero-exit run increments failure_count and captures
        stderr as last_error.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["false"], returncode=1, stdout="", stderr="nope"
    )
    with mock.patch("subprocess.run", return_value=completed):
        runner.run(["false"])
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.success_count, 0)
    testbase.assert_equal(metrics.failure_count, 1)
    testbase.assert_equal(metrics.last_error, "nope")
    return


def test_metrics_increment_on_timeout():
    """
        A timeout increments both failure_count and timeout_count.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    with mock.patch(
        "subprocess.run",
        side_effect=subprocess.TimeoutExpired(cmd=["sleep"], timeout=1),
    ):
        runner.run(["sleep", "10"], timeout=1.0)
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.timeout_count, 1)
    testbase.assert_equal(metrics.failure_count, 1)
    return


def test_reset_metrics_clears_counters():
    """
        reset_metrics() returns the runner to its initial state.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout="ok", stderr=""
    )
    with mock.patch("subprocess.run", return_value=completed):
        runner.run(["echo"])
    runner.reset_metrics()
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.success_count, 0)
    testbase.assert_equal(metrics.total_duration_ms, 0.0)
    return


def test_on_output_callback():
    """
        Stdout/stderr callbacks must receive the captured output chunks.
    """
    chunks_out: list = []
    chunks_err: list = []
    runner = LocalCommandRunner(LocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["echo"], returncode=0, stdout="hello", stderr="warn"
    )
    with mock.patch("subprocess.run", return_value=completed):
        runner.run(
            ["echo"],
            on_output=chunks_out.append,
            on_error=chunks_err.append,
        )
    testbase.assert_equal(chunks_out, ["hello"])
    testbase.assert_equal(chunks_err, ["warn"])
    return


def test_aspect_protocol_conformance():
    """
        A recording aspect satisfies the IExecutionAspect protocol.
    """
    events: list = []
    aspect = _RecordingAspect(name="A", events=events)
    testbase.assert_true(isinstance(aspect, IExecutionAspect))
    return


def test_local_runner_maps_missing_program_to_exit_127():
    """
        MYT-473: a program that does not exist yields a RunResult with
        exit code 127 (what a shell and the SSH runner report), not an
        exception.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    error = FileNotFoundError(2, "No such file or directory", "nosuchtool")
    with mock.patch("subprocess.run", side_effect=error):
        result = runner.run(["nosuchtool", "--version"])
    testbase.assert_equal(result.exit_code, 127)
    testbase.assert_false(result.timed_out)
    testbase.assert_true("nosuchtool" in result.stderr)
    testbase.assert_equal(result.command[-2:], ["nosuchtool", "--version"])
    return


def test_local_runner_maps_unexecutable_program_to_exit_126():
    """
        MYT-473: a program that cannot be executed yields exit code 126.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    error = PermissionError(13, "Permission denied", "/opt/tool")
    with mock.patch("subprocess.run", side_effect=error):
        result = runner.run(["/opt/tool"])
    testbase.assert_equal(result.exit_code, 126)
    return


# ----------------------------------------------------------------------
# W11: foundations 1.4.0 runner capabilities
# ----------------------------------------------------------------------

# Child programs run through sys.executable so the tests run on Linux,
# macOS and Windows alike.
_ECHO_STDIN_BYTES = (
    "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read()); sys.stdout.flush()"
)
_PRINT_ARGV = "import sys; print(repr(sys.argv[1:]))"


@dataclass
class _InMemoryStorage:
    """
        Command-log backend that keeps entries and results in memory.
    """
    entries: list = field(default_factory=list)
    updates: dict = field(default_factory=dict)

    def log_command(self, entry) -> str:
        self.entries.append(entry)
        return entry.entry_id

    def update_command(self, entry_id: str, result: RunResult) -> None:
        self.updates[entry_id] = result
        return


class _RecordCollector(logging.Handler):
    """
        Logging handler that keeps every record emitted while installed.
    """

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.records: list = []
        return

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)
        return

    def all_text(self) -> str:
        rtnval = "\n".join(rec.getMessage() for rec in self.records)
        return rtnval


def _run_with_log_capture(func):
    """
        Call ``func`` with a handler on the root logger at DEBUG level and
        return ``(func(), collector)``.
    """
    collector = _RecordCollector()
    root_logger = logging.getLogger()
    previous_level = root_logger.level
    root_logger.addHandler(collector)
    root_logger.setLevel(logging.DEBUG)
    try:
        outcome = func()
    finally:
        root_logger.removeHandler(collector)
        root_logger.setLevel(previous_level)
    return outcome, collector


def test_local_runner_declares_every_capability():
    """
        The local runner declares all four optional features.
    """
    caps = runner_capabilities(LocalCommandRunner())
    testbase.assert_true(caps.private_stdin)
    testbase.assert_true(caps.binary_stdin)
    testbase.assert_true(caps.streaming_output)
    testbase.assert_true(caps.secret_args)
    return


def test_text_path_is_unchanged_without_the_new_keywords():
    """
        Text stdin without capture_bytes/stream_output goes through
        subprocess.run(text=True) with exactly the keywords used before,
        and stdout_bytes stays None.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    completed = subprocess.CompletedProcess(
        args=["cat"], returncode=0, stdout="data", stderr="",
    )
    with mock.patch("subprocess.run", return_value=completed) as run_mock:
        result = runner.run(["cat"], stdin="data", timeout=5.0)
    testbase.assert_equal(
        sorted(run_mock.call_args.kwargs.keys()),
        ["capture_output", "cwd", "env", "input", "text", "timeout"],
    )
    testbase.assert_equal(run_mock.call_args.kwargs["text"], True)
    testbase.assert_equal(run_mock.call_args.kwargs["input"], "data")
    testbase.assert_equal(result.stdout, "data")
    testbase.assert_true(result.stdout_bytes is None)
    return


def test_bytes_stdin_round_trips_through_a_real_subprocess():
    """
        Every byte value, CR/LF included, reaches the child unchanged and
        comes back unchanged in stdout_bytes.
    """
    payload = bytes(range(256)) * 4 + b"\r\n\x00tail"
    runner = LocalCommandRunner(LocalRunnerConfig())
    result = runner.run(
        [sys.executable, "-c", _ECHO_STDIN_BYTES],
        stdin=payload, capture_bytes=True, timeout=60,
    )
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout_bytes, payload)
    testbase.assert_true(isinstance(result.stdout, str))
    return


def test_capture_bytes_keeps_the_text_decoded_as_before():
    """
        With capture_bytes, stdout still holds the text decoded the way
        text=True decodes it (universal newlines) while stdout_bytes holds
        the raw bytes.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    program = "import sys; sys.stdout.buffer.write(b'one\\r\\ntwo\\n'); sys.stdout.flush()"
    result = runner.run([sys.executable, "-c", program], capture_bytes=True, timeout=60)
    testbase.assert_equal(result.stdout_bytes, b"one\r\ntwo\n")
    testbase.assert_equal(result.stdout, "one\ntwo\n")
    return


def test_capture_bytes_with_text_stdin_encodes_like_text_mode():
    """
        Text stdin combined with capture_bytes is written in the encoding
        text=True would use.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    text = "plain ascii line"
    result = runner.run(
        [sys.executable, "-c", _ECHO_STDIN_BYTES],
        stdin=text, capture_bytes=True, timeout=60,
    )
    testbase.assert_equal(
        result.stdout_bytes, text.encode(locale.getpreferredencoding(False)),
    )
    return


def test_bytes_stdin_without_capture_bytes_leaves_stdout_bytes_unset():
    """
        stdout_bytes is filled only when capture_bytes=True is passed.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    result = runner.run(
        [sys.executable, "-c", _ECHO_STDIN_BYTES], stdin=b"abc", timeout=60,
    )
    testbase.assert_equal(result.stdout, "abc")
    testbase.assert_true(result.stdout_bytes is None)
    return


def test_bytes_path_timeout_keeps_partial_raw_output():
    """
        A timeout on the bytes path yields a timed_out result that keeps the
        partial raw output.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    expired = subprocess.TimeoutExpired(
        cmd=["x"], timeout=1.0, output=b"part\xff", stderr=None,
    )
    with mock.patch("subprocess.run", side_effect=expired):
        result = runner.run(["x"], stdin=b"in", capture_bytes=True, timeout=1.0)
    testbase.assert_true(result.timed_out)
    testbase.assert_equal(result.exit_code, -1)
    testbase.assert_equal(result.stdout_bytes, b"part\xff")
    return


def test_bytes_path_maps_missing_program_to_exit_127():
    """
        The bytes path reports a missing program like the text path.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    error = FileNotFoundError(2, "No such file or directory", "nosuchtool")
    with mock.patch("subprocess.run", side_effect=error):
        result = runner.run(["nosuchtool"], stdin=b"x", capture_bytes=True)
    testbase.assert_equal(result.exit_code, 127)
    testbase.assert_equal(result.stdout_bytes, b"")
    return


def test_stream_output_delivers_a_chunk_before_the_command_completes():
    """
        With stream_output=True the first chunk reaches on_output while the
        command is still running: the child waits for a marker file that
        only the callback creates, and reports whether it saw it.
    """
    scratch_dir = tempfile.mkdtemp(prefix="ccai-stream-")
    marker = os.path.join(scratch_dir, "marker")
    program = (
        "import os, sys, time\n"
        "print('started', flush=True)\n"
        "deadline = time.monotonic() + 20\n"
        "while not os.path.exists(sys.argv[1]) and time.monotonic() < deadline:\n"
        "    time.sleep(0.05)\n"
        "print('saw-marker' if os.path.exists(sys.argv[1]) else 'no-marker', flush=True)\n"
    )
    chunks: list = []

    def _on_output(chunk: str) -> None:
        chunks.append(chunk)
        if not os.path.exists(marker):
            with open(marker, "w", encoding="utf-8") as marker_file:
                marker_file.write("x")
        return

    try:
        runner = LocalCommandRunner(LocalRunnerConfig())
        result = runner.run(
            [sys.executable, "-c", program, marker],
            on_output=_on_output, stream_output=True, timeout=60,
        )
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)

    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout, "started\nsaw-marker\n")
    testbase.assert_true(len(chunks) >= 2)
    testbase.assert_equal("".join(chunks), result.stdout)
    return


def test_stream_output_captures_stderr_and_raw_stdout():
    """
        Streaming fills stdout, stderr and (with capture_bytes) stdout_bytes
        completely, and stdin reaches the child.
    """
    program = (
        "import sys\n"
        "data = sys.stdin.buffer.read()\n"
        "sys.stdout.buffer.write(data); sys.stdout.flush()\n"
        "sys.stderr.write('warn\\n'); sys.stderr.flush()\n"
    )
    err_chunks: list = []
    runner = LocalCommandRunner(LocalRunnerConfig())
    result = runner.run(
        [sys.executable, "-c", program],
        stdin=b"\x00\x01binary\xff", capture_bytes=True,
        stream_output=True, on_error=err_chunks.append, timeout=60,
    )
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout_bytes, b"\x00\x01binary\xff")
    testbase.assert_equal(result.stderr, "warn\n")
    testbase.assert_equal("".join(err_chunks), "warn\n")
    return


def test_stream_output_timeout_stops_the_command():
    """
        A streamed command is stopped at the timeout: the result is
        timed_out, keeps the output read so far, and run() returns well
        before the command would have finished.
    """
    program = "import time; print('first', flush=True); time.sleep(60)"
    chunks: list = []
    runner = LocalCommandRunner(LocalRunnerConfig())
    started = time.monotonic()
    result = runner.run(
        [sys.executable, "-c", program],
        on_output=chunks.append, stream_output=True, timeout=2.0,
    )
    elapsed = time.monotonic() - started
    testbase.assert_true(result.timed_out)
    testbase.assert_equal(result.exit_code, -1)
    testbase.assert_equal(result.stdout, "first\n")
    testbase.assert_equal(chunks, ["first\n"])
    testbase.assert_true(elapsed < 30.0)
    testbase.assert_equal(runner.get_metrics().timeout_count, 1)
    return


def test_stream_output_callback_error_stops_the_command_and_propagates():
    """
        An exception raised by a streaming callback stops the command and
        reaches the caller.
    """
    program = "import time; print('first', flush=True); time.sleep(60)"

    def _failing_callback(chunk: str) -> None:
        raise ValueError("callback failed")

    runner = LocalCommandRunner(LocalRunnerConfig())
    started = time.monotonic()
    raised = None
    try:
        runner.run(
            [sys.executable, "-c", program],
            on_output=_failing_callback, stream_output=True, timeout=60,
        )
    except ValueError as xcpt:
        raised = xcpt
    testbase.assert_true(raised is not None)
    testbase.assert_true(time.monotonic() - started < 30.0)
    return


def test_without_stream_output_callbacks_get_one_call_after_completion():
    """
        Without stream_output the callbacks are called once, with the whole
        output, as before.
    """
    program = "import time\nfor i in range(3):\n    print(i, flush=True); time.sleep(0.1)\n"
    chunks: list = []
    runner = LocalCommandRunner(LocalRunnerConfig())
    result = runner.run(
        [sys.executable, "-c", program], on_output=chunks.append, timeout=60,
    )
    testbase.assert_equal(chunks, [result.stdout])
    testbase.assert_equal(result.stdout, "0\n1\n2\n")
    return


def test_stream_output_maps_missing_program_to_exit_127():
    """
        The streaming path reports a missing program like the text path.
    """
    runner = LocalCommandRunner(LocalRunnerConfig())
    missing = os.path.join(tempfile.gettempdir(), "ccai-no-such-program-w11")
    result = runner.run([missing], stream_output=True, capture_bytes=True)
    testbase.assert_equal(result.exit_code, 127)
    testbase.assert_equal(result.stdout_bytes, b"")
    return


def test_secret_arg_reaches_the_process_but_no_record_or_log():
    """
        A SecretArg value is passed to the process, kept as the masked
        element on RunResult.command, and absent from the command log, the
        logged result and every log record.
    """
    secret_value = "vm-pass-W11-0042"
    storage = _InMemoryStorage()
    runner = LocalCommandRunner(LocalRunnerConfig())
    runner.add_aspect(PersistenceAspect(PersistenceAspectConfig(storage_backend=storage)))

    def _do_run():
        rtnval = runner.run(
            [sys.executable, "-c", _PRINT_ARGV, "-gp", SecretArg(secret_value)],
            timeout=60,
        )
        return rtnval

    result, collector = _run_with_log_capture(_do_run)

    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_true(secret_value in result.stdout)
    testbase.assert_true(isinstance(result.command[-1], SecretArg))
    testbase.assert_true(secret_value not in repr(result.command))
    testbase.assert_equal(storage.entries[0].command[-2:], ["-gp", "***"])
    logged_result = list(storage.updates.values())[0]
    testbase.assert_true(secret_value not in repr(logged_result.command))
    testbase.assert_true(secret_value not in " ".join(logged_result.command))
    testbase.assert_true(secret_value not in collector.all_text())
    return


def test_stdin_content_is_absent_from_records_and_logs():
    """
        A stdin payload reaches the command's standard input and is absent
        from argv, the command log (its echo on stdout is replaced) and
        every log record.
    """
    payload = "token=W11-STDIN-SECRET\n"
    storage = _InMemoryStorage()
    runner = LocalCommandRunner(LocalRunnerConfig())
    runner.add_aspect(PersistenceAspect(PersistenceAspectConfig(storage_backend=storage)))

    def _do_run():
        rtnval = runner.run(
            [sys.executable, "-c", _ECHO_STDIN_BYTES],
            stdin=payload, timeout=60,
        )
        return rtnval

    result, collector = _run_with_log_capture(_do_run)

    testbase.assert_true("W11-STDIN-SECRET" in result.stdout)
    testbase.assert_true("W11-STDIN-SECRET" not in " ".join(result.command))
    entry = storage.entries[0]
    testbase.assert_true("W11-STDIN-SECRET" not in repr(entry))
    logged_result = list(storage.updates.values())[0]
    testbase.assert_equal(logged_result.stdout, STDIN_FED_STDOUT_PLACEHOLDER)
    testbase.assert_true("W11-STDIN-SECRET" not in repr(logged_result))
    testbase.assert_true("W11-STDIN-SECRET" not in collector.all_text())
    return

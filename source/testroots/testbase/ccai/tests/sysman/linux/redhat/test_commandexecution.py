# Tests for the CommandExecutor high-level API.

import os

from dataclasses import dataclass, field
from typing import Callable, Optional
from unittest import mock

from ccai import testbase

from ccai.sysman.linux.redhat.commandexecution import (
    CommandExecutor,
    CommandExecutorConfig,
    CommandSpec,
)
from ccai.sysman.linux.redhat.runners.models import RunResult


@dataclass
class _MockRunner:
    """
        Minimal runner stub that returns pre-configured results and records
        the arguments it receives for each call.
    """

    queued_results: list[RunResult] = field(default_factory=list)
    calls: list[dict] = field(default_factory=list)

    def run(
        self,
        args: list[str],
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict[str, str]] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable[[str], None]] = None,
        on_error: Optional[Callable[[str], None]] = None,
        capture_output: bool = True,
        stdin: Optional[str] = None,
    ) -> RunResult:
        self.calls.append({
            "args": list(args),
            "elevated": elevated,
            "cwd": cwd,
            "env": env,
            "timeout": timeout,
            "stdin": stdin,
        })
        if len(self.queued_results) > 0:
            next_result = self.queued_results.pop(0)
        else:
            next_result = RunResult(
                exit_code=0, stdout="", stderr="", command=list(args)
            )
        return next_result

    def add_aspect(self, aspect) -> None:
        return

    def remove_aspect(self, aspect) -> None:
        return

    def get_metrics(self):
        return None


def test_dry_run_does_not_invoke_runner():
    """
        With dry_run=True the runner must not be called.
    """
    runner = _MockRunner()
    executor = CommandExecutor(runner, CommandExecutorConfig(dry_run=True))
    result = executor.run(["ls"])
    testbase.assert_true(result.success)
    testbase.assert_true(result.dry_run)
    testbase.assert_equal(runner.calls, [])
    return


def test_successful_run_maps_result():
    """
        A successful RunResult must be surfaced as a SUCCESS CommandResult.
    """
    runner = _MockRunner(queued_results=[
        RunResult(exit_code=0, stdout="hi\n", stderr="", command=["ls"])
    ])
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run(["ls"], elevated=True)
    testbase.assert_true(result.success)
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout, "hi\n")
    testbase.assert_true(runner.calls[0]["elevated"])
    return


def test_failure_run_maps_result():
    """
        A failed RunResult must be surfaced as a FAILED CommandResult.
    """
    runner = _MockRunner(queued_results=[
        RunResult(exit_code=1, stdout="", stderr="boom", command=["x"])
    ])
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run(["x"])
    testbase.assert_false(result.success)
    testbase.assert_equal(result.exit_code, 1)
    testbase.assert_equal(result.stderr, "boom")
    return


def test_timeout_populates_default_message():
    """
        A timed-out RunResult without stderr must get a default message.
    """
    runner = _MockRunner(queued_results=[
        RunResult(
            exit_code=-1, stdout="", stderr="", command=["x"], timed_out=True,
        )
    ])
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run(["x"])
    testbase.assert_true(result.timed_out)
    testbase.assert_equal(result.stderr, "Command execution timed out")
    testbase.assert_false(result.success)
    return


def test_working_dir_missing_short_circuits():
    """
        A working_dir missing on the target yields a FAILED result: it is
        probed through the runner (``test -d``) and the command itself is
        never dispatched (MYT-105 / D38: the check runs on the target).
    """
    runner = _MockRunner(queued_results=[
        RunResult(exit_code=1, stdout="", stderr="", command=["test"]),
    ])
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run(["ls"], working_dir="/no/such/dir", elevated=True)
    testbase.assert_false(result.success)
    testbase.assert_true("does not exist" in result.stderr)
    testbase.assert_equal(len(runner.calls), 1)
    testbase.assert_equal(runner.calls[0]["args"], ["test", "-d", "/no/such/dir"])
    testbase.assert_true(runner.calls[0]["elevated"])
    return


def test_working_dir_present_on_target_reaches_runner_as_cwd():
    """
        MYT-105: a working_dir that exists only on the target (not on the
        controller) is accepted and passed to the runner as ``cwd``.
    """
    runner = _MockRunner()
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run(["ls"], working_dir="/only/on/the/target")
    testbase.assert_true(result.success)
    testbase.assert_equal(len(runner.calls), 2)
    testbase.assert_equal(runner.calls[1]["args"], ["ls"])
    testbase.assert_equal(runner.calls[1]["cwd"], "/only/on/the/target")
    return


def test_env_passes_only_caller_overrides():
    """
        Only the caller's env overrides reach the runner; the
        controller's os.environ is not copied into them (MYT-105 / D38:
        a remote runner would export every entry on the target).  The
        local runner merges the overrides with its own environment.
    """
    runner = _MockRunner()
    executor = CommandExecutor(runner, CommandExecutorConfig())
    with mock.patch.dict(os.environ, {"EXISTING": "1"}, clear=False):
        executor.run(["env"], env={"OVERRIDE": "value"})
    env_passed = runner.calls[0]["env"]
    testbase.assert_equal(env_passed, {"OVERRIDE": "value"})
    return


def test_empty_sequence_returns_success():
    """
        An empty sequence must yield a success SequenceResult with no invocations.
    """
    runner = _MockRunner()
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run_sequence([])
    testbase.assert_true(result.all_succeeded)
    testbase.assert_equal(result.results, [])
    testbase.assert_equal(result.failed_at, None)
    testbase.assert_equal(runner.calls, [])
    return


def test_dry_run_sequence_emits_synthetic_results():
    """
        A dry-run sequence must synthesise one CommandResult per spec.
    """
    runner = _MockRunner()
    executor = CommandExecutor(runner, CommandExecutorConfig(dry_run=True))
    result = executor.run_sequence([
        CommandSpec(args=["a"]),
        CommandSpec(args=["b"]),
    ])
    testbase.assert_true(result.dry_run)
    testbase.assert_equal(len(result.results), 2)
    for r in result.results:
        testbase.assert_true(r.dry_run)
    testbase.assert_equal(runner.calls, [])
    return


def test_stop_on_failure_halts_sequence():
    """
        With stop_on_failure=True the sequence must halt at the first failure.
    """
    runner = _MockRunner(queued_results=[
        RunResult(exit_code=0, stdout="", stderr="", command=["a"]),
        RunResult(exit_code=2, stdout="", stderr="err", command=["b"]),
        RunResult(exit_code=0, stdout="", stderr="", command=["c"]),
    ])
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run_sequence([
        CommandSpec(args=["a"]),
        CommandSpec(args=["b"]),
        CommandSpec(args=["c"]),
    ], stop_on_failure=True)
    testbase.assert_false(result.all_succeeded)
    testbase.assert_equal(result.failed_at, 1)
    testbase.assert_equal(len(result.results), 2)
    testbase.assert_equal(len(runner.calls), 2)
    return


def test_continue_on_failure_runs_all():
    """
        With stop_on_failure=False the sequence must run all commands.
    """
    runner = _MockRunner(queued_results=[
        RunResult(exit_code=0, stdout="", stderr="", command=["a"]),
        RunResult(exit_code=2, stdout="", stderr="err", command=["b"]),
        RunResult(exit_code=0, stdout="", stderr="", command=["c"]),
    ])
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run_sequence([
        CommandSpec(args=["a"]),
        CommandSpec(args=["b"]),
        CommandSpec(args=["c"]),
    ], stop_on_failure=False)
    testbase.assert_false(result.all_succeeded)
    testbase.assert_equal(result.failed_at, 1)
    testbase.assert_equal(len(result.results), 3)
    testbase.assert_equal(len(runner.calls), 3)
    return


def test_dry_run_script_no_tempfile():
    """
        Dry-run run_script must not write any temp file.
    """
    runner = _MockRunner()
    executor = CommandExecutor(runner, CommandExecutorConfig(dry_run=True))
    result = executor.run_script("echo hi")
    testbase.assert_true(result.dry_run)
    testbase.assert_equal(runner.calls, [])
    return


def test_script_fed_to_bash_on_stdin():
    """
        run_script() dispatches ``bash -s`` with the script on stdin, so
        no file is written on the controller and the script runs where
        the runner executes (MYT-105 / D38).
    """
    runner = _MockRunner(queued_results=[
        RunResult(exit_code=0, stdout="hi\n", stderr="", command=["bash"])
    ])
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run_script("echo hi", elevated=True)
    testbase.assert_true(result.success)
    testbase.assert_equal(result.stdout, "hi\n")
    testbase.assert_equal(len(runner.calls), 1)
    testbase.assert_equal(runner.calls[0]["args"], ["bash", "-s"])
    testbase.assert_equal(runner.calls[0]["stdin"], "echo hi")
    testbase.assert_true(runner.calls[0]["elevated"])
    return


def test_script_failure_maps_result():
    """
        A failing script is surfaced as a FAILED CommandResult.
    """
    runner = _MockRunner(queued_results=[
        RunResult(exit_code=7, stdout="", stderr="fail", command=["bash"])
    ])
    executor = CommandExecutor(runner, CommandExecutorConfig())
    result = executor.run_script("exit 7")
    testbase.assert_false(result.success)
    testbase.assert_equal(result.exit_code, 7)
    testbase.assert_equal(runner.calls[0]["stdin"], "exit 7")
    return


def test_script_does_not_write_a_controller_temp_file():
    """
        MYT-105: run_script() never creates a temporary file on the
        controller (it would not exist on a remote target).
    """
    runner = _MockRunner()
    executor = CommandExecutor(runner, CommandExecutorConfig())
    with mock.patch("tempfile.NamedTemporaryFile") as named_tmp:
        executor.run_script("echo hi")
    testbase.assert_equal(named_tmp.call_count, 0)
    return

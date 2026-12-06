# Tests for the PersistenceAspect.

from dataclasses import dataclass, field
from typing import Optional

from ccai import testbase

from ccai.interfaces.icommandrunner import SecretArg

from ccai.sysman.linux.redhat.aspects.persistence import (
    STDIN_FED_STDOUT_PLACEHOLDER,
    PersistenceAspect,
    PersistenceAspectConfig,
)
from ccai.sysman.linux.redhat.runners.models import ExecutionContext, RunResult
from ccai.sysman.linux.redhat.storage.base import CommandLogEntry


@dataclass
class _InMemoryStorage:
    """
        Storage stub that keeps log entries in-memory for inspection.
    """

    entries: list[CommandLogEntry] = field(default_factory=list)
    updates: dict[str, RunResult] = field(default_factory=dict)
    raise_on_log: bool = False
    raise_on_update: bool = False

    def log_command(self, entry: CommandLogEntry) -> str:
        if self.raise_on_log:
            raise RuntimeError("log failure")
        self.entries.append(entry)
        return entry.entry_id

    def update_command(self, entry_id: str, result: RunResult) -> None:
        if self.raise_on_update:
            raise RuntimeError("update failure")
        self.updates[entry_id] = result
        return


def _make_context(*, env: Optional[dict[str, str]] = None) -> ExecutionContext:
    """
        Build a minimal execution context for persistence-aspect tests.
    """
    context = ExecutionContext(
        args=["ls", "-l"],
        elevated=False,
        cwd="/tmp",
        env=env,
        timeout=None,
        transport="local",
        dry_run=False,
    )
    return context


def test_before_execute_records_entry():
    """
        before_execute must append a log entry for the pending command.
    """
    storage = _InMemoryStorage()
    aspect = PersistenceAspect(PersistenceAspectConfig(storage_backend=storage))
    context = _make_context()
    aspect.before_execute(context)
    testbase.assert_equal(len(storage.entries), 1)
    entry_id = context.metadata["persistence.entry_id"]
    testbase.assert_equal(storage.entries[0].entry_id, entry_id)
    testbase.assert_equal(storage.entries[0].command, ["ls", "-l"])
    testbase.assert_equal(storage.entries[0].cwd, "/tmp")
    testbase.assert_equal(storage.entries[0].env, None)
    return


def test_after_execute_updates_entry():
    """
        after_execute must update the previously logged entry with the result.
    """
    storage = _InMemoryStorage()
    aspect = PersistenceAspect(PersistenceAspectConfig(storage_backend=storage))
    context = _make_context()
    aspect.before_execute(context)
    result = RunResult(
        exit_code=0, stdout="ok", stderr="", command=["ls"], duration_ms=12.0
    )
    aspect.after_execute(context, result)
    entry_id = context.metadata["persistence.entry_id"]
    testbase.assert_true(entry_id in storage.updates)
    testbase.assert_equal(storage.updates[entry_id].stdout, "ok")
    return


def test_fail_on_storage_error_propagates_on_log():
    """
        With fail_on_storage_error=True, a storage failure aborts before_execute.
    """
    storage = _InMemoryStorage(raise_on_log=True)
    aspect = PersistenceAspect(PersistenceAspectConfig(
        storage_backend=storage, fail_on_storage_error=True,
    ))
    raised = False
    try:
        aspect.before_execute(_make_context())
    except RuntimeError:
        raised = True
    testbase.assert_true(raised)
    return


def test_storage_error_swallowed_by_default():
    """
        Without fail_on_storage_error, a storage failure is logged but not raised.
    """
    storage = _InMemoryStorage(raise_on_log=True)
    aspect = PersistenceAspect(PersistenceAspectConfig(storage_backend=storage))
    context = _make_context()
    aspect.before_execute(context)
    testbase.assert_true("persistence.entry_id" in context.metadata)
    return


def test_env_logged_when_enabled():
    """
        When log_environment is enabled, the recorded entry must carry env vars.
    """
    storage = _InMemoryStorage()
    aspect = PersistenceAspect(PersistenceAspectConfig(
        storage_backend=storage, log_environment=True,
    ))
    context = _make_context(env={"A": "1"})
    aspect.before_execute(context)
    testbase.assert_equal(storage.entries[0].env, {"A": "1"})
    return


def test_log_output_false_strips_stdout_stderr():
    """
        When log_output is disabled, the updated entry must not contain stdout/stderr.
    """
    storage = _InMemoryStorage()
    aspect = PersistenceAspect(PersistenceAspectConfig(
        storage_backend=storage, log_output=False,
    ))
    context = _make_context()
    aspect.before_execute(context)
    result = RunResult(
        exit_code=0, stdout="secret", stderr="also secret", command=["x"]
    )
    aspect.after_execute(context, result)
    entry_id = context.metadata["persistence.entry_id"]
    testbase.assert_equal(storage.updates[entry_id].stdout, "")
    testbase.assert_equal(storage.updates[entry_id].stderr, "")
    return


# ----------------------------------------------------------------------
# MYT-281: secrets stay out of the command log
# ----------------------------------------------------------------------


def test_before_execute_redacts_secret_argv():
    """
        The argv is redacted before it is logged.
    """
    storage = _InMemoryStorage()
    aspect = PersistenceAspect(PersistenceAspectConfig(storage_backend=storage))
    context = ExecutionContext(
        args=[
            "subscription-manager", "register",
            "--username", "alice", "--password", "s3cret",
        ],
        elevated=True,
        cwd=None,
        env=None,
        timeout=None,
        transport="local",
        dry_run=False,
    )
    aspect.before_execute(context)
    logged = storage.entries[0].command
    testbase.assert_true("s3cret" not in logged)
    testbase.assert_true("alice" in logged)
    # The context handed on to the runner is untouched.
    testbase.assert_true("s3cret" in context.args)
    return


def test_after_execute_drops_stdout_of_stdin_fed_command():
    """
        ``tee`` echoes its stdin: for a command that was fed a payload
        on stdin the stdout is not copied into the log, while the
        result returned to the caller is unchanged.
    """
    storage = _InMemoryStorage()
    aspect = PersistenceAspect(PersistenceAspectConfig(storage_backend=storage))
    context = ExecutionContext(
        args=["tee", "/etc/twingate/connector.conf"],
        elevated=True,
        cwd=None,
        env=None,
        timeout=None,
        transport="local",
        dry_run=False,
        has_stdin=True,
    )
    aspect.before_execute(context)
    result = RunResult(
        exit_code=0, stdout="access_token=abc\n", stderr="",
        command=["tee", "/etc/twingate/connector.conf"],
    )
    returned = aspect.after_execute(context, result)
    entry_id = context.metadata["persistence.entry_id"]
    testbase.assert_equal(
        storage.updates[entry_id].stdout, STDIN_FED_STDOUT_PLACEHOLDER,
    )
    testbase.assert_equal(returned.stdout, "access_token=abc\n")
    return


def test_after_execute_keeps_stdout_of_ordinary_command():
    """
        A command without a stdin payload is logged as before.
    """
    storage = _InMemoryStorage()
    aspect = PersistenceAspect(PersistenceAspectConfig(storage_backend=storage))
    context = _make_context()
    aspect.before_execute(context)
    result = RunResult(
        exit_code=0, stdout="total 0\n", stderr="", command=["ls", "-l"],
    )
    aspect.after_execute(context, result)
    entry_id = context.metadata["persistence.entry_id"]
    testbase.assert_equal(storage.updates[entry_id].stdout, "total 0\n")
    return


# ----------------------------------------------------------------------
# W11: SecretArg elements stay out of the command log
# ----------------------------------------------------------------------


def test_secret_arg_is_redacted_in_the_logged_entry_and_result():
    """
        A SecretArg argv element is replaced by the placeholder in the
        logged entry and in the result handed to the backend; the
        context and the caller's result keep the real element.
    """
    storage = _InMemoryStorage()
    aspect = PersistenceAspect(PersistenceAspectConfig(storage_backend=storage))
    secret = SecretArg("vm-pass-123")
    context = ExecutionContext(
        args=["vmrun", "-gp", secret, "start", "/vms/a.vmx"],
        elevated=False,
        cwd=None,
        env=None,
        timeout=None,
        transport="local",
        dry_run=False,
    )
    aspect.before_execute(context)
    result = RunResult(
        exit_code=0, stdout="", stderr="",
        command=list(context.args), stdout_bytes=b"raw",
    )
    returned = aspect.after_execute(context, result)
    entry_id = context.metadata["persistence.entry_id"]

    testbase.assert_equal(
        storage.entries[0].command, ["vmrun", "-gp", "***", "start", "/vms/a.vmx"],
    )
    logged_result = storage.updates[entry_id]
    testbase.assert_equal(
        logged_result.command, ["vmrun", "-gp", "***", "start", "/vms/a.vmx"],
    )
    testbase.assert_true(logged_result.stdout_bytes is None)
    testbase.assert_true(returned is result)
    testbase.assert_true(returned.command[2] is secret)
    return

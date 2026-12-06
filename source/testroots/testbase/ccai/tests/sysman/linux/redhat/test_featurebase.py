# Tests for the shared feature base module.

import os
import shutil
import subprocess
import sys
import tempfile

from dataclasses import dataclass, field
from typing import Callable, Optional

from ccai import testbase

from ccai.errors.exceptions import SkipError
from ccai.interfaces.icommandrunner import SecretArg

from ccai.sysman.linux.redhat.featurebase import (
    ATOMIC_WRITE_ARGV0,
    ATOMIC_WRITE_SCRIPT,
    ActionStatus,
    BaseFeatureManager,
    FeatureActionResult,
    FeatureConfig,
    FileReadError,
    SanitisedDispatchMixin,
    atomic_write_command,
    is_atomic_write_command,
    read_file_checked,
    redact_recorded_command,
    result_from_run,
)
from ccai.sysman.linux.redhat.runners.models import RunResult


@dataclass
class _MockRunner:
    queued: list = field(default_factory=list)
    calls: list = field(default_factory=list)

    def run(
        self,
        args: list,
        *,
        elevated: bool = False,
        cwd: Optional[str] = None,
        env: Optional[dict] = None,
        timeout: Optional[float] = None,
        on_output: Optional[Callable] = None,
        on_error: Optional[Callable] = None,
        capture_output: bool = True,
        stdin: Optional[str] = None,
    ) -> RunResult:
        self.calls.append({"args": list(args), "elevated": elevated, "stdin": stdin})
        if len(self.queued) > 0:
            rtn = self.queued.pop(0)
        else:
            rtn = RunResult(
                exit_code=0, stdout="", stderr="", command=list(args)
            )
        return rtn

    def add_aspect(self, aspect) -> None: return
    def remove_aspect(self, aspect) -> None: return
    def get_metrics(self): return None


def test_dispatch_dry_run_short_circuits():
    """
        With dry_run=True, _dispatch returns DRY_RUN and never calls
        the runner.
    """
    runner = _MockRunner()
    manager = BaseFeatureManager(runner, FeatureConfig(dry_run=True))
    result = manager._dispatch(command=["ls"])
    testbase.assert_equal(result.status, ActionStatus.DRY_RUN)
    testbase.assert_equal(runner.calls, [])
    testbase.assert_equal(result.command, ["ls"])
    return


def test_dispatch_success_maps_zero_exit():
    """
        A zero exit code maps to SUCCESS and preserves runner fields.
    """
    runner = _MockRunner(queued=[
        RunResult(exit_code=0, stdout="ok", stderr="", command=["ls"])
    ])
    manager = BaseFeatureManager(runner, FeatureConfig())
    result = manager._dispatch(command=["ls"], detail="listing")
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout, "ok")
    testbase.assert_equal(result.detail, "listing")
    return


def test_dispatch_failure_maps_nonzero_exit():
    """
        A non-zero exit code maps to FAILED.
    """
    runner = _MockRunner(queued=[
        RunResult(exit_code=2, stdout="", stderr="bad", command=["x"])
    ])
    manager = BaseFeatureManager(runner, FeatureConfig())
    result = manager._dispatch(command=["x"])
    testbase.assert_equal(result.status, ActionStatus.FAILED)
    testbase.assert_equal(result.exit_code, 2)
    testbase.assert_equal(result.stderr, "bad")
    return


def test_dispatch_forwards_elevated_and_stdin():
    """
        config.elevated propagates to the runner; stdin too.
    """
    runner = _MockRunner()
    manager = BaseFeatureManager(runner, FeatureConfig(elevated=True))
    manager._dispatch(command=["tee", "/x"], stdin="payload")
    call = runner.calls[0]
    testbase.assert_true(call["elevated"])
    testbase.assert_equal(call["stdin"], "payload")
    return


def test_wrap_result_subclass_returns_custom_type():
    """
        Subclasses override _wrap_result to produce their own result
        type while reusing _dispatch.
    """
    @dataclass
    class CustomResult(FeatureActionResult):
        custom_field: str = ""

    class CustomManager(BaseFeatureManager):
        def _wrap_result(self, **kwargs) -> FeatureActionResult:
            rtnval = CustomResult(
                **kwargs,
                custom_field="tagged",
            )
            return rtnval

    runner = _MockRunner(queued=[
        RunResult(exit_code=0, stdout="", stderr="", command=["x"])
    ])
    manager = CustomManager(runner, FeatureConfig())
    result = manager._dispatch(command=["x"])
    testbase.assert_true(isinstance(result, CustomResult))
    testbase.assert_equal(result.custom_field, "tagged")
    return


def test_sanitised_dispatch_mixin_preserves_caller_argv():
    """
        SanitisedDispatchMixin forces the recorded command field to
        the caller-supplied argv, not whatever the runner returns.
    """
    runner = _MockRunner(queued=[
        RunResult(
            exit_code=0,
            stdout="",
            stderr="",
            command=["this", "is", "what", "runner", "returned"],
        )
    ])

    class SecretManager(SanitisedDispatchMixin, BaseFeatureManager):
        pass

    manager = SecretManager(runner, FeatureConfig())
    result = manager._dispatch(command=["secretly-sensitive"], stdin="secret-bytes")
    testbase.assert_equal(result.command, ["secretly-sensitive"])
    return


def test_result_from_run_maps_runresult_to_actionresult():
    """
        result_from_run builds a FeatureActionResult from an existing
        RunResult without dispatching.
    """
    run_result = RunResult(
        exit_code=0, stdout="a", stderr="b", command=["c"]
    )
    result = result_from_run(run_result=run_result, detail="hello")
    testbase.assert_equal(result.status, ActionStatus.SUCCESS)
    testbase.assert_equal(result.stdout, "a")
    testbase.assert_equal(result.stderr, "b")
    testbase.assert_equal(result.detail, "hello")
    return


def test_result_class_subclass_instantiated_by_default_wrap():
    """
        Setting result_class on a subclass causes _wrap_result to
        produce that class — no override required.
    """
    @dataclass
    class MyResult(FeatureActionResult):
        my_extra: str = ""

    class MyManager(BaseFeatureManager):
        result_class = MyResult

    runner = _MockRunner(queued=[
        RunResult(exit_code=0, stdout="", stderr="", command=["x"])
    ])
    manager = MyManager(runner, FeatureConfig())
    result = manager._dispatch(command=["x"], my_extra="carried")
    testbase.assert_true(isinstance(result, MyResult))
    testbase.assert_equal(result.my_extra, "carried")
    return


def test_report_autoemit_on_success():
    """
        When a MaintenanceReport is injected, _dispatch emits an
        ActionRecord with matching feature / operation / status.
    """
    from ccai.sysman.linux.redhat.maintenancereporting import (
        MaintenanceReport,
        ActionStatus as ReportStatus,
    )

    class MyManager(BaseFeatureManager):
        feature_name = "sample-feature"

    report = MaintenanceReport(run_id="r1", host="h1")
    runner = _MockRunner(queued=[
        RunResult(exit_code=0, stdout="", stderr="", command=["x"])
    ])
    manager = MyManager(runner, FeatureConfig(), report=report)
    manager._dispatch(command=["x"], operation="do-thing")

    actions = report.actions
    testbase.assert_equal(len(actions), 1)
    testbase.assert_equal(actions[0].feature, "sample-feature")
    testbase.assert_equal(actions[0].operation, "do-thing")
    testbase.assert_equal(actions[0].status, ReportStatus.SUCCESS)
    return


def test_report_autoemit_on_failure_populates_error():
    """
        Failed dispatches emit ActionRecord with `error` populated.
    """
    from ccai.sysman.linux.redhat.maintenancereporting import (
        MaintenanceReport,
        ActionStatus as ReportStatus,
    )

    class MyManager(BaseFeatureManager):
        feature_name = "sample-feature"

    report = MaintenanceReport(run_id="r1", host="h1")
    runner = _MockRunner(queued=[
        RunResult(exit_code=2, stdout="", stderr="oh no", command=["x"])
    ])
    manager = MyManager(runner, FeatureConfig(), report=report)
    manager._dispatch(command=["x"], operation="do-thing")

    actions = report.actions
    testbase.assert_equal(len(actions), 1)
    testbase.assert_equal(actions[0].status, ReportStatus.FAILED)
    testbase.assert_equal(actions[0].error, "oh no")
    return


def test_report_autoemit_in_dry_run():
    """
        Dry-run dispatches still emit ActionRecord (DRY_RUN status).
    """
    from ccai.sysman.linux.redhat.maintenancereporting import (
        MaintenanceReport,
        ActionStatus as ReportStatus,
    )

    class MyManager(BaseFeatureManager):
        feature_name = "sample-feature"

    report = MaintenanceReport(run_id="r1", host="h1")
    runner = _MockRunner()
    manager = MyManager(runner, FeatureConfig(dry_run=True), report=report)
    manager._dispatch(command=["x"], operation="do-thing")

    actions = report.actions
    testbase.assert_equal(len(actions), 1)
    testbase.assert_equal(actions[0].status, ReportStatus.DRY_RUN)
    return


def test_report_autoemit_skipped_when_feature_name_unset():
    """
        With no feature_name class variable, auto-emit is disabled
        even if a report is injected.
    """
    from ccai.sysman.linux.redhat.maintenancereporting import (
        MaintenanceReport,
    )

    report = MaintenanceReport(run_id="r1", host="h1")
    runner = _MockRunner(queued=[
        RunResult(exit_code=0, stdout="", stderr="", command=["x"])
    ])
    # feature_name defaults to None on BaseFeatureManager — no emit.
    manager = BaseFeatureManager(runner, FeatureConfig(), report=report)
    manager._dispatch(command=["x"], operation="do-thing")

    testbase.assert_equal(len(report.actions), 0)
    return


def test_report_autoemit_skipped_when_no_report_injected():
    """
        Without a report, _dispatch never emits records even with
        feature_name set.
    """
    class MyManager(BaseFeatureManager):
        feature_name = "sample-feature"

    runner = _MockRunner(queued=[
        RunResult(exit_code=0, stdout="", stderr="", command=["x"])
    ])
    manager = MyManager(runner, FeatureConfig())
    manager._dispatch(command=["x"], operation="do-thing")
    # No assertion error raised means nothing tried to call emit with
    # a None report.
    return


def test_dispatch_forwards_extra_to_wrap_result():
    """
        Extra kwargs on _dispatch flow through to _wrap_result via
        **extra.
    """
    seen: dict = {}

    class MyManager(BaseFeatureManager):
        def _wrap_result(self, *, status, **kwargs):
            seen.update(kwargs)
            return FeatureActionResult(status=status)

    runner = _MockRunner(queued=[
        RunResult(exit_code=0, stdout="", stderr="", command=["x"])
    ])
    manager = MyManager(runner, FeatureConfig())
    manager._dispatch(command=["x"], detail="d", archive_path="/path/to/archive")

    testbase.assert_equal(seen["detail"], "d")
    testbase.assert_equal(seen["archive_path"], "/path/to/archive")
    return


# ----------------------------------------------------------------------
# read_file_checked (MYT-106): an absent file is not a failed read
# ----------------------------------------------------------------------


def test_read_file_checked_returns_content_on_success():
    """
        A zero exit returns the file content and forwards ``elevated``.
    """
    runner = _MockRunner(queued=[
        RunResult(exit_code=0, stdout="a=1\n", stderr="", command=["cat"]),
    ])
    content = read_file_checked(runner=runner, path="/etc/x.conf", elevated=True)
    testbase.assert_equal(content, "a=1\n")
    testbase.assert_equal(runner.calls[0]["args"], ["cat", "/etc/x.conf"])
    testbase.assert_true(runner.calls[0]["elevated"])
    return


def test_read_file_checked_returns_none_when_absent():
    """
        ``cat`` reporting a missing file means the file is absent: None,
        and no further probe is needed.
    """
    runner = _MockRunner(queued=[
        RunResult(
            exit_code=1, stdout="",
            stderr="cat: /etc/x.conf: No such file or directory",
            command=["cat"],
        ),
    ])
    content = read_file_checked(runner=runner, path="/etc/x.conf")
    testbase.assert_true(content is None)
    testbase.assert_equal(len(runner.calls), 1)
    return


def test_read_file_checked_raises_on_transport_failure():
    """
        The runners report a transport failure as exit -1 with empty
        output; that must raise, never read as an empty/absent file.
    """
    runner = _MockRunner(queued=[
        RunResult(exit_code=-1, stdout="", stderr="", command=["cat"]),
    ])
    raised = False
    try:
        read_file_checked(runner=runner, path="/etc/fstab")
    except FileReadError as err:
        raised = True
        testbase.assert_equal(err.path, "/etc/fstab")
        testbase.assert_equal(err.exit_code, -1)
    testbase.assert_true(raised)
    return


def test_read_file_checked_raises_on_timeout():
    """
        A read that timed out raises.
    """
    runner = _MockRunner(queued=[
        RunResult(
            exit_code=-1, stdout="", stderr="Command timed out",
            command=["cat"], timed_out=True,
        ),
    ])
    raised = False
    try:
        read_file_checked(runner=runner, path="/etc/fstab")
    except FileReadError as err:
        raised = True
        testbase.assert_true(err.timed_out)
    testbase.assert_true(raised)
    return


def test_read_file_checked_raises_on_permission_denied():
    """
        A file that exists but cannot be read raises.
    """
    runner = _MockRunner(queued=[
        RunResult(
            exit_code=1, stdout="",
            stderr="cat: /etc/sssd/sssd.conf: Permission denied",
            command=["cat"],
        ),
    ])
    raised = False
    try:
        read_file_checked(runner=runner, path="/etc/sssd/sssd.conf")
    except FileReadError:
        raised = True
    testbase.assert_true(raised)
    return


def test_read_file_checked_probes_when_stderr_is_unrecognised():
    """
        For any other error text the target is asked with ``test -e``:
        the file exists (exit 0) -> the read failed.
    """
    runner = _MockRunner(queued=[
        RunResult(
            exit_code=1, stdout="", stderr="cat: /etc/x: Input/output error",
            command=["cat"],
        ),
        RunResult(exit_code=0, stdout="", stderr="", command=["test"]),
    ])
    raised = False
    try:
        read_file_checked(runner=runner, path="/etc/x", elevated=True)
    except FileReadError:
        raised = True
    testbase.assert_true(raised)
    testbase.assert_equal(runner.calls[1]["args"], ["test", "-e", "/etc/x"])
    testbase.assert_true(runner.calls[1]["elevated"])
    return


def test_read_file_checked_probe_reports_absent():
    """
        Unrecognised (for example localised) error text plus a
        ``test -e`` that exits 1 means the file is absent.
    """
    runner = _MockRunner(queued=[
        RunResult(
            exit_code=1, stdout="",
            stderr="cat: /etc/x: Datei oder Verzeichnis nicht gefunden",
            command=["cat"],
        ),
        RunResult(exit_code=1, stdout="", stderr="", command=["test"]),
    ])
    content = read_file_checked(runner=runner, path="/etc/x")
    testbase.assert_true(content is None)
    return


# ----------------------------------------------------------------------
# Recorded-command redaction (MYT-241 / MYT-281)
# ----------------------------------------------------------------------


def test_redact_recorded_command_hides_rhel_secret_flags():
    """
        ``--password <value>`` / ``--activationkey=<value>`` values and
        the shared secret flags are replaced in the recorded copy.
    """
    redacted = redact_recorded_command(command=[
        "subscription-manager", "register",
        "--username", "alice", "--password", "s3cret",
        "--activationkey=AK-1", "--authkey=tskey-1",
    ])
    testbase.assert_true("s3cret" not in redacted)
    testbase.assert_true("--activationkey=AK-1" not in redacted)
    testbase.assert_true("--authkey=tskey-1" not in redacted)
    testbase.assert_true("alice" in redacted)
    testbase.assert_true("--password" in redacted)
    return


def test_redact_recorded_command_hides_realm_one_time_password():
    """
        MYT-617: ``realm join --one-time-password=<otp>`` is recorded
        with the OTP redacted.
    """
    redacted = redact_recorded_command(command=[
        "realm", "join", "example.com", "--one-time-password=OTP-123",
    ])
    testbase.assert_equal(redacted[:3], ["realm", "join", "example.com"])
    testbase.assert_true(redacted[3].startswith("--one-time-password="))
    testbase.assert_true("OTP-123" not in " ".join(redacted))
    return


def test_redact_recorded_command_masks_secret_arg_elements():
    """
        W11: every SecretArg element is replaced by the placeholder, in
        any position, alongside the flag-table rules; the input list is
        not changed.
    """
    command = [
        "vmrun", "-T", "ws", "-gp", SecretArg("vm-pass"),
        "--password", "s3cret", SecretArg("--token-file=/x"),
    ]
    redacted = redact_recorded_command(command=command)
    testbase.assert_equal(
        redacted,
        ["vmrun", "-T", "ws", "-gp", "***", "--password", "***", "***"],
    )
    testbase.assert_true(isinstance(command[4], SecretArg))
    testbase.assert_equal(str(command[4]), "vm-pass")
    return


def test_redact_recorded_command_passes_none_through():
    """
        ``None`` (no command recorded) stays ``None``.
    """
    testbase.assert_true(redact_recorded_command(command=None) is None)
    return


def test_dispatch_redacts_recorded_command_not_runner_argv():
    """
        _dispatch() hands the real argv to the runner and records the
        redacted copy on the result.
    """
    runner = _MockRunner(queued=[
        RunResult(
            exit_code=0, stdout="", stderr="",
            command=["tool", "--password", "s3cret"],
        ),
    ])
    manager = BaseFeatureManager(runner, FeatureConfig())
    result = manager._dispatch(command=["tool", "--password", "s3cret"])
    testbase.assert_equal(runner.calls[0]["args"], ["tool", "--password", "s3cret"])
    testbase.assert_true("s3cret" not in result.command)
    return


# ----------------------------------------------------------------------
# MYT-106 / D38: atomic file replacement
# ----------------------------------------------------------------------


def test_atomic_write_command_shape():
    """
        The write argv runs the atomic-write script under ``sh -c`` with
        the target path last, and is recognised by
        is_atomic_write_command(), also behind a ``sudo -u`` prefix.
    """
    argv = atomic_write_command(path="/etc/fstab")
    testbase.assert_equal(
        argv, ["sh", "-c", ATOMIC_WRITE_SCRIPT, ATOMIC_WRITE_ARGV0, "/etc/fstab"],
    )
    testbase.assert_true(is_atomic_write_command(command=argv))
    testbase.assert_true(
        is_atomic_write_command(command=["sudo", "-n", "-u", "joe", "--"] + argv)
    )
    testbase.assert_false(is_atomic_write_command(command=["tee", "/etc/fstab"]))
    testbase.assert_false(is_atomic_write_command(command=None))
    return


def _run_atomic_write(*, path: str, content: str) -> "subprocess.CompletedProcess":
    """
        Run the atomic-write argv locally against a scratch path.
    """
    if not sys.platform.startswith("linux") or shutil.which("sh") is None:
        raise SkipError("The atomic-write script needs a Linux host (GNU coreutils).")
    rtnval = subprocess.run(
        atomic_write_command(path=path),
        input=content, capture_output=True, text=True, timeout=30,
    )
    return rtnval


def test_atomic_write_replaces_file_keeping_mode_and_leaves_no_temp_file():
    """
        MYT-106: the script replaces the file through a rename (a new
        inode: readers never see a truncated file), keeps the replaced
        file's mode, prints nothing and leaves no temporary file behind.
    """
    scratch_dir = tempfile.mkdtemp(prefix="ccai_atomic_write_test_")
    try:
        target = os.path.join(scratch_dir, "fstab")
        with open(target, "w", encoding="utf-8") as handle:
            handle.write("old\n")
        os.chmod(target, 0o640)
        old_inode = os.stat(target).st_ino

        completed = _run_atomic_write(path=target, content="new line\n")

        testbase.assert_equal(completed.returncode, 0)
        testbase.assert_equal(completed.stdout, "")
        with open(target, encoding="utf-8") as handle:
            testbase.assert_equal(handle.read(), "new line\n")
        testbase.assert_equal(os.stat(target).st_mode & 0o777, 0o640)
        testbase.assert_true(os.stat(target).st_ino != old_inode)
        testbase.assert_equal(sorted(os.listdir(scratch_dir)), ["fstab"])
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)
    return


def test_atomic_write_fails_without_touching_a_directory_target():
    """
        MYT-106: a target that is a directory is refused (non-zero exit)
        and nothing is created inside it.
    """
    scratch_dir = tempfile.mkdtemp(prefix="ccai_atomic_write_test_")
    try:
        completed = _run_atomic_write(path=scratch_dir, content="x")
        testbase.assert_true(completed.returncode != 0)
        testbase.assert_equal(os.listdir(scratch_dir), [])
    finally:
        shutil.rmtree(scratch_dir, ignore_errors=True)
    return

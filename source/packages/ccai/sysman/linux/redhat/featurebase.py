# ccai.sysman.linux.redhat.featurebase
#
# Shared base classes for every feature manager in this package.
# Collapses the repeated <Feature>ActionStatus enum, <Feature>Config
# dataclass, <Feature>ActionResult dataclass, and _dispatch() helper
# pattern that every Layer 3 manager currently spells out locally.

from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Optional

from ccai.interfaces.icommandrunner import redact_argv

from ccai.sysman.common.commandredaction import (
    REDACTED_PLACEHOLDER,
    redact_command,
)

from ccai.sysman.linux.redhat.runners.base import ICommandRunner
from ccai.sysman.linux.redhat.runners.models import RunResult

if TYPE_CHECKING:
    from ccai.sysman.linux.redhat.maintenancereporting import (
        MaintenanceReport,
    )


# Secret-bearing flags of RHEL tooling that the shared redaction table
# in codecraftai-sysman-common does not list (subscription-manager,
# realm join).  Matched as ``--flag value`` and as ``--flag=value``.
_RHEL_SECRET_FLAGS = (
    "--password",
    "--activationkey",
    "--one-time-password",
)


def redact_recorded_command(
    *,
    command: Optional[list[str]],
) -> Optional[list[str]]:
    """
        Return a copy of an argv list that is safe to record on a
        result object or in a command log: the shared
        :func:`ccai.sysman.common.commandredaction.redact_command`
        rules, plus the secret-bearing flags of RHEL tooling, plus every
        :class:`ccai.interfaces.icommandrunner.SecretArg` element
        (replaced by the same placeholder through
        :func:`ccai.interfaces.icommandrunner.redact_argv`).

        Only the RECORDED copy is changed; the argv handed to the
        runner is never touched.

        :param command: The argv list to redact, or ``None``.

        :returns: A redacted copy of the argv list, or ``None``.
    """
    if command is None:
        return None

    # SecretArg elements (foundations 1.4.0) are masked first, whatever
    # their position, so the flag tables below never see their values.
    shared_redacted = redact_command(
        command=redact_argv(command, REDACTED_PLACEHOLDER),
    )
    if shared_redacted is None:
        return None

    rtnval: list[str] = []
    redact_next = False
    for token in shared_redacted:
        if redact_next:
            rtnval.append(REDACTED_PLACEHOLDER)
            redact_next = False
            continue
        if token in _RHEL_SECRET_FLAGS:
            rtnval.append(token)
            redact_next = True
            continue
        separator_index = token.find("=")
        if separator_index > 0 and token[:separator_index] in _RHEL_SECRET_FLAGS:
            rtnval.append(
                "{}={}".format(token[:separator_index], REDACTED_PLACEHOLDER)
            )
            continue
        rtnval.append(token)
    return rtnval


class ActionStatus(Enum):
    """
        Canonical outcome-status enum for every feature manager in
        this package.
    """
    SUCCESS = "success"
    FAILED  = "failed"
    SKIPPED = "skipped"
    DRY_RUN = "dry_run"


@dataclass
class FeatureConfig:
    """
        Canonical configuration base for every feature manager.

        :param dry_run: When True, no mutating command is dispatched;
                        the would-have-been command is still recorded
                        on the returned :class:`FeatureActionResult`.
        :param elevated: When True, mutating commands are dispatched
                         with ``elevated=True`` to the runner.
    """
    dry_run: bool = False
    elevated: bool = False


@dataclass
class FeatureActionResult:
    """
        Canonical per-operation result shape.  Every feature's own
        ``*ActionResult`` dataclass subclasses this and adds
        feature-specific fields (path, name, archive_path, ...).
    """
    status: ActionStatus
    detail: Optional[str] = None
    exit_code: Optional[int] = None
    stdout: Optional[str] = None
    stderr: Optional[str] = None
    command: Optional[list[str]] = None


class BaseFeatureManager:
    """
        Shared base for every feature manager.

        Subclasses override the class variables ``result_class`` and
        (rarely) ``status_class`` to plug in feature-specific result
        and status types.  Methods that need to populate extra
        result fields either pass them through as ``**extra`` to
        ``_dispatch`` / ``_wrap_result``, or override ``_wrap_result``
        to inject them explicitly.

        An optional ``report: MaintenanceReport`` may be injected at
        construction time; when present, every ``_dispatch`` call
        appends an :class:`ActionRecord` to the report automatically.
        This is the B.2 auto-wired-reporting hook.
    """

    # --- Subclass configuration knobs ---------------------------------
    # Feature-specific result dataclass.  MUST subclass
    # :class:`FeatureActionResult` so the standard fields are accepted
    # as keyword arguments.
    result_class: type = FeatureActionResult

    # Feature-specific status enum.  Defaults to :class:`ActionStatus`;
    # subclasses override only if they extend the base enum.
    status_class: type = ActionStatus

    # Feature name used when auto-emitting :class:`ActionRecord` into
    # an injected :class:`MaintenanceReport`.  Subclasses set this to
    # the canonical spec-folder name (without the layer prefix), e.g.
    # ``"audit-management"``.  When None, auto-reporting is disabled
    # even if a ``report`` instance was injected.
    feature_name: Optional[str] = None

    # ------------------------------------------------------------------

    def __init__(
        self,
        runner: ICommandRunner,
        config: Optional[FeatureConfig] = None,
        *,
        report: "Optional[MaintenanceReport]" = None,
    ) -> None:
        """
            :param runner: The command runner used by every mutating
                           operation.
            :param config: Manager configuration.  Defaults to the base
                           :class:`FeatureConfig` when omitted.
            :param report: Optional :class:`MaintenanceReport` to
                           receive an :class:`ActionRecord` entry for
                           every ``_dispatch`` call.
        """
        if config is None:
            config = FeatureConfig()

        self._runner: ICommandRunner = runner
        self._config: FeatureConfig = config
        self._report: "Optional[MaintenanceReport]" = report
        return

    @property
    def config(self) -> FeatureConfig:
        """
            The active configuration.
        """
        return self._config

    @property
    def runner(self) -> ICommandRunner:
        """
            The injected command runner.
        """
        return self._runner

    @property
    def report(self) -> "Optional[MaintenanceReport]":
        """
            The injected :class:`MaintenanceReport`, or None.
        """
        return self._report

    def _dispatch(
        self,
        *,
        command: list[str],
        detail: Optional[str] = None,
        stdin: Optional[str] = None,
        operation: Optional[str] = None,
        **extra,
    ) -> FeatureActionResult:
        """
            Dispatch a mutating command through the runner, honouring
            dry-run, map the result to the feature's result type, and
            optionally emit an :class:`ActionRecord` when a
            :class:`MaintenanceReport` is wired in.

            :param command: Argument vector for the runner.
            :param detail: Optional human-readable description.
            :param stdin: Optional stdin payload forwarded to the runner.
            :param operation: Operation name written into the emitted
                              :class:`ActionRecord`.  Defaults to
                              ``"unknown"`` when a report is wired in
                              and the caller did not supply one.
            :param extra: Extra keyword arguments forwarded to
                          :meth:`_wrap_result` — features that carry
                          additional result fields (archive_path,
                          mount, etc.) pass them here.
        """
        if self._config.dry_run:
            dry_result = self._wrap_result(
                status=self.status_class.DRY_RUN,
                detail=detail,
                command=redact_recorded_command(command=list(command)),
                **extra,
            )
            self._emit_record(result=dry_result, operation=operation)
            return dry_result

        run_result = self._runner.run(
            list(command),
            elevated=self._config.elevated,
            stdin=stdin,
        )
        mapped_status = (
            self.status_class.SUCCESS
            if run_result.exit_code == 0
            else self.status_class.FAILED
        )
        final_result = self._wrap_result(
            status=mapped_status,
            detail=detail,
            exit_code=run_result.exit_code,
            stdout=run_result.stdout,
            stderr=run_result.stderr,
            command=redact_recorded_command(command=list(run_result.command)),
            **extra,
        )
        self._emit_record(result=final_result, operation=operation)
        return final_result

    def _wrap_result(
        self,
        *,
        status: ActionStatus,
        detail: Optional[str] = None,
        exit_code: Optional[int] = None,
        stdout: Optional[str] = None,
        stderr: Optional[str] = None,
        command: Optional[list[str]] = None,
        **extra,
    ) -> FeatureActionResult:
        """
            Construct the feature-specific result.  The default
            instantiates ``self.result_class`` with every passed
            field; subclasses whose result dataclass does not accept
            a given key override this method to filter or transform.
        """
        kwargs = {
            "status": status,
            "detail": detail,
            "exit_code": exit_code,
            "stdout": stdout,
            "stderr": stderr,
            "command": command,
        }
        kwargs.update(extra)
        rtnval = self.result_class(**kwargs)
        return rtnval

    def _emit_record(
        self,
        *,
        result: FeatureActionResult,
        operation: Optional[str],
    ) -> None:
        """
            Append an :class:`ActionRecord` to the injected report
            when one is configured.  No-op otherwise.
        """
        if self._report is None:
            return
        if self.feature_name is None:
            return

        # Lazy import to avoid a circular import at module-load time.
        from ccai.sysman.linux.redhat.maintenancereporting import (
            ActionRecord,
            ActionStatus as ReportActionStatus,
        )

        # Map our local ActionStatus value onto the report's enum by
        # string value — robust to subclass extensions.
        report_status = ReportActionStatus(result.status.value)

        record = ActionRecord(
            feature=self.feature_name,
            operation=(operation if operation is not None else "unknown"),
            status=report_status,
            detail=result.detail,
            error=result.stderr if result.status == self.status_class.FAILED else None,
        )
        self._report.add_action(record)
        return


class SanitisedDispatchMixin:
    """
        Opt-in mixin for features whose commands may be dispatched with
        secret bytes on ``stdin`` (passphrases, tokens, ...).  When
        mixed in before :class:`BaseFeatureManager`, ``_dispatch``
        forces the recorded ``command`` field back to the caller-
        supplied argv instead of ``run_result.command``.
    """

    def _dispatch(
        self,
        *,
        command: list[str],
        detail: Optional[str] = None,
        stdin: Optional[str] = None,
        operation: Optional[str] = None,
        **extra,
    ) -> FeatureActionResult:
        if self._config.dry_run:
            dry_result = self._wrap_result(
                status=self.status_class.DRY_RUN,
                detail=detail,
                command=redact_recorded_command(command=list(command)),
                **extra,
            )
            self._emit_record(result=dry_result, operation=operation)
            return dry_result

        run_result = self._runner.run(
            list(command),
            elevated=self._config.elevated,
            stdin=stdin,
        )
        mapped_status = (
            self.status_class.SUCCESS
            if run_result.exit_code == 0
            else self.status_class.FAILED
        )
        final_result = self._wrap_result(
            status=mapped_status,
            detail=detail,
            exit_code=run_result.exit_code,
            stdout=run_result.stdout,
            stderr=run_result.stderr,
            # caller-supplied argv; never run_result.command
            command=redact_recorded_command(command=list(command)),
            **extra,
        )
        self._emit_record(result=final_result, operation=operation)
        return final_result


class FileReadError(RuntimeError):
    """
        Raised when a file that a manager is about to rewrite could not
        be read for a reason other than the file being absent (a
        transport failure, a timeout, a permission problem, ...).

        A failed read must never be mistaken for an empty file: the
        read-modify-write verbs would then replace the whole file with
        only the entry being added.
    """

    def __init__(
        self,
        *,
        path: str,
        exit_code: Optional[int] = None,
        stderr: Optional[str] = None,
        timed_out: bool = False,
    ) -> None:
        """
            :param path: The file that could not be read.
            :param exit_code: Exit code reported for the read command.
            :param stderr: Captured stderr of the read command.
            :param timed_out: True when the read command timed out.
        """
        self.path: str = path
        self.exit_code: Optional[int] = exit_code
        self.stderr: Optional[str] = stderr
        self.timed_out: bool = timed_out

        err_msg_lines = [
            "Unable to read '{}' (exit_code={}, timed_out={}); refusing to treat "
            "the failed read as an empty file.".format(path, exit_code, timed_out)
        ]
        if stderr is not None and len(stderr.strip()) > 0:
            err_msg_lines.append("    STDERR: {}".format(stderr.strip()))
        err_msg = "\n".join(err_msg_lines)
        super().__init__(err_msg)
        return


# Text ``cat`` prints (C/English locale) when the file is simply absent.
_FILE_ABSENT_MARKER = "no such file"

# Text ``cat`` (or ``sudo``) prints when the read was refused.
_FILE_DENIED_MARKER = "permission denied"


def read_file_checked(
    *,
    runner: ICommandRunner,
    path: str,
    elevated: bool = False,
) -> Optional[str]:
    """
        Read ``path`` with ``cat`` through the runner, telling an absent
        file apart from a failed read.

        Classification of a non-zero ``cat``:

        - a timeout or a negative exit code (the runners report -1 for a
          transport failure) is a failed read;
        - empty stderr, or stderr naming a missing file, is an absent
          file (real ``cat`` always explains a failure on stderr, so a
          silent non-zero exit is kept as the long-standing "absent"
          contract);
        - "permission denied" is a failed read;
        - for any other stderr text (another error, or a localised
          message) the target is asked with ``test -e``, at the same
          elevation: exit 1 means absent, anything else is a failed
          read.

        :param runner: The command runner to read through.
        :param path: Absolute path of the file on the target.
        :param elevated: Elevation for the read.  Read-modify-write
                         callers pass the elevation of the write that
                         follows, so a root-only file is not seen as
                         unreadable.

        :returns: The file contents, or ``None`` when the file is absent.

        :raises FileReadError: When the read failed for any reason other
                               than the file being absent.
    """
    run_result = runner.run(["cat", path], elevated=elevated)
    timed_out = bool(getattr(run_result, "timed_out", False))
    if run_result.exit_code == 0 and not timed_out:
        rtnval: Optional[str] = run_result.stdout
        return rtnval

    stderr_raw = getattr(run_result, "stderr", None)
    stderr_text = ""
    if stderr_raw is not None:
        stderr_text = stderr_raw.strip().lower()

    read_failed = False
    if timed_out or run_result.exit_code < 0:
        read_failed = True
    elif len(stderr_text) == 0 or _FILE_ABSENT_MARKER in stderr_text:
        read_failed = False
    elif _FILE_DENIED_MARKER in stderr_text:
        read_failed = True
    else:
        probe_result = runner.run(["test", "-e", path], elevated=elevated)
        probe_timed_out = bool(getattr(probe_result, "timed_out", False))
        if probe_result.exit_code != 1 or probe_timed_out:
            read_failed = True

    if read_failed:
        raise FileReadError(
            path=path,
            exit_code=run_result.exit_code,
            stderr=stderr_raw,
            timed_out=timed_out,
        )

    rtnval = None
    return rtnval


# ----------------------------------------------------------------------
# Atomic file replacement (MYT-106 / D38)
# ----------------------------------------------------------------------

# ``$0`` of the atomic-write shell; it names the helper in error
# messages and lets a reader of a recorded command recognise it.
ATOMIC_WRITE_ARGV0 = "ccai-atomic-write"

# POSIX ``sh`` script run as ``sh -c <script> ccai-atomic-write <path>``
# with the new content on stdin.  It writes the content to a temporary
# file in the SAME directory as the target (a dot-file, so drop-in
# directories do not pick it up), gives it the mode, owner and (with
# SELinux) the context of the file it replaces -- or the umask-derived
# mode of a new file -- and renames it over the target with ``mv``.
# Readers see either the old or the new file, never a truncated or
# partial one; the temporary file is removed when any step fails.  A
# symbolic link is resolved first, so the file it points at is
# replaced (as ``tee`` would have written through it).  Nothing is
# echoed to stdout.
ATOMIC_WRITE_SCRIPT = (
    'set -eu\n'
    'target=$1\n'
    'if [ -L "$target" ]; then target=$(readlink -f -- "$target"); fi\n'
    'if [ -d "$target" ]; then\n'
    '    echo "ccai-atomic-write: \'$target\' is a directory" >&2\n'
    '    exit 1\n'
    'fi\n'
    'dir=$(dirname -- "$target")\n'
    'base=$(basename -- "$target")\n'
    'tmp=$(mktemp -- "$dir/.$base.ccai-XXXXXX")\n'
    'trap \'rm -f -- "$tmp"\' EXIT\n'
    'cat > "$tmp"\n'
    'if [ -e "$target" ]; then\n'
    '    chmod --reference="$target" -- "$tmp"\n'
    '    chown --reference="$target" -- "$tmp"\n'
    '    if command -v selinuxenabled >/dev/null 2>&1 && selinuxenabled; then\n'
    '        chcon --reference="$target" -- "$tmp"\n'
    '    fi\n'
    'else\n'
    '    chmod "$(printf \'%o\' $(( 0666 & ~0$(umask) )))" -- "$tmp"\n'
    'fi\n'
    'mv -f -- "$tmp" "$target"\n'
    'trap - EXIT\n'
)


def atomic_write_command(*, path: str) -> list[str]:
    """
        Return the argv that atomically replaces ``path`` on the target
        with the content fed on the command's stdin: a temporary file in
        the same directory, given the replaced file's mode / owner /
        SELinux context, renamed over ``path`` with ``mv``
        (see :data:`ATOMIC_WRITE_SCRIPT`).

        Every full-file write of this package uses it in place of
        ``tee <path>``, so an interrupted write never leaves a truncated
        file behind.

        :param path: Absolute path of the file on the target.

        :returns: The argv as a new list; ``path`` is its last element.
    """
    rtnval = ["sh", "-c", ATOMIC_WRITE_SCRIPT, ATOMIC_WRITE_ARGV0, path]
    return rtnval


def is_atomic_write_command(*, command: Optional[list[str]]) -> bool:
    """
        Report whether ``command`` is an argv built by
        :func:`atomic_write_command` (optionally behind a ``sudo ... --``
        prefix).

        :param command: An argv list, or ``None``.

        :returns: True for an atomic-write argv.
    """
    if command is None:
        return False
    marker_index = -1
    for index, token in enumerate(command):
        if token == ATOMIC_WRITE_SCRIPT:
            marker_index = index
            break
    rtnval = (
        marker_index >= 2
        and command[marker_index - 2:marker_index] == ["sh", "-c"]
        and len(command) == marker_index + 3
        and command[marker_index + 1] == ATOMIC_WRITE_ARGV0
    )
    return rtnval


def result_from_run(
    *,
    run_result: RunResult,
    detail: Optional[str] = None,
) -> FeatureActionResult:
    """
        Utility: map an existing :class:`RunResult` to a
        :class:`FeatureActionResult` without dispatching.
    """
    mapped_status = (
        ActionStatus.SUCCESS if run_result.exit_code == 0 else ActionStatus.FAILED
    )
    rtnval = FeatureActionResult(
        status=mapped_status,
        detail=detail,
        exit_code=run_result.exit_code,
        stdout=run_result.stdout,
        stderr=run_result.stderr,
        command=list(run_result.command),
    )
    return rtnval

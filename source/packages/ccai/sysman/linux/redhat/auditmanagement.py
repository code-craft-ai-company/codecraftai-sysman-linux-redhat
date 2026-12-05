# ccai.sysman.linux.redhat.auditmanagement
#
# AuditManager wraps auditctl, ausearch, and aureport through the
# ICommandRunner abstraction.

import shlex

from dataclasses import dataclass, field
from typing import Optional

from ccai.sysman.linux.redhat.featurebase import (
    ActionStatus,
    BaseFeatureManager,
    FeatureActionResult,
    FeatureConfig,
    read_file_checked,
    atomic_write_command,
)


# auditctl flag that deletes a rule added with the keyed flag.
_AUDIT_DELETE_FLAGS = {
    "-a": "-d",
    "-A": "-d",
    "-w": "-W",
}


# Backwards-compatible alias; older callers import AuditActionStatus.
AuditActionStatus = ActionStatus


@dataclass
class AuditManagerConfig(FeatureConfig):
    """
        Configuration for :class:`AuditManager`.

        Inherits ``dry_run`` and ``elevated`` from :class:`FeatureConfig`.

        :param rules_dir: Directory containing audit rule drop-ins.
    """
    rules_dir: str = "/etc/audit/rules.d"


@dataclass
class AuditActionResult(FeatureActionResult):
    """
        Outcome of an audit management action.  Inherits every field
        from :class:`FeatureActionResult` — no extras.
    """
    pass


@dataclass
class AuditReport:
    """
        Aggregated report produced by aureport/ausearch.
    """
    lines: list[str] = field(default_factory=list)
    command: Optional[list[str]] = None


class AuditManager(BaseFeatureManager):
    """
        Facade for the Linux audit subsystem.
    """

    result_class = AuditActionResult
    feature_name = "audit-management"

    def list_rules(self) -> list[str]:
        """
            List runtime rules via ``auditctl -l``.
        """
        run_result = self._runner.run(
            ["auditctl", "-l"], elevated=self._config.elevated,
        )
        if run_result.exit_code != 0:
            return []
        rules: list[str] = []
        for raw in run_result.stdout.splitlines():
            line = raw.strip()
            if len(line) > 0:
                rules.append(line)
        return rules

    def add_rule(self, rule: str) -> AuditActionResult:
        """
            Add a single audit rule at runtime via ``auditctl``.
        """
        command = ["auditctl"] + shlex.split(rule)
        return self._dispatch(command=command, detail=rule, operation="add_rule")

    def delete_rule(self, rule: str) -> AuditActionResult:
        """
            Delete a single audit rule at runtime.

            ``rule`` is given in the form it was added with; its leading
            action flag is swapped for the matching delete flag:
            ``-a`` / ``-A`` (append / prepend a syscall rule) become
            ``-d`` and ``-w`` (file watch) becomes ``-W``.  A rule that
            already starts with ``-d`` or ``-W`` is passed through.
        """
        tokens = shlex.split(rule)
        command = ["auditctl"] + tokens
        if len(tokens) > 0:
            delete_flag = _AUDIT_DELETE_FLAGS.get(tokens[0])
            if delete_flag is not None:
                command[1] = delete_flag
        return self._dispatch(command=command, detail=rule, operation="delete_rule")

    def write_rules_file(
        self,
        name: str,
        rules: list[str],
    ) -> AuditActionResult:
        """
            Write a rules drop-in under ``<rules_dir>/<name>.rules``.
        """
        path = "{}/{}.rules".format(self._config.rules_dir, name)
        content = "\n".join(rules) + "\n"
        current = self._read(path=path)
        if current == content:
            return AuditActionResult(
                status=AuditActionStatus.SKIPPED, detail=path,
            )
        return self._dispatch(
            command=atomic_write_command(path=path),
            detail=path,
            stdin=content,
            operation="write_rules_file",
        )

    def search(
        self,
        *,
        key: Optional[str] = None,
        message_type: Optional[str] = None,
        start: Optional[str] = None,
    ) -> AuditReport:
        """
            Run ``ausearch`` with the given filters and return the raw lines.
        """
        command = ["ausearch"]
        if key is not None:
            command.extend(["-k", key])
        if message_type is not None:
            command.extend(["-m", message_type])
        if start is not None:
            command.extend(["-ts", start])
        run_result = self._runner.run(command, elevated=self._config.elevated)
        if run_result.exit_code != 0:
            return AuditReport(command=list(command))
        return AuditReport(
            lines=run_result.stdout.splitlines(),
            command=list(command),
        )

    def summary(self) -> AuditReport:
        """
            Run ``aureport --summary``.
        """
        run_result = self._runner.run(
            ["aureport", "--summary"], elevated=self._config.elevated,
        )
        return AuditReport(
            lines=run_result.stdout.splitlines() if run_result.exit_code == 0 else [],
            command=list(run_result.command),
        )

    def _read(self, *, path: str) -> str:
        """
            Read a file via ``cat`` returning empty on missing.

            :raises FileReadError: When the read fails for a reason other
                                   than the file being absent; the caller
                                   must not rewrite the file from an
                                   empty baseline.
        """
        content = read_file_checked(
            runner=self._runner, path=path, elevated=self._config.elevated,
        )
        if content is None:
            return ""
        return content

# ccai.sysman.linux.redhat.configurationmanagement
#
# ConfigurationManager handles read/write/diff/backup/restore/validation of
# system configuration files through the ICommandRunner abstraction.  No
# direct filesystem access is performed inside this module; every operation
# is dispatched as a command to the runner.

import difflib
import os

from dataclasses import dataclass
from datetime import datetime, timezone
from string import Template
from typing import Callable, Optional

from ccai.sysman.linux.redhat.featurebase import (
    ActionStatus,
    BaseFeatureManager,
    FeatureConfig,
    read_file_checked,
    atomic_write_command,
)
from ccai.sysman.linux.redhat.runners.models import RunResult


ConfigActionStatus = ActionStatus


@dataclass
class ConfigurationManagerConfig(FeatureConfig):
    """
        Configuration for :class:`ConfigurationManager`.  Inherits
        ``dry_run`` and ``elevated`` from :class:`FeatureConfig`.
    """
    pass


@dataclass
class ConfigActionResult:
    """
        Outcome of a single configuration action.
    """
    status: ConfigActionStatus
    path: str
    backup_path: Optional[str] = None
    diff: Optional[str] = None
    exit_code: Optional[int] = None
    stdout: Optional[str] = None
    stderr: Optional[str] = None
    command: Optional[list[str]] = None


@dataclass
class ConfigDiffResult:
    """
        Diff between the current file contents and a desired payload.
    """
    path: str
    has_diff: bool
    diff: str


@dataclass
class ConfigValidationResult:
    """
        Outcome of a syntax-validator invocation against a config file.
    """
    path: str
    validator_id: str
    valid: bool
    exit_code: int
    stdout: str
    stderr: str


class ConfigTemplateError(Exception):
    """
        Raised when a template substitution references an unknown variable.
    """

    def __init__(self, *, missing_keys: list[str]) -> None:
        self.missing_keys = list(missing_keys)
        err_msg_lines = ["Template substitution failed."]
        err_msg_lines.append("    MISSING_KEYS: {}".format(", ".join(missing_keys)))
        err_msg = os.linesep.join(err_msg_lines)
        super().__init__(err_msg)
        return


class ConfigValidatorNotRegisteredError(Exception):
    """
        Raised when a request targets an unregistered validator id.
    """

    def __init__(self, *, validator_id: str) -> None:
        self.validator_id = validator_id
        err_msg_lines = ["Validator is not registered."]
        err_msg_lines.append("    VALIDATOR_ID: {}".format(validator_id))
        err_msg = os.linesep.join(err_msg_lines)
        super().__init__(err_msg)
        return


_DEFAULT_VALIDATORS: dict[str, Callable[[str], list[str]]] = {
    "nginx":   lambda path: ["nginx", "-t", "-c", path],
    "sshd":    lambda path: ["sshd", "-t", "-f", path],
    "httpd":   lambda path: ["httpd", "-t", "-f", path],
    "named":   lambda path: ["named-checkconf", path],
    "rsyslog": lambda path: ["rsyslogd", "-N1", "-f", path],
    "sudoers": lambda path: ["visudo", "-c", "-f", path],
}


class ConfigurationManager(BaseFeatureManager):
    """
        Facade for Red Hat configuration-file management through the
        command runner.  Uses its own :class:`ConfigActionResult`
        (``path`` required, plus ``backup_path``/``diff`` extras) so
        does not leverage the base class's ``_dispatch`` helper.
    """

    feature_name = "configuration-management"

    def __init__(
        self,
        runner,
        config: Optional[ConfigurationManagerConfig] = None,
    ) -> None:
        """
            :param runner: Runner used for every filesystem action.
            :param config: Dry-run/elevation configuration.
        """
        super().__init__(runner=runner, config=config)
        self._validators: dict[str, Callable[[str], list[str]]] = dict(_DEFAULT_VALIDATORS)
        return

    def register_validator(
        self,
        validator_id: str,
        command_builder: Callable[[str], list[str]],
    ) -> None:
        """
            Register a custom validator callable for ``validate()`` lookups.
        """
        self._validators[validator_id] = command_builder
        return

    def write(
        self,
        path: str,
        content: str,
        *,
        mode: Optional[str] = None,
        owner: Optional[str] = None,
        group: Optional[str] = None,
    ) -> ConfigActionResult:
        """
            Write ``content`` to ``path``.  Skipped when the existing content
            matches.

            When ``mode`` / ``owner`` / ``group`` are requested they are
            applied BEFORE the content is written (a file that does not
            exist yet is first created empty with ``mode``), so the
            content is never readable through looser permissions, and a
            ``chmod`` / ``chown`` that fails yields ``FAILED``.

            :raises FileReadError: When ``path`` cannot be read for a
                                   reason other than being absent.
        """
        existing_content = read_file_checked(
            runner=self._runner, path=path, elevated=self._config.elevated,
        )
        current_content = existing_content if existing_content is not None else ""
        diff_text = _unified_diff(
            current=current_content, desired=content, path=path,
        )

        if len(diff_text) == 0:
            return self._ensure_metadata(
                path=path,
                mode=mode,
                owner=owner,
                group=group,
                fall_through_status=ConfigActionStatus.SKIPPED,
            )

        if self._config.dry_run:
            dry = ConfigActionResult(
                status=ConfigActionStatus.DRY_RUN,
                path=path,
                diff=diff_text,
                command=atomic_write_command(path=path),
            )
            return dry

        metadata_requested = (
            mode is not None or owner is not None or group is not None
        )
        metadata_applied = False
        if metadata_requested:
            if existing_content is None and mode is not None:
                # Create the file empty with its final mode, so the
                # content never exists under the default umask.
                create_result = self._runner.run(
                    ["install", "-m", mode, "/dev/null", path],
                    elevated=self._config.elevated,
                )
                if create_result.exit_code != 0:
                    failed_create = _result_from_run(
                        path=path, run_result=create_result,
                        status=ConfigActionStatus.FAILED,
                    )
                    return failed_create
            if existing_content is not None or mode is not None:
                # The file exists at this point: restrict it first.
                metadata_failure = self._apply_mode_and_owner(
                    path=path, mode=mode, owner=owner, group=group,
                )
                if metadata_failure is not None:
                    failed_metadata = _result_from_run(
                        path=path, run_result=metadata_failure,
                        status=ConfigActionStatus.FAILED,
                    )
                    return failed_metadata
                metadata_applied = True

        command = atomic_write_command(path=path)
        run_result = self._runner.run(
            command,
            elevated=self._config.elevated,
            stdin=content,
        )
        if run_result.exit_code != 0:
            failed = _result_from_run(
                path=path, run_result=run_result,
                status=ConfigActionStatus.FAILED,
            )
            return failed

        if metadata_requested and not metadata_applied:
            # Ownership only, on a file this write created.
            metadata_failure = self._apply_mode_and_owner(
                path=path, mode=mode, owner=owner, group=group,
            )
            if metadata_failure is not None:
                failed_metadata = _result_from_run(
                    path=path, run_result=metadata_failure,
                    status=ConfigActionStatus.FAILED,
                )
                return failed_metadata

        success = _result_from_run(
            path=path, run_result=run_result,
            status=ConfigActionStatus.SUCCESS,
        )
        return success

    def write_template(
        self,
        path: str,
        template: str,
        variables: dict[str, str],
        *,
        mode: Optional[str] = None,
        owner: Optional[str] = None,
        group: Optional[str] = None,
    ) -> ConfigActionResult:
        """
            Render ``template`` using ``variables`` and delegate to :meth:`write`.

            :raises ConfigTemplateError: When the template contains unresolved keys.
        """
        rendered = _render_template(template=template, variables=variables)
        result = self.write(
            path=path,
            content=rendered,
            mode=mode,
            owner=owner,
            group=group,
        )
        return result

    def backup(self, path: str) -> ConfigActionResult:
        """
            Create a timestamped copy of ``path``.
        """
        timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
        backup_path = "{}.bak.{}".format(path, timestamp)
        command = ["cp", "-p", path, backup_path]

        if self._config.dry_run:
            dry = ConfigActionResult(
                status=ConfigActionStatus.DRY_RUN,
                path=path,
                backup_path=backup_path,
                command=command,
            )
            return dry

        run_result = self._runner.run(command, elevated=self._config.elevated)
        status = ConfigActionStatus.SUCCESS if run_result.exit_code == 0 else ConfigActionStatus.FAILED
        result = ConfigActionResult(
            status=status,
            path=path,
            backup_path=backup_path if status == ConfigActionStatus.SUCCESS else None,
            exit_code=run_result.exit_code,
            stdout=run_result.stdout,
            stderr=run_result.stderr,
            command=list(run_result.command),
        )
        return result

    def restore(self, backup_path: str) -> ConfigActionResult:
        """
            Restore a backup file over its original path (strips ``.bak.*``).
        """
        original_path = _strip_backup_suffix(backup_path=backup_path)
        command = ["cp", "-p", backup_path, original_path]

        if self._config.dry_run:
            dry = ConfigActionResult(
                status=ConfigActionStatus.DRY_RUN,
                path=original_path,
                backup_path=backup_path,
                command=command,
            )
            return dry

        run_result = self._runner.run(command, elevated=self._config.elevated)
        status = ConfigActionStatus.SUCCESS if run_result.exit_code == 0 else ConfigActionStatus.FAILED
        result = ConfigActionResult(
            status=status,
            path=original_path,
            backup_path=backup_path,
            exit_code=run_result.exit_code,
            stdout=run_result.stdout,
            stderr=run_result.stderr,
            command=list(run_result.command),
        )
        return result

    def diff(self, path: str, desired_content: str) -> ConfigDiffResult:
        """
            Compute a unified diff between current file content and the desired payload.
        """
        current = self._read_file(path=path)
        diff_text = _unified_diff(
            current=current, desired=desired_content, path=path,
        )
        has_diff = len(diff_text) > 0
        result = ConfigDiffResult(
            path=path,
            has_diff=has_diff,
            diff=diff_text,
        )
        return result

    def validate(self, path: str, validator_id: str) -> ConfigValidationResult:
        """
            Run a registered validator command against ``path``.

            :raises ConfigValidatorNotRegisteredError: When ``validator_id`` is unknown.
        """
        if validator_id not in self._validators:
            raise ConfigValidatorNotRegisteredError(validator_id=validator_id)
        builder = self._validators[validator_id]
        command = builder(path)
        run_result = self._runner.run(command, elevated=self._config.elevated)
        valid = run_result.exit_code == 0
        result = ConfigValidationResult(
            path=path,
            validator_id=validator_id,
            valid=valid,
            exit_code=run_result.exit_code,
            stdout=run_result.stdout,
            stderr=run_result.stderr,
        )
        return result

    def set_permissions(self, path: str, mode: str) -> ConfigActionResult:
        """
            Apply a chmod to ``path``.
        """
        command = ["chmod", mode, path]
        return self._run_mutation(command=command, path=path)

    def set_ownership(
        self,
        path: str,
        *,
        user: Optional[str] = None,
        group: Optional[str] = None,
    ) -> ConfigActionResult:
        """
            Apply a chown to ``path``.  Either user, group, or both may be set.
        """
        if user is None and group is None:
            skipped = ConfigActionResult(
                status=ConfigActionStatus.SKIPPED,
                path=path,
            )
            return skipped
        spec = _ownership_spec(user=user, group=group)
        command = ["chown", spec, path]
        return self._run_mutation(command=command, path=path)

    def set_ini_key(
        self,
        path: str,
        section: str,
        key: str,
        value: str,
    ) -> ConfigActionResult:
        """
            Ensure ``section``/``key`` is set to ``value`` in an INI file.
        """
        current_content = self._read_file(path=path)
        new_content = _apply_ini_key(
            content=current_content, section=section, key=key, value=value,
        )
        if new_content == current_content:
            skipped = ConfigActionResult(
                status=ConfigActionStatus.SKIPPED,
                path=path,
            )
            return skipped
        result = self.write(path=path, content=new_content)
        return result

    def remove_ini_key(
        self,
        path: str,
        section: str,
        key: str,
    ) -> ConfigActionResult:
        """
            Ensure ``section``/``key`` is absent from an INI file.
        """
        current_content = self._read_file(path=path)
        new_content = _remove_ini_key(
            content=current_content, section=section, key=key,
        )
        if new_content == current_content:
            skipped = ConfigActionResult(
                status=ConfigActionStatus.SKIPPED,
                path=path,
            )
            return skipped
        result = self.write(path=path, content=new_content)
        return result

    def _read_file(self, *, path: str) -> str:
        """
            Read ``path`` via ``cat`` or return an empty string when missing.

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

    def _apply_mode_and_owner(
        self,
        *,
        path: str,
        mode: Optional[str],
        owner: Optional[str],
        group: Optional[str],
    ) -> Optional[RunResult]:
        """
            Apply the optional chmod and chown.

            :returns: ``None`` when every requested change succeeded;
                      otherwise the :class:`RunResult` of the first
                      command that failed.
        """
        if mode is not None:
            chmod_result = self._runner.run(
                ["chmod", mode, path],
                elevated=self._config.elevated,
            )
            if chmod_result.exit_code != 0:
                return chmod_result
        if owner is not None or group is not None:
            spec = _ownership_spec(user=owner, group=group)
            chown_result = self._runner.run(
                ["chown", spec, path],
                elevated=self._config.elevated,
            )
            if chown_result.exit_code != 0:
                return chown_result
        return None

    def _ensure_metadata(
        self,
        *,
        path: str,
        mode: Optional[str],
        owner: Optional[str],
        group: Optional[str],
        fall_through_status: ConfigActionStatus,
    ) -> ConfigActionResult:
        """
            When the file content already matches, still enforce metadata.
        """
        if self._config.dry_run:
            dry = ConfigActionResult(
                status=ConfigActionStatus.DRY_RUN,
                path=path,
            )
            return dry
        metadata_failure = self._apply_mode_and_owner(
            path=path, mode=mode, owner=owner, group=group,
        )
        if metadata_failure is not None:
            failed_metadata = _result_from_run(
                path=path, run_result=metadata_failure,
                status=ConfigActionStatus.FAILED,
            )
            return failed_metadata
        result = ConfigActionResult(
            status=fall_through_status,
            path=path,
        )
        return result

    def _run_mutation(
        self,
        *,
        command: list[str],
        path: str,
    ) -> ConfigActionResult:
        """
            Dispatch a single mutating command and map its result.
        """
        if self._config.dry_run:
            dry = ConfigActionResult(
                status=ConfigActionStatus.DRY_RUN,
                path=path,
                command=command,
            )
            return dry
        run_result = self._runner.run(command, elevated=self._config.elevated)
        status = ConfigActionStatus.SUCCESS if run_result.exit_code == 0 else ConfigActionStatus.FAILED
        result = _result_from_run(
            path=path, run_result=run_result, status=status,
        )
        return result


def _ownership_spec(*, user: Optional[str], group: Optional[str]) -> str:
    """
        Build the chown user:group spec string.
    """
    if user is not None and group is not None:
        return "{}:{}".format(user, group)
    if user is not None:
        return user
    return ":{}".format(group)


def _unified_diff(*, current: str, desired: str, path: str) -> str:
    """
        Return a unified diff string between current and desired content.
    """
    current_lines = current.splitlines(keepends=True)
    desired_lines = desired.splitlines(keepends=True)
    diff_iter = difflib.unified_diff(
        current_lines,
        desired_lines,
        fromfile="current:{}".format(path),
        tofile="desired:{}".format(path),
    )
    diff_text = "".join(diff_iter)
    return diff_text


def _render_template(*, template: str, variables: dict[str, str]) -> str:
    """
        Render ``template`` with :class:`string.Template` and raise on missing vars.
    """
    tpl = Template(template)
    rendered = tpl.safe_substitute(variables)
    missing: list[str] = []
    for identifier in tpl.get_identifiers():
        if identifier not in variables:
            missing.append(identifier)
    if len(missing) > 0:
        raise ConfigTemplateError(missing_keys=missing)
    return rendered


def _strip_backup_suffix(*, backup_path: str) -> str:
    """
        Remove a ``.bak.<timestamp>`` suffix from a backup path.
    """
    marker = ".bak."
    idx = backup_path.rfind(marker)
    if idx < 0:
        return backup_path
    original = backup_path[:idx]
    return original


# Line prefixes that mark an INI comment, and the key/value delimiters
# (the same pair the standard library's configparser accepts).
_INI_COMMENT_PREFIXES = ("#", ";")
_INI_DELIMITERS = ("=", ":")


def _ini_section_of(*, line: str) -> Optional[str]:
    """
        Return the section name when ``line`` is a ``[section]`` header,
        otherwise None.  The name is taken verbatim (case-sensitive).
    """
    stripped = line.strip()
    if stripped.startswith("[") and stripped.endswith("]"):
        rtnval: Optional[str] = stripped[1:-1]
        return rtnval
    return None


def _ini_split_option(*, line: str) -> Optional[tuple[str, str]]:
    """
        Split a ``key=value`` (or ``key: value``) line into its key and
        value, both stripped.  Returns None for a blank line, a comment
        or a line without a delimiter.  The key keeps its case.
    """
    stripped = line.strip()
    if len(stripped) == 0:
        return None
    if stripped.startswith(_INI_COMMENT_PREFIXES):
        return None
    cut: Optional[int] = None
    for delimiter in _INI_DELIMITERS:
        position = stripped.find(delimiter)
        if position > 0 and (cut is None or position < cut):
            cut = position
    if cut is None:
        return None
    key_text = stripped[:cut].strip()
    value_text = stripped[cut + 1:].strip()
    rtnval = (key_text, value_text)
    return rtnval


def _ini_indent(*, line: str) -> int:
    """
        Return the number of leading whitespace characters of ``line``.
    """
    rtnval = len(line) - len(line.lstrip())
    return rtnval


def _ini_line_ending(*, line: str) -> str:
    """
        Return the line terminator ``line`` carries (possibly empty).
    """
    if line.endswith("\r\n"):
        return "\r\n"
    if line.endswith("\n"):
        return "\n"
    return ""


def _ini_scan(*, lines: list[str]) -> list[tuple]:
    """
        Locate every option in ``lines`` (which keep their line endings).

        :returns: A list of ``(section, key, value, start, end)`` tuples
                  in file order.  ``section`` is None for options that
                  precede the first header.  ``lines[start:end]`` is the
                  option line plus any continuation lines (non-blank
                  lines indented deeper than the option line).
    """
    options: list[tuple] = []
    section: Optional[str] = None
    index = 0
    while index < len(lines):
        line = lines[index]
        header = _ini_section_of(line=line)
        if header is not None:
            section = header
            index += 1
            continue
        option = _ini_split_option(line=line)
        if option is None:
            index += 1
            continue
        option_indent = _ini_indent(line=line)
        end = index + 1
        while end < len(lines):
            follower = lines[end]
            if len(follower.strip()) == 0:
                break
            if _ini_indent(line=follower) <= option_indent:
                break
            end += 1
        options.append((section, option[0], option[1], index, end))
        index = end
    return options


def _apply_ini_key(
    *,
    content: str,
    section: str,
    key: str,
    value: str,
) -> str:
    """
        Return the INI content with ``section``/``key`` set to ``value``.

        The file is edited line by line: comments, blank lines, key
        order and the case of every key are preserved, values may hold
        any character (``%`` included) and repeated keys are tolerated.
        Section and key names are matched exactly (case-sensitive), as
        consumers such as systemd require.  When the key occurs more
        than once in the section the last occurrence is the one set.
        ``content`` is returned unchanged when the key already holds
        ``value``.
    """
    lines = content.splitlines(keepends=True)
    options = _ini_scan(lines=lines)

    matches = [
        option for option in options
        if option[0] == section and option[1] == key
    ]
    if len(matches) > 0:
        _, _, current_value, start, end = matches[-1]
        if current_value == value and end - start == 1:
            return content
        first_line = lines[start]
        indent_text = first_line[:_ini_indent(line=first_line)]
        ending = _ini_line_ending(line=lines[end - 1])
        lines[start:end] = [
            "{}{}={}{}".format(indent_text, key, value, ending)
        ]
        new_content = "".join(lines)
        return new_content

    header_index: Optional[int] = None
    for index, line in enumerate(lines):
        if _ini_section_of(line=line) == section:
            header_index = index
            break

    if header_index is None:
        new_content = content
        if len(new_content) > 0 and not new_content.endswith("\n"):
            new_content = new_content + "\n"
        if len(new_content) > 0 and not new_content.endswith("\n\n"):
            new_content = new_content + "\n"
        new_content = new_content + "[{}]\n{}={}\n".format(section, key, value)
        return new_content

    # Insert after the last non-blank line of the section body.
    insert_at = header_index + 1
    index = header_index + 1
    while index < len(lines):
        line = lines[index]
        if _ini_section_of(line=line) is not None:
            break
        if len(line.strip()) > 0:
            insert_at = index + 1
        index += 1
    previous_line = lines[insert_at - 1]
    if len(_ini_line_ending(line=previous_line)) == 0:
        lines[insert_at - 1] = previous_line + "\n"
    lines.insert(insert_at, "{}={}\n".format(key, value))
    new_content = "".join(lines)
    return new_content


def _remove_ini_key(
    *,
    content: str,
    section: str,
    key: str,
) -> str:
    """
        Return the INI content with ``section``/``key`` removed.  Every
        occurrence of the key in the section is removed; all other
        lines are preserved as they are.  ``content`` is returned
        unchanged when the key is not present.
    """
    lines = content.splitlines(keepends=True)
    options = _ini_scan(lines=lines)

    matches = [
        option for option in options
        if option[0] == section and option[1] == key
    ]
    if len(matches) == 0:
        return content
    for _, _, _, start, end in reversed(matches):
        del lines[start:end]
    new_content = "".join(lines)
    return new_content


def _result_from_run(
    *,
    path: str,
    run_result: RunResult,
    status: ConfigActionStatus,
) -> ConfigActionResult:
    """
        Map a :class:`RunResult` to a :class:`ConfigActionResult`.
    """
    result = ConfigActionResult(
        status=status,
        path=path,
        exit_code=run_result.exit_code,
        stdout=run_result.stdout,
        stderr=run_result.stderr,
        command=list(run_result.command),
    )
    return result

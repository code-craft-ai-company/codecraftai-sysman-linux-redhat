# ccai.sysman.linux.redhat.runners.ssh
#
# Command runner that adapts codecraftai-interop's SshAgent to the
# ICommandRunner protocol.  The SshAgent provides the transport,
# credential handling, jump-host support, multi-user exec, PTY, and
# file transfer; this module contributes only:
#   - ICommandRunner-shaped glue (argv + cwd + env + elevated -> shell line)
#   - Stdin delivery through SshAgent.run_cmd(stdin=...): the payload is
#     written to the exec channel, never put on the remote command line
#     (bytes stdin travels as base64 text on the channel, decoded remotely)
#   - SecretArg argv elements travel on the channel too, so the command
#     line that SshAgent logs holds only shell variable references
#   - Reliability metrics bookkeeping around each execution
#   - Aspect chain composition matching LocalCommandRunner's behaviour
#
# Callers use the same ICommandRunner surface regardless of transport.

import base64
import shlex
import socket
import time

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional, Union

from ccai.errors.exceptions import ConfigurationError, SemanticError
from ccai.interfaces.icommandrunner import RunnerCapabilities, SecretArg

from ccai.sysman.linux.redhat.runners.models import (
    ExecutionContext,
    RunResult,
    SSHErrorType,
    SSHReliabilityMetrics,
)

if TYPE_CHECKING:
    from ccai.sysman.linux.redhat.aspects.base import IExecutionAspect


# The optional foundations runner features this runner delivers.  stdin
# goes to the exec channel (SshAgent.run_cmd(stdin=...)); bytes stdin is
# sent there as base64 text and decoded on the target (``base64 -d |``);
# raw stdout is recovered from SshAgent's lossless 'surrogateescape'
# decoding; SecretArg values are sent on the channel and never reach the
# command line SshAgent logs.  SshAgent.run_cmd returns the output only
# after completion, so streaming_output is not declared.
SSH_RUNNER_CAPABILITIES = RunnerCapabilities(
    private_stdin=True,
    binary_stdin=True,
    streaming_output=False,
    secret_args=True,
)

# SshAgent decodes command output from UTF-8 with this error handler,
# which keeps every undecodable byte, so encoding the text back with it
# gives the exact bytes the command wrote.
_LOSSLESS_DECODE_ERRORS = "surrogateescape"

# Prefix of the remote shell variables that receive SecretArg values.
_SECRET_VARIABLE_PREFIX = "__ccai_secret_"


def _import_ssh_deps() -> tuple:
    """
        Lazily import codecraftai-interop and paramiko so the package may be
        imported without the SSH dependency installed.  Raising here only
        affects callers that actually use SSH functionality.
    """
    try:
        from ccai.interop.aspects import AspectsCmd
        from ccai.interop.protocols.ssh.sshagent import SshAgent
        from ccai.credentials.sshcredential import SshCredential
        import paramiko
    except ImportError as ie:
        err_msg_lines = [
            "SSH execution requires 'codecraftai-interop', 'codecraftai-credentials', and 'paramiko'."
        ]
        err_msg_lines.append("    INSTALL: add the packages to your environment")
        err_msg = "\n".join(err_msg_lines)
        raise ImportError(err_msg) from ie

    deps = (SshAgent, AspectsCmd, SshCredential, paramiko)
    return deps


@dataclass
class SSHRunnerConfig:
    """
        Configuration for :class:`SSHCommandRunner`.

        Callers may either pass an already-constructed ``agent`` or the
        individual fields needed to construct one.  When ``agent`` is
        provided, all credential/host fields are ignored.

        :param agent: Optional pre-built :class:`SshAgent` instance.
        :param host: Target host (required when ``agent`` is None).
        :param username: SSH username (required when ``agent`` is None and
                         no ``credential`` is supplied).
        :param port: TCP port for SSH (default 22).
        :param password: Password credential (optional).
        :param key_filename: Path to a private key file (optional).
        :param credential: Optional pre-built :class:`SshCredential`.
        :param credential_identifier: Identifier used when auto-building a
                                      credential (default ``"sshrunner"``).
        :param aspects: Default :class:`AspectsCmd` used for ``run_cmd``
                        calls.  When None a single-call, wide-expected-status
                        AspectsCmd is used so every exit code is surfaced
                        without raising an AssertionError.
        :param dry_run: When True, no connection is opened and no commands
                        are dispatched.
        :param sudo_path: Path to sudo used for elevation on the remote host.
        :param default_timeout: Default completion timeout (seconds) when
                                the caller does not supply one.
    """

    agent: Optional[Any] = None
    host: Optional[str] = None
    username: Optional[str] = None
    port: int = 22
    password: Optional[str] = None
    key_filename: Optional[str] = None
    credential: Optional[Any] = None
    credential_identifier: str = "sshrunner"
    aspects: Optional[Any] = None
    dry_run: bool = False
    sudo_path: str = "/usr/bin/sudo"
    default_timeout: float = 60.0


class SSHCommandRunner:
    """
        :class:`ICommandRunner` implementation that delegates SSH execution
        to :class:`ccai.interop.protocols.ssh.sshagent.SshAgent`.

        Declares ``private_stdin``, ``binary_stdin`` and ``secret_args`` (see
        :attr:`capabilities`), not ``streaming_output``: ``SshAgent.run_cmd``
        hands back the output only when the command has finished.
    """

    def __init__(self, config: SSHRunnerConfig) -> None:
        """
            :param config: SSH runner configuration.
        """
        self._config: SSHRunnerConfig = config
        self._aspects: list["IExecutionAspect"] = []
        self._metrics: SSHReliabilityMetrics = SSHReliabilityMetrics()
        self._agent: Any = None
        self._ssh_agent_cls: Any = None
        self._aspects_cmd_cls: Any = None
        self._ssh_credential_cls: Any = None
        self._paramiko_module: Any = None

        if not config.dry_run:
            self._ensure_agent()
        return

    @property
    def config(self) -> SSHRunnerConfig:
        """
            The active :class:`SSHRunnerConfig`.
        """
        return self._config

    @property
    def capabilities(self) -> RunnerCapabilities:
        """
            The optional foundations runner features this runner delivers;
            read it with :func:`ccai.interfaces.icommandrunner.runner_capabilities`.
        """
        return SSH_RUNNER_CAPABILITIES

    @property
    def agent(self) -> Any:
        """
            The underlying :class:`SshAgent`, or None in dry-run mode.
        """
        return self._agent

    @property
    def aspects(self) -> list["IExecutionAspect"]:
        """
            Snapshot of registered execution aspects in registration order.
        """
        rtnval = list(self._aspects)
        return rtnval

    def add_aspect(self, aspect: "IExecutionAspect") -> None:
        """
            Register an execution aspect on this runner.
        """
        self._aspects.append(aspect)
        return

    def remove_aspect(self, aspect: "IExecutionAspect") -> None:
        """
            Unregister a previously registered execution aspect.
        """
        if aspect in self._aspects:
            self._aspects.remove(aspect)
        return

    def get_metrics(self) -> Optional[SSHReliabilityMetrics]:
        """
            Return the accumulated reliability metrics for this runner.
        """
        return self._metrics

    def reset_metrics(self) -> None:
        """
            Reset all reliability counters and timing state.
        """
        self._metrics = SSHReliabilityMetrics()
        return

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
        stdin: Union[str, bytes, None] = None,
        capture_bytes: bool = False,
    ) -> RunResult:
        """
            Execute a command on the remote host through the wrapped
            :class:`SshAgent` and return a :class:`RunResult`.

            :param stdin: Payload for the command's standard input, written
                          to the exec channel, or None.  ``bytes`` are sent as
                          base64 text on the channel and decoded on the
                          target (``base64 -d | <cmd>``).
            :param capture_bytes: When True, :attr:`RunResult.stdout_bytes`
                                  holds the raw standard output.

            :class:`SecretArg` elements of ``args`` are sent on the channel
            ahead of the payload and read into shell variables by the remote
            shell, so the command line (which SshAgent logs and puts in its
            error messages) holds only the variable names.
        """
        context = ExecutionContext(
            args=list(args),
            elevated=elevated,
            cwd=cwd,
            env=env,
            timeout=timeout,
            transport="ssh",
            dry_run=self._config.dry_run,
            has_stdin=stdin is not None,
        )

        self._apply_before_aspects(context=context)

        if context.dry_run:
            dry_result = RunResult(
                exit_code=0,
                stdout="",
                stderr="",
                command=list(context.args),
                dry_run=True,
                transport="ssh",
                stdout_bytes=b"" if capture_bytes else None,
            )
            final_dry = self._apply_after_aspects(context=context, result=dry_result)
            return final_dry

        self._ensure_agent()

        binary_stdin = isinstance(stdin, (bytes, bytearray))
        secret_values = [arg for arg in context.args if isinstance(arg, SecretArg)]

        command_line = _build_shell_command(
            args=context.args,
            context=context,
            sudo_path=self._config.sudo_path,
            decode_base64_stdin=binary_stdin,
        )

        aspects_cmd = self._aspects_for_run(timeout=context.timeout)

        # The stdin payload (file contents, keys, passwords) goes to the exec
        # channel, never into the remote command line where the target's
        # process list and shell auditing would show it.  It is only passed
        # when there is something to send, so agents without the stdin
        # keyword still run plain commands.
        channel_text = _channel_stdin(
            secret_values=secret_values,
            stdin=stdin,
        )
        run_kwargs: dict = {"aspects": aspects_cmd}
        if channel_text is not None:
            run_kwargs["stdin"] = channel_text

        start_monotonic = time.monotonic()
        error: Optional[Exception] = None
        timed_out = False
        try:
            status, stdout_text, stderr_text = self._agent.run_cmd(
                command_line, **run_kwargs,
            )
        except (ConfigurationError, SemanticError):
            # A misuse (for example stdin with a PTY agent) is reported, not
            # turned into a failed command result.
            raise
        except socket.timeout as ste:
            error = ste
            timed_out = True
            status, stdout_text, stderr_text = -1, "", "Command timed out"
        except TimeoutError as toe:
            error = toe
            timed_out = True
            status, stdout_text, stderr_text = -1, "", str(toe) or "Command timed out"
        except Exception as ex:
            error = ex
            status, stdout_text, stderr_text = -1, "", str(ex)
        end_monotonic = time.monotonic()

        if on_output is not None and len(stdout_text) > 0:
            on_output(stdout_text)
        if on_error is not None and len(stderr_text) > 0:
            on_error(stderr_text)

        stdout_final = stdout_text if stdout_text is not None else ""
        stdout_raw: Optional[bytes] = None
        if capture_bytes:
            stdout_raw = stdout_final.encode("utf-8", _LOSSLESS_DECODE_ERRORS)

        result = RunResult(
            exit_code=status if status is not None else -1,
            stdout=stdout_final,
            stderr=stderr_text if stderr_text is not None else "",
            command=list(context.args),
            timed_out=timed_out,
            transport="ssh",
            duration_ms=(end_monotonic - start_monotonic) * 1000.0,
            stdout_bytes=stdout_raw,
        )

        self._update_metrics(result=result, error=error)
        final_result = self._apply_after_aspects(context=context, result=result)
        return final_result

    def _ensure_agent(self) -> None:
        """
            Import the SSH dependencies and build an :class:`SshAgent` on
            first use when one was not provided via config.
        """
        if self._agent is not None:
            return

        ssh_agent_cls, aspects_cmd_cls, ssh_credential_cls, paramiko_module = _import_ssh_deps()
        self._ssh_agent_cls = ssh_agent_cls
        self._aspects_cmd_cls = aspects_cmd_cls
        self._ssh_credential_cls = ssh_credential_cls
        self._paramiko_module = paramiko_module

        if self._config.agent is not None:
            self._agent = self._config.agent
            return

        if self._config.host is None:
            raise ValueError(
                "SSHRunnerConfig requires 'host' when 'agent' is not provided"
            )

        credential = self._config.credential
        if credential is None:
            if self._config.username is None:
                raise ValueError(
                    "SSHRunnerConfig requires 'username' when 'credential' is not provided"
                )
            credential = ssh_credential_cls(
                identifier=self._config.credential_identifier,
                categories=["ssh"],
                username=self._config.username,
                password=self._config.password,
                keyfile=self._config.key_filename,
                allow_agent=True,
            )

        self._agent = ssh_agent_cls(
            host=self._config.host,
            primary_credential=credential,
            port=self._config.port,
        )
        return

    def _aspects_for_run(
        self,
        *,
        timeout: Optional[float],
    ) -> Any:
        """
            Build an :class:`AspectsCmd` that permits any exit code and
            honours the caller-supplied timeout.
        """
        if self._aspects_cmd_cls is None:
            self._ensure_agent()

        base_aspects = self._config.aspects
        completion_timeout = timeout if timeout is not None else self._config.default_timeout

        permissive_expected = tuple(range(0, 256))

        if base_aspects is None:
            aspects_cmd = self._aspects_cmd_cls(
                expected_status=permissive_expected,
                completion_timeout=completion_timeout,
            )
            return aspects_cmd

        aspects_cmd = self._aspects_cmd_cls(
            expected_status=permissive_expected,
            user=getattr(base_aspects, "user", None),
            pty_params=getattr(base_aspects, "pty_params", None),
            action_pattern=getattr(base_aspects, "action_pattern"),
            completion_timeout=completion_timeout,
            completion_interval=getattr(base_aspects, "completion_interval"),
            connection_timeout=getattr(base_aspects, "connection_timeout"),
            connection_interval=getattr(base_aspects, "connection_interval"),
            inactivity_timeout=getattr(base_aspects, "inactivity_timeout"),
            inactivity_interval=getattr(base_aspects, "inactivity_interval"),
            monitor_delay=getattr(base_aspects, "monitor_delay"),
            logging_pattern=getattr(base_aspects, "logging_pattern"),
            retry_logging_interval=getattr(base_aspects, "retry_logging_interval"),
            allowed_error_codes=getattr(base_aspects, "allowed_error_codes"),
            allowed_connection_exceptions=getattr(base_aspects, "allowed_connection_exceptions"),
        )
        return aspects_cmd

    def _classify_error(self, error: Exception) -> SSHErrorType:
        """
            Map an exception surfaced by SshAgent into a :class:`SSHErrorType`.
        """
        paramiko_module = self._paramiko_module
        if paramiko_module is not None:
            auth_exc = getattr(paramiko_module, "AuthenticationException", None)
            bad_host_exc = getattr(paramiko_module, "BadHostKeyException", None)
            ssh_exc = getattr(paramiko_module, "SSHException", None)
            channel_exc = getattr(paramiko_module, "ChannelException", None)
            if auth_exc is not None and isinstance(error, auth_exc):
                return SSHErrorType.AUTH_ERROR
            if bad_host_exc is not None and isinstance(error, bad_host_exc):
                return SSHErrorType.HOST_KEY_ERROR
            if channel_exc is not None and isinstance(error, channel_exc):
                return SSHErrorType.CHANNEL_ERROR
            if ssh_exc is not None and isinstance(error, ssh_exc):
                return SSHErrorType.NETWORK_ERROR

        if isinstance(error, socket.timeout):
            return SSHErrorType.TIMEOUT_ERROR
        if isinstance(error, TimeoutError):
            return SSHErrorType.TIMEOUT_ERROR
        if isinstance(error, socket.error):
            return SSHErrorType.NETWORK_ERROR

        error_text = str(error).lower()
        if "host key" in error_text:
            return SSHErrorType.HOST_KEY_ERROR
        if "timed out" in error_text or "timeout" in error_text:
            return SSHErrorType.TIMEOUT_ERROR

        return SSHErrorType.UNKNOWN_ERROR

    def _update_metrics(
        self,
        *,
        result: RunResult,
        error: Optional[Exception],
    ) -> None:
        """
            Update reliability metrics with the outcome of a single execution.
        """
        if result.exit_code == 0 and not result.timed_out:
            self._metrics.success_count += 1
        else:
            self._metrics.failure_count += 1

        if result.timed_out:
            self._metrics.timeout_count += 1

        if error is not None:
            self._metrics.last_error = str(error)
            self._metrics.last_error_type = self._classify_error(error)
            if not isinstance(error, socket.timeout) and not isinstance(error, TimeoutError):
                self._metrics.connection_error_count += 1

        if result.duration_ms is not None:
            self._metrics.total_duration_ms += result.duration_ms
            if self._metrics.min_duration_ms is None:
                self._metrics.min_duration_ms = result.duration_ms
            elif result.duration_ms < self._metrics.min_duration_ms:
                self._metrics.min_duration_ms = result.duration_ms
            if self._metrics.max_duration_ms is None:
                self._metrics.max_duration_ms = result.duration_ms
            elif result.duration_ms > self._metrics.max_duration_ms:
                self._metrics.max_duration_ms = result.duration_ms
            total_count = self._metrics.success_count + self._metrics.failure_count
            if total_count > 0:
                self._metrics.avg_duration_ms = (
                    self._metrics.total_duration_ms / total_count
                )
        return

    def _apply_before_aspects(self, *, context: ExecutionContext) -> None:
        """
            Invoke the 'before_execute' phase on all enabled aspects.
        """
        for aspect in self._aspects:
            if aspect.enabled:
                aspect.before_execute(context)
        return

    def _apply_after_aspects(
        self,
        *,
        context: ExecutionContext,
        result: RunResult,
    ) -> RunResult:
        """
            Invoke the 'after_execute' phase on all enabled aspects in
            reverse registration order.
        """
        current = result
        for aspect in reversed(self._aspects):
            if aspect.enabled:
                current = aspect.after_execute(context, current)
        return current


def _channel_stdin(
    *,
    secret_values: list[str],
    stdin: Union[str, bytes, bytearray, None],
) -> Optional[str]:
    """
        Build the text written to the exec channel: one base64 line per
        :class:`SecretArg` (read by the prelude of the command line), then
        the caller's payload (text as given, ``bytes`` as base64 text).

        :param secret_values: The SecretArg elements of the argv, in order.
        :param stdin: The caller's stdin payload, or None.

        :returns: The channel text, or None when there is nothing to send.
    """
    pieces: list[str] = []
    for secret in secret_values:
        encoded = base64.b64encode(str(secret).encode("utf-8")).decode("ascii")
        pieces.append(encoded + "\n")

    if isinstance(stdin, (bytes, bytearray)):
        pieces.append(base64.b64encode(bytes(stdin)).decode("ascii"))
    elif stdin is not None:
        pieces.append(stdin)
    elif len(pieces) == 0:
        return None

    rtnval = "".join(pieces)
    return rtnval


def _secret_prelude(variable: str) -> str:
    """
        The shell clause that reads one base64 line from stdin into
        ``variable`` and decodes it there.  ``read``, ``printf`` and the
        assignments are shell builtins, so the value never appears in a
        command line; the trailing ``x`` keeps trailing newlines of the
        value that command substitution would otherwise strip.
    """
    rtnval = (
        "IFS= read -r {var} && "
        "{var}=\"$(printf '%s' \"${var}\" | base64 -d && printf x)\" && "
        "{var}=\"${{{var}%x}}\""
    ).format(var=variable)
    return rtnval


def _build_shell_command(
    *,
    args: list[str],
    context: ExecutionContext,
    sudo_path: str,
    decode_base64_stdin: bool = False,
) -> str:
    """
        Build the shell command line dispatched to :meth:`SshAgent.run_cmd`.

        Incorporates optional environment exports, working-directory change
        and elevation.  A stdin payload is never part of the command line, it
        is passed to :meth:`SshAgent.run_cmd` as ``stdin``; with
        ``decode_base64_stdin`` (bytes stdin) the command reads it through
        ``base64 -d |``.  Each :class:`SecretArg` element becomes a quoted
        reference to a shell variable that a prelude reads from stdin (see
        :func:`_channel_stdin`), so its value is not on the command line.
    """
    parts: list[str] = []

    secret_count = 0
    for arg in args:
        if isinstance(arg, SecretArg):
            parts.append(_secret_prelude(
                "{}{}".format(_SECRET_VARIABLE_PREFIX, secret_count),
            ))
            secret_count += 1

    if context.env is not None:
        for key, value in context.env.items():
            parts.append("export {}={}".format(key, shlex.quote(value)))

    if context.cwd is not None:
        parts.append("cd {}".format(shlex.quote(context.cwd)))

    command_args = list(args)
    if context.elevated:
        command_args = [sudo_path, "-n"] + command_args

    quoted_args: list[str] = []
    secret_index = 0
    for arg in command_args:
        if isinstance(arg, SecretArg):
            quoted_args.append('"${}{}"'.format(_SECRET_VARIABLE_PREFIX, secret_index))
            secret_index += 1
        else:
            quoted_args.append(shlex.quote(arg))
    quoted_cmd = " ".join(quoted_args)

    if decode_base64_stdin:
        quoted_cmd = "base64 -d | " + quoted_cmd

    parts.append(quoted_cmd)

    full_command = " && ".join(parts)
    return full_command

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
# Callers use the same ICommandRunner surface regardless of transport, and
# every interop SSH backend works ("native"; "paramiko" with interop 1.x): the command line
# and channel text come from ccai.sysman.common.sshposixcommand, the error
# classification from ccai.sysman.common.sshrunnersupport (W12 P3).

import socket
import time

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Callable, Optional, Union

from ccai.errors.exceptions import ConfigurationError, SemanticError
from ccai.interfaces.icommandrunner import RunnerCapabilities, SecretArg

from ccai.sysman.common.sshposixcommand import (
    GNU_BASE64_DECODE,
    SECRET_VARIABLE_PREFIX,
    posix_channel_stdin,
    posix_command_line,
    posix_secret_prelude,
)
from ccai.sysman.common.sshrunnersupport import (
    LOSSLESS_DECODE_ERRORS,
    SSH_STREAMING_RUNNER_CAPABILITIES as _COMMON_SSH_RUNNER_CAPABILITIES,
    OutputStreamRelay,
    classify_ssh_error,
    lossless_output_bytes,
    run_aspects,
)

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
# after completion, so streaming_output is not declared.  The same set as
# every sysman SSH runner (ccai.sysman.common.sshrunnersupport).
SSH_RUNNER_CAPABILITIES: RunnerCapabilities = _COMMON_SSH_RUNNER_CAPABILITIES

# SshAgent decodes command output from UTF-8 with this error handler,
# which keeps every undecodable byte, so encoding the text back with it
# gives the exact bytes the command wrote.
_LOSSLESS_DECODE_ERRORS = LOSSLESS_DECODE_ERRORS

# Prefix of the remote shell variables that receive SecretArg values.
_SECRET_VARIABLE_PREFIX = SECRET_VARIABLE_PREFIX


def _import_ssh_deps() -> tuple:
    """
        Lazily import codecraftai-interop and codecraftai-credentials so the
        package may be imported without the SSH dependency installed.
        Raising here only affects callers that actually use SSH
        functionality.  paramiko is not imported: interop owns the SSH
        backends, and the error classifier recognises both backends'
        exceptions without importing either library.

        :returns: ``(SshAgent, AspectsCmd, SshCredential, exceptions)``, the
                  last being interop's SSH exceptions module.
    """
    try:
        from ccai.interop.aspects import AspectsCmd
        from ccai.interop.protocols.ssh.sshagent import SshAgent
        from ccai.interop.protocols.ssh import exceptions as ssh_exceptions
        from ccai.credentials.sshcredential import SshCredential
    except ImportError as ie:
        err_msg_lines = [
            "SSH execution requires 'codecraftai-interop' and 'codecraftai-credentials'."
        ]
        err_msg_lines.append("    INSTALL: add the packages to your environment")
        err_msg = "\n".join(err_msg_lines)
        raise ImportError(err_msg) from ie

    deps = (SshAgent, AspectsCmd, SshCredential, ssh_exceptions)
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
        :param backend: The interop SSH backend: ``"native"``, or
                        ``"paramiko"`` with interop 1.x (interop 2.0 removed
                        it); None lets interop decide (the credential's
                        ``ssh_backend``, ``CCAI_SSH_BACKEND``, then the
                        default: ``"native"`` since interop 1.10.0).
        :param known_hosts_path: A known_hosts file loaded in addition to the
                                 system one.
        :param verify_host_keys: True (the default) rejects unknown host
                                 keys; False accepts them (explicit opt-out
                                 for ephemeral lab hosts, no protection
                                 against a man in the middle).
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
    backend: Optional[str] = None
    known_hosts_path: Optional[str] = None
    verify_host_keys: bool = True


class SSHCommandRunner:
    """
        :class:`ICommandRunner` implementation that delegates SSH execution
        to :class:`ccai.interop.protocols.ssh.sshagent.SshAgent`.

        Declares ``private_stdin``, ``binary_stdin``, ``secret_args`` and
        ``streaming_output`` (see :attr:`capabilities`): with
        ``stream_output=True`` the ``on_output``/``on_error`` callbacks get
        the output while the command runs (interop 2.1.0); without it they
        get it once, after the command.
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
        self._ssh_exceptions_module: Any = None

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
        stream_output: bool = False,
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
            :param stream_output: When True (``streaming_output``), the
                                  callbacks get the output while the
                                  command runs (interop 2.1.0
                                  ``run_cmd(on_output=, on_error=)``).  An
                                  exception a callback raises stops the
                                  command and propagates.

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

        # The stdin payload (file contents, keys, passwords) goes to the exec
        # channel, never into the remote command line where the target's
        # process list and shell auditing would show it.  When there is
        # nothing to send, the command reads /dev/null (D69): SshAgent leaves
        # the channel's stdin open, and a command reading it would wait for
        # the inactivity timeout.
        channel_text = _channel_stdin(
            secret_values=secret_values,
            stdin=stdin,
        )

        command_line = _build_shell_command(
            args=context.args,
            context=context,
            sudo_path=self._config.sudo_path,
            decode_base64_stdin=binary_stdin,
            stdin_from_devnull=channel_text is None,
        )

        aspects_cmd = self._aspects_for_run(timeout=context.timeout)

        # The channel text is only passed when there is something to send, so
        # agents without the stdin keyword still run plain commands.
        run_kwargs: dict = {"aspects": aspects_cmd}
        if channel_text is not None:
            run_kwargs["stdin"] = channel_text

        # stream_output: the callbacks get the chunks while the command runs.
        relay = None
        if stream_output is True:
            relay = OutputStreamRelay(on_output, on_error)
            run_kwargs.update(relay.run_cmd_kwargs())

        start_monotonic = time.monotonic()
        error: Optional[Exception] = None
        timed_out = False
        try:
            status, stdout_text, stderr_text = self._agent.run_cmd(
                command_line, **run_kwargs,
            )
            if relay is not None:
                relay.finish()
        except (ConfigurationError, SemanticError):
            # A misuse (for example stdin with a PTY agent) is reported, not
            # turned into a failed command result.
            raise
        except socket.timeout as ste:
            if relay is not None and relay.is_callback_error(ste):
                # The caller's own callback failed: not a transport failure.
                raise
            error = ste
            timed_out = True
            status, stdout_text, stderr_text = -1, "", "Command timed out"
        except TimeoutError as toe:
            if relay is not None and relay.is_callback_error(toe):
                # The caller's own callback failed: not a transport failure.
                raise
            error = toe
            timed_out = True
            status, stdout_text, stderr_text = -1, "", str(toe) or "Command timed out"
        except Exception as ex:
            if relay is not None and relay.is_callback_error(ex):
                # The caller's own callback failed: not a transport failure.
                raise
            error = ex
            status, stdout_text, stderr_text = -1, "", str(ex)
        end_monotonic = time.monotonic()

        if relay is None and on_output is not None and len(stdout_text) > 0:
            on_output(stdout_text)
        if relay is None and on_error is not None and len(stderr_text) > 0:
            on_error(stderr_text)

        stdout_final = stdout_text if stdout_text is not None else ""
        stdout_raw: Optional[bytes] = None
        if capture_bytes:
            stdout_raw = lossless_output_bytes(stdout_final)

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

        ssh_agent_cls, aspects_cmd_cls, ssh_credential_cls, ssh_exceptions_module = _import_ssh_deps()
        self._ssh_agent_cls = ssh_agent_cls
        self._aspects_cmd_cls = aspects_cmd_cls
        self._ssh_credential_cls = ssh_credential_cls
        self._ssh_exceptions_module = ssh_exceptions_module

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

        # Only the settings that differ from SshAgent's defaults are passed.
        agent_kwargs: dict = {"port": self._config.port}
        if self._config.backend is not None:
            agent_kwargs["backend"] = self._config.backend
        if self._config.known_hosts_path is not None:
            agent_kwargs["known_hosts_path"] = self._config.known_hosts_path
        if self._config.verify_host_keys is False:
            agent_kwargs["verify_host_keys"] = False

        self._agent = ssh_agent_cls(
            host=self._config.host,
            primary_credential=credential,
            **agent_kwargs,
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

        completion_timeout = timeout if timeout is not None else self._config.default_timeout
        aspects_cmd = run_aspects(
            base_aspects=self._config.aspects,
            completion_timeout=completion_timeout,
            aspects_cmd_cls=self._aspects_cmd_cls,
        )
        return aspects_cmd

    def _classify_error(self, error: Exception) -> SSHErrorType:
        """
            Map an exception surfaced by SshAgent into a :class:`SSHErrorType`.
            interop's own SSH exceptions (``native``) and, with interop
            1.x, paramiko's (``paramiko``) are recognised alike without
            importing either library (see
            :func:`ccai.sysman.common.sshrunnersupport.classify_ssh_error`).
        """
        rtnval = SSHErrorType(classify_ssh_error(error))
        return rtnval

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
        See :func:`ccai.sysman.common.sshposixcommand.posix_channel_stdin`.

        :param secret_values: The SecretArg elements of the argv, in order.
        :param stdin: The caller's stdin payload, or None.

        :returns: The channel text, or None when there is nothing to send.
    """
    rtnval = posix_channel_stdin(secret_values=secret_values, stdin=stdin)
    return rtnval


def _secret_prelude(variable: str) -> str:
    """
        The shell clause that reads one base64 line from stdin into
        ``variable`` and decodes it there.  See
        :func:`ccai.sysman.common.sshposixcommand.posix_secret_prelude`.
    """
    rtnval = posix_secret_prelude(variable=variable, base64_decode=GNU_BASE64_DECODE)
    return rtnval


def _build_shell_command(
    *,
    args: list[str],
    context: ExecutionContext,
    sudo_path: str,
    decode_base64_stdin: bool = False,
    stdin_from_devnull: bool = False,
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
        With ``stdin_from_devnull`` (no channel text to send) the command
        reads ``/dev/null``, so it gets end-of-file at once.
        See :func:`ccai.sysman.common.sshposixcommand.posix_command_line`.

        :raises SemanticError: When an ``env`` name is not a shell variable
                               name (it would be put on the line unquoted).
    """
    rtnval = posix_command_line(
        args=args,
        env=context.env,
        cwd=context.cwd,
        elevated=context.elevated,
        sudo_path=sudo_path,
        decode_base64_stdin=decode_base64_stdin,
        base64_decode=GNU_BASE64_DECODE,
        stdin_from_devnull=stdin_from_devnull,
    )
    return rtnval

# Tests for the SSHCommandRunner adapter that wraps SshAgent.
#
# The adapter itself is transport-agnostic; these tests feed it a stub
# SshAgent that captures the shell command line and queued response.

import base64
import logging
import os
import shutil
import socket
import subprocess
import sys

from dataclasses import dataclass, field
from typing import Any, Optional

from ccai import testbase

from ccai.errors.exceptions import SemanticError, SkipError
from ccai.interfaces.icommandrunner import SecretArg, runner_capabilities

from ccai.sysman.linux.redhat.aspects.persistence import (
    STDIN_FED_STDOUT_PLACEHOLDER,
    PersistenceAspect,
    PersistenceAspectConfig,
)

from ccai.sysman.linux.redhat.runners.models import SSHErrorType
from ccai.sysman.linux.redhat.runners.models import ExecutionContext
from ccai.sysman.linux.redhat.runners.ssh import (
    SSHCommandRunner,
    SSHRunnerConfig,
    _build_shell_command,
    _channel_stdin,
)


@dataclass
class _FakeSshAgent:
    """
        Drop-in replacement for :class:`ccai.interop.protocols.ssh.sshagent.SshAgent`
        that records each command and returns queued results.
    """
    queued_results: list = field(default_factory=list)
    raise_on_run: Optional[Exception] = None
    calls: list = field(default_factory=list)

    def run_cmd(
        self,
        command: str,
        *,
        exp_status: Any = None,
        user: Any = None,
        pty_params: Any = None,
        aspects: Any = None,
        ssh_client: Any = None,
        **kwargs: Any,
    ) -> tuple:
        call = {"command": command, "aspects": aspects}
        call.update(kwargs)
        self.calls.append(call)
        if self.raise_on_run is not None:
            raise self.raise_on_run
        if len(self.queued_results) > 0:
            next_result = self.queued_results.pop(0)
            return next_result
        return (0, "", "")


def _make_runner(agent: _FakeSshAgent) -> SSHCommandRunner:
    """
        Build an :class:`SSHCommandRunner` that uses ``agent`` as its transport.
    """
    config = SSHRunnerConfig(agent=agent)
    runner = SSHCommandRunner(config)
    return runner


def test_dry_run_skips_agent_invocation():
    """
        dry_run must produce a synthetic result without touching the agent.
    """
    agent = _FakeSshAgent()
    runner = SSHCommandRunner(SSHRunnerConfig(agent=agent, dry_run=True))
    result = runner.run(["ls"])
    testbase.assert_true(result.dry_run)
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.transport, "ssh")
    testbase.assert_equal(agent.calls, [])
    return


def test_run_dispatches_shell_command_to_agent():
    """
        run() must build a single shell command line and pass it to run_cmd.
    """
    agent = _FakeSshAgent(queued_results=[(0, "hello\n", "")])
    runner = _make_runner(agent)
    result = runner.run(["echo", "hello"])
    testbase.assert_equal(result.exit_code, 0)
    testbase.assert_equal(result.stdout, "hello\n")
    testbase.assert_equal(result.transport, "ssh")
    testbase.assert_false(result.timed_out)
    testbase.assert_equal(len(agent.calls), 1)
    testbase.assert_true("echo hello" in agent.calls[0]["command"])
    return


def test_elevation_prepends_sudo_in_command_line():
    """
        elevated=True must prepend ``sudo -n`` to the quoted argv.
    """
    agent = _FakeSshAgent(queued_results=[(0, "", "")])
    runner = _make_runner(agent)
    runner.run(["ls"], elevated=True)
    testbase.assert_true("/usr/bin/sudo -n ls" in agent.calls[-1]["command"])
    return


def test_cwd_and_env_are_chained_with_ampersand():
    """
        cwd and env must produce ``export`` and ``cd`` clauses chained with &&.
    """
    agent = _FakeSshAgent(queued_results=[(0, "", "")])
    runner = _make_runner(agent)
    runner.run(["ls"], cwd="/opt/app", env={"FOO": "bar baz"})
    sent = agent.calls[-1]["command"]
    testbase.assert_true("export FOO='bar baz'" in sent)
    testbase.assert_true("cd /opt/app" in sent)
    testbase.assert_true(" && " in sent)
    return


def test_stdin_goes_to_the_channel_not_the_command_line():
    """
        A stdin payload (file contents, keys, passwords) must be passed to
        run_cmd as ``stdin`` and appear nowhere in the remote command line,
        where the target's process list would show it.
    """
    agent = _FakeSshAgent(queued_results=[(0, "", "")])
    runner = _make_runner(agent)
    payload = "s3cret-line1\nline2\n"
    runner.run(["tee", "/etc/app.conf"], stdin=payload, elevated=True)
    call = agent.calls[-1]
    testbase.assert_equal(call["stdin"], payload)
    testbase.assert_true("tee /etc/app.conf" in call["command"])
    testbase.assert_true("s3cret" not in call["command"])
    testbase.assert_true("base64" not in call["command"])
    testbase.assert_true("printf" not in call["command"])
    return


def test_stdin_keyword_is_only_passed_when_given():
    """
        Without stdin the agent is called without the keyword, so agents
        written before it existed keep working.
    """
    agent = _FakeSshAgent(queued_results=[(0, "", "")])
    runner = _make_runner(agent)
    runner.run(["ls"])
    testbase.assert_true("stdin" not in agent.calls[-1])
    return


def test_stdin_misuse_is_raised_not_turned_into_a_result():
    """
        A SemanticError from the agent (for example stdin refused for a PTY
        agent) is raised to the caller instead of becoming exit code -1.
    """
    agent = _FakeSshAgent(raise_on_run=SemanticError("stdin cannot be used with a PTY"))
    runner = _make_runner(agent)
    raised = None
    try:
        runner.run(["cat"], stdin="data")
    except SemanticError as xcpt:
        raised = xcpt
    testbase.assert_true(raised is not None)
    return


def test_metrics_accumulate_across_runs():
    """
        Successive runs accrue success and failure counts separately.
    """
    agent = _FakeSshAgent(queued_results=[
        (0, "", ""),
        (1, "", "fail"),
    ])
    runner = _make_runner(agent)
    runner.run(["true"])
    runner.run(["false"])
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.success_count, 1)
    testbase.assert_equal(metrics.failure_count, 1)
    testbase.assert_true(metrics.avg_duration_ms is not None)
    return


def test_reset_metrics_clears_counters():
    """
        reset_metrics() returns all counters to zero.
    """
    agent = _FakeSshAgent(queued_results=[(0, "", "")])
    runner = _make_runner(agent)
    runner.run(["true"])
    runner.reset_metrics()
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.success_count, 0)
    testbase.assert_equal(metrics.failure_count, 0)
    return


def test_socket_timeout_is_surfaced_as_timed_out_result():
    """
        A socket.timeout from run_cmd must yield a RunResult with timed_out=True.
    """
    agent = _FakeSshAgent(raise_on_run=socket.timeout("read timed out"))
    runner = _make_runner(agent)
    result = runner.run(["sleep", "100"], timeout=1.0)
    testbase.assert_true(result.timed_out)
    testbase.assert_equal(result.exit_code, -1)
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.timeout_count, 1)
    testbase.assert_equal(metrics.last_error_type, SSHErrorType.TIMEOUT_ERROR)
    return


def test_generic_exception_is_recorded_as_failure():
    """
        A non-timeout exception is surfaced as a failed RunResult and recorded
        in the reliability metrics.
    """
    agent = _FakeSshAgent(raise_on_run=RuntimeError("boom"))
    runner = _make_runner(agent)
    result = runner.run(["true"])
    testbase.assert_false(result.success)
    testbase.assert_equal(result.exit_code, -1)
    metrics = runner.get_metrics()
    testbase.assert_equal(metrics.failure_count, 1)
    testbase.assert_equal(metrics.connection_error_count, 1)
    testbase.assert_true(metrics.last_error is not None)
    return


def test_agent_is_lazy_built_when_not_supplied():
    """
        Omitting ``agent`` but supplying ``host``/``username`` should build an SshAgent.
    """
    from unittest import mock
    with mock.patch(
        "ccai.sysman.linux.redhat.runners.ssh._import_ssh_deps"
    ) as import_mock:
        captured = {}

        def _fake_agent_factory(*, host, primary_credential, port):
            captured["host"] = host
            captured["port"] = port
            captured["credential"] = primary_credential
            return _FakeSshAgent()

        class _FakeCredential:
            def __init__(self, *, identifier, categories, username,
                         password=None, keyfile=None, allow_agent=False):
                self.identifier = identifier
                self.categories = categories
                self.username = username
                self.password = password
                self.keyfile = keyfile
                self.allow_agent = allow_agent

        class _AspectsCmd:
            def __init__(self, **kwargs):
                self.kwargs = kwargs

        import_mock.return_value = (
            _fake_agent_factory, _AspectsCmd, _FakeCredential, None,
        )

        SSHCommandRunner(SSHRunnerConfig(
            host="host.example.com", username="root", port=2222,
        ))
    testbase.assert_equal(captured["host"], "host.example.com")
    testbase.assert_equal(captured["port"], 2222)
    testbase.assert_equal(captured["credential"].username, "root")
    return


def test_aspect_invocation_order_matches_local_runner():
    """
        before/after aspects run in registration and reverse-registration order.
    """
    from ccai.sysman.linux.redhat.runners.models import ExecutionContext, RunResult

    @dataclass
    class _RecordingAspect:
        name: str
        events: list
        enabled: bool = True

        def before_execute(self, context: ExecutionContext) -> None:
            self.events.append(("before", self.name))
            return

        def after_execute(
            self, context: ExecutionContext, result: RunResult,
        ) -> RunResult:
            self.events.append(("after", self.name))
            return result

    events: list = []
    agent = _FakeSshAgent(queued_results=[(0, "", "")])
    runner = _make_runner(agent)
    runner.add_aspect(_RecordingAspect(name="A", events=events))
    runner.add_aspect(_RecordingAspect(name="B", events=events))
    runner.run(["echo"])
    testbase.assert_equal(
        events,
        [("before", "A"), ("before", "B"), ("after", "B"), ("after", "A")],
    )
    return


def test_classify_error_maps_socket_timeout():
    """
        _classify_error() maps socket.timeout to SSHErrorType.TIMEOUT_ERROR.
    """
    agent = _FakeSshAgent()
    runner = _make_runner(agent)
    err_type = runner._classify_error(socket.timeout())
    testbase.assert_equal(err_type, SSHErrorType.TIMEOUT_ERROR)
    return


# ----------------------------------------------------------------------
# W11: foundations 1.4.0 runner capabilities
# ----------------------------------------------------------------------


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

    def update_command(self, entry_id: str, result) -> None:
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


def test_ssh_runner_declares_its_capabilities():
    """
        The SSH runner declares private_stdin, binary_stdin, secret_args and
        streaming_output (interop 2.1.0 SshAgent.run_cmd(on_output=)).
    """
    caps = runner_capabilities(_make_runner(_FakeSshAgent()))
    testbase.assert_true(caps.private_stdin)
    testbase.assert_true(caps.binary_stdin)
    testbase.assert_true(caps.secret_args)
    testbase.assert_true(caps.streaming_output)
    return


def test_bytes_stdin_goes_to_the_channel_as_base64_and_is_decoded_remotely():
    """
        Bytes stdin is written to the channel as base64 text and the command
        reads it through ``base64 -d |``; neither the payload nor its
        encoding is on the command line.
    """
    agent = _FakeSshAgent(queued_results=[(0, "", "")])
    runner = _make_runner(agent)
    payload = b"\x00\xffKEYMATERIAL\r\n"
    runner.run(["tee", "/boot/efi/x.bin"], stdin=payload, elevated=True)
    call = agent.calls[-1]
    encoded = base64.b64encode(payload).decode("ascii")
    testbase.assert_equal(call["stdin"], encoded)
    testbase.assert_true(call["command"].endswith(
        "base64 -d | /usr/bin/sudo -n tee /boot/efi/x.bin"
    ))
    testbase.assert_true(encoded not in call["command"])
    testbase.assert_true("KEYMATERIAL" not in call["command"])
    return


def test_capture_bytes_recovers_the_raw_output():
    """
        capture_bytes fills stdout_bytes with the exact bytes, recovered
        from SshAgent's lossless 'surrogateescape' text; stdout is the text
        as before.
    """
    raw = b"\x00\xff\xfeok\r\n\xc3\xa9"
    text = raw.decode("utf-8", "surrogateescape")
    agent = _FakeSshAgent(queued_results=[(0, text, "")])
    runner = _make_runner(agent)
    result = runner.run(["cat", "/boot/efi/x.bin"], capture_bytes=True)
    testbase.assert_equal(result.stdout_bytes, raw)
    testbase.assert_equal(result.stdout, text)
    return


def test_stdout_bytes_is_unset_without_capture_bytes():
    """
        Without capture_bytes the result is as before: stdout_bytes is None.
    """
    agent = _FakeSshAgent(queued_results=[(0, "out", "")])
    runner = _make_runner(agent)
    result = runner.run(["echo", "out"])
    testbase.assert_true(result.stdout_bytes is None)
    return


def test_capture_bytes_on_a_transport_failure_gives_empty_bytes():
    """
        A failed run with capture_bytes yields empty stdout_bytes.
    """
    agent = _FakeSshAgent(raise_on_run=RuntimeError("boom"))
    runner = _make_runner(agent)
    result = runner.run(["cat", "x"], capture_bytes=True)
    testbase.assert_equal(result.exit_code, -1)
    testbase.assert_equal(result.stdout_bytes, b"")
    return


def test_secret_arg_value_is_sent_on_the_channel_not_the_command_line():
    """
        A SecretArg value is never on the command line SshAgent logs: the
        command line references a shell variable that a prelude reads from
        the channel, where the value travels base64-encoded ahead of the
        caller's stdin.
    """
    agent = _FakeSshAgent(queued_results=[(0, "", "")])
    runner = _make_runner(agent)
    secret_value = "vm-pass-W11-0042"
    result = runner.run(
        ["vmrun", "-gp", SecretArg(secret_value), "start", "a.vmx"],
        stdin="payload\n",
    )
    call = agent.calls[-1]
    encoded = base64.b64encode(secret_value.encode("utf-8")).decode("ascii")
    testbase.assert_true(secret_value not in call["command"])
    testbase.assert_true(encoded not in call["command"])
    testbase.assert_true('vmrun -gp "$__ccai_secret_0" start a.vmx' in call["command"])
    testbase.assert_equal(call["stdin"], encoded + "\n" + "payload\n")
    testbase.assert_true(isinstance(result.command[2], SecretArg))
    testbase.assert_true(secret_value not in repr(result.command))
    return


def test_secret_arg_is_absent_from_records_errors_and_logs():
    """
        With a persistence aspect and a failing transport whose error quotes
        the command line, the SecretArg value is in no record, metric, error
        text or log record.
    """
    secret_value = "vm-pass-W11-0043"

    class _QuotingAgent(_FakeSshAgent):
        def run_cmd(self, command, **kwargs):
            super().run_cmd(command, **kwargs)
            logging.getLogger("fake.sshagent").error("CMD: %s", command)
            raise RuntimeError("Timeout while executing SSH command. command=%s" % command)

    storage = _InMemoryStorage()
    runner = _make_runner(_QuotingAgent())
    runner.add_aspect(PersistenceAspect(PersistenceAspectConfig(storage_backend=storage)))

    def _do_run():
        rtnval = runner.run(["vmrun", "-gp", SecretArg(secret_value), "list"])
        return rtnval

    result, collector = _run_with_log_capture(_do_run)

    testbase.assert_equal(result.exit_code, -1)
    testbase.assert_true(secret_value not in result.stderr)
    testbase.assert_true(secret_value not in str(runner.get_metrics().last_error))
    testbase.assert_equal(storage.entries[0].command, ["vmrun", "-gp", "***", "list"])
    logged_result = list(storage.updates.values())[0]
    testbase.assert_true(secret_value not in " ".join(logged_result.command))
    testbase.assert_true(secret_value not in collector.all_text())
    return


def test_stdin_content_is_absent_from_records_and_logs():
    """
        A stdin payload goes only to the channel: it is absent from the
        command line, the command log (its echo on stdout is replaced) and
        every log record of the runner.
    """
    payload = "token=W11-STDIN-SECRET\n"
    agent = _FakeSshAgent(queued_results=[(0, payload, "")])
    storage = _InMemoryStorage()
    runner = _make_runner(agent)
    runner.add_aspect(PersistenceAspect(PersistenceAspectConfig(storage_backend=storage)))

    def _do_run():
        rtnval = runner.run(["tee", "/etc/app.conf"], stdin=payload, elevated=True)
        return rtnval

    result, collector = _run_with_log_capture(_do_run)

    testbase.assert_equal(agent.calls[-1]["stdin"], payload)
    testbase.assert_true("W11-STDIN-SECRET" not in agent.calls[-1]["command"])
    testbase.assert_true("W11-STDIN-SECRET" not in repr(storage.entries[0]))
    logged_result = list(storage.updates.values())[0]
    testbase.assert_equal(logged_result.stdout, STDIN_FED_STDOUT_PLACEHOLDER)
    testbase.assert_true("W11-STDIN-SECRET" not in collector.all_text())
    testbase.assert_equal(result.stdout, payload)
    return


def test_remote_shell_line_decodes_secrets_and_bytes_stdin():
    """
        The command line and channel text the runner builds, run by a real
        POSIX shell (what the SSH server does), give the command the exact
        SecretArg values as argv and the exact bytes on stdin, and keep the
        command's exit code.
    """
    if not sys.platform.startswith("linux"):
        raise SkipError("The remote shell line check needs a Linux host (sh, GNU base64).")
    shell_path = shutil.which("sh")
    if shell_path is None or shutil.which("base64") is None:
        raise SkipError("The remote shell line check needs 'sh' and 'base64'.")

    program = (
        "import sys; data = sys.stdin.buffer.read(); "
        "print(repr(sys.argv[1:])); print(repr(data)); sys.exit(3)"
    )
    secrets = ["pa ss'\"$x`y`\n\n", "", "\u00fcn\u00ef"]
    payload = b"\x00\xff\r\nbin"
    args = [sys.executable, "-c", program,
            SecretArg(secrets[0]), "plain", SecretArg(secrets[1]), SecretArg(secrets[2])]
    context = ExecutionContext(
        args=args, elevated=False, cwd=None, env={"W11": "1"}, timeout=None,
        transport="ssh", dry_run=False,
    )
    command_line = _build_shell_command(
        args=args, context=context, sudo_path="sudo", decode_base64_stdin=True,
    )
    channel_text = _channel_stdin(
        secret_values=[arg for arg in args if isinstance(arg, SecretArg)],
        stdin=payload,
    )
    for secret in secrets[:1] + secrets[2:]:
        testbase.assert_true(secret not in command_line)

    proc = subprocess.run(
        [shell_path, "-c", command_line],
        input=channel_text.encode("utf-8"), capture_output=True, timeout=60,
    )
    lines = proc.stdout.decode("utf-8").splitlines()
    testbase.assert_equal(proc.returncode, 3)
    testbase.assert_equal(lines[0], repr([secrets[0], "plain", secrets[1], secrets[2]]))
    testbase.assert_equal(lines[1], repr(payload))
    return


# ----------------------------------------------------------------------
# W12 P3: either interop SSH backend, no direct paramiko import
# ----------------------------------------------------------------------
def test_runner_module_does_not_import_paramiko():
    """
        Importing the runner and classifying an error import no paramiko:
        interop owns the SSH backends (W12 P3).
    """
    program = (
        "import sys, socket\n"
        "from ccai.sysman.linux.redhat.runners.ssh import SSHCommandRunner, SSHRunnerConfig\n"
        "class Agent:\n"
        "    def run_cmd(self, command, **kwargs):\n"
        "        raise socket.timeout()\n"
        "runner = SSHCommandRunner(SSHRunnerConfig(agent=Agent()))\n"
        "runner._classify_error(RuntimeError('x'))\n"
        "print('paramiko' in sys.modules)\n"
    )
    proc = subprocess.run([sys.executable, "-c", program], capture_output=True, timeout=120)
    testbase.assert_equal(proc.returncode, 0, proc.stderr.decode("utf-8", "replace"))
    testbase.assert_equal(proc.stdout.decode("ascii").strip(), "False")
    return


def test_interop_and_paramiko_errors_are_classified_alike():
    """
        The exceptions of both interop backends get the same SSHErrorType.
    """
    from unittest import mock
    from ccai.interop.protocols.ssh.exceptions import (
        SshAuthenticationError,
        SshChannelOpenError,
        SshError,
        SshHostKeyError,
        SshTimeout,
    )
    # paramiko's exceptions are checked while an interop 1.x with the
    # paramiko backend is installed; interop 2.0 removed paramiko (W12 P4).
    paramiko = _installed_paramiko()

    runner = _make_runner(_FakeSshAgent())
    cases = [
        (SshAuthenticationError("denied"), SSHErrorType.AUTH_ERROR),
        (SshHostKeyError("changed"), SSHErrorType.HOST_KEY_ERROR),
        (SshChannelOpenError("refused"), SSHErrorType.CHANNEL_ERROR),
        (SshTimeout("slow"), SSHErrorType.TIMEOUT_ERROR),
        (SshError("protocol"), SSHErrorType.NETWORK_ERROR),
    ]
    if paramiko is not None:
        from paramiko.buffered_pipe import PipeTimeout

        cases.extend([
            (paramiko.AuthenticationException("denied"), SSHErrorType.AUTH_ERROR),
            (paramiko.BadAuthenticationType("denied", ["publickey"]), SSHErrorType.AUTH_ERROR),
            (paramiko.BadHostKeyException("h", mock.Mock(), mock.Mock()), SSHErrorType.HOST_KEY_ERROR),
            (paramiko.SSHException("Server '[h]:22' not found in known_hosts"), SSHErrorType.HOST_KEY_ERROR),
            (paramiko.ChannelException(1, "refused"), SSHErrorType.CHANNEL_ERROR),
            (PipeTimeout(), SSHErrorType.TIMEOUT_ERROR),
            (paramiko.SSHException("Error reading SSH protocol banner"), SSHErrorType.NETWORK_ERROR),
        ])
    for error, expected in cases:
        testbase.assert_equal(runner._classify_error(error), expected, repr(error))
    return


def test_agent_settings_are_passed_only_when_given():
    from unittest import mock

    captured = []

    def fake_agent(*, host, primary_credential, **kwargs):
        captured.append(kwargs)
        return _FakeSshAgent()

    from ccai.interop.aspects import AspectsCmd
    from ccai.credentials.sshcredential import SshCredential

    with mock.patch("ccai.sysman.linux.redhat.runners.ssh._import_ssh_deps",
                    return_value=(fake_agent, AspectsCmd, SshCredential, None)):
        SSHCommandRunner(SSHRunnerConfig(host="h", username="u"))
        SSHCommandRunner(SSHRunnerConfig(host="h", username="u", backend="native", known_hosts_path="/kh",
                                         verify_host_keys=False))
    testbase.assert_equal(captured[0], {"port": 22})
    testbase.assert_equal(captured[1], {"port": 22, "backend": "native", "known_hosts_path": "/kh",
                                        "verify_host_keys": False})
    return


def test_environment_name_that_is_not_a_shell_name_is_refused():
    agent = _FakeSshAgent()
    runner = _make_runner(agent)
    raised = None
    try:
        runner.run(["true"], env={"A; reboot": "1"})
    except SemanticError as err:
        raised = err
    testbase.assert_true(raised is not None)
    testbase.assert_equal(agent.calls, [])
    return


def _require_end_to_end():
    if os.name != "posix" or shutil.which("base64") is None:
        raise SkipError("The end-to-end SSH runner tests need a POSIX host with 'base64'.")
    return


def _e2e_runner(server, backend, **config):
    from ccai.interop.aspects import AspectsCmd
    from ccai.tests.sysman.linux.redhat.runners.sshrunnertestserver import LOOPBACK, TEST_PASSWORD, TEST_USERNAME

    aspects = AspectsCmd(connection_timeout=20, connection_interval=0.2, inactivity_timeout=30,
                         inactivity_interval=0.01, completion_timeout=60)
    options = {"host": LOOPBACK, "port": server.port, "username": TEST_USERNAME, "password": TEST_PASSWORD,
               "known_hosts_path": server.known_hosts_path, "backend": backend, "aspects": aspects}
    options.update(config)
    rtnval = SSHCommandRunner(SSHRunnerConfig(**options))
    return rtnval


def test_end_to_end_secrets_bytes_and_status_on_both_backends():
    """
        Through codecraftai-protocol-ssh's embedded server and interop's
        SshAgent, on both backends: exact SecretArg argv, exact stdin bytes,
        the exit status, raw stdout, and no secret in the exec request.
    """
    from ccai.tests.sysman.linux.redhat.runners.sshrunnertestserver import (
        SSH_BACKENDS,
        RunnerTestServer,
        private_home,
    )
    _require_end_to_end()
    program = (
        "import os, sys; data = sys.stdin.buffer.read(); "
        "print(repr(sys.argv[1:])); print(repr(data)); print(os.environ.get('W12')); "
        "sys.stdout.flush(); sys.stdout.buffer.write(b'\\xff'); sys.exit(3)"
    )
    secrets = ["pa ss'\"$x`y`\n\n", "", "ünï"]
    payload = b"\x00\xff\r\nbin"
    for backend in SSH_BACKENDS:
        with private_home():
            with RunnerTestServer() as server:
                runner = _e2e_runner(server, backend)
                args = [sys.executable, "-c", program, SecretArg(secrets[0]), "plain", SecretArg(secrets[1]),
                        SecretArg(secrets[2])]
                result = runner.run(args, stdin=payload, env={"W12": "p3"}, capture_bytes=True)
                exec_commands = list(server.exec_commands)
            testbase.assert_equal(server.leftover_threads, [], backend)
        context = "%s: %r" % (backend, result)
        lines = result.stdout_bytes.split(b"\n")
        testbase.assert_equal(result.exit_code, 3, context)
        testbase.assert_equal(lines[0].decode("utf-8"), repr([secrets[0], "plain", secrets[1], secrets[2]]),
                              context)
        testbase.assert_equal(lines[1].decode("utf-8"), repr(payload), context)
        testbase.assert_equal(lines[2], b"p3", context)
        testbase.assert_equal(lines[3], b"\xff", context)
        for secret in (secrets[0], secrets[2]):
            testbase.assert_true(all(secret not in command for command in exec_commands), context)
    return


def test_end_to_end_auth_and_host_key_failures_on_both_backends():
    from ccai.tests.sysman.linux.redhat.runners.sshrunnertestserver import (
        SSH_BACKENDS,
        RunnerTestServer,
        private_home,
    )
    _require_end_to_end()
    for backend in SSH_BACKENDS:
        with private_home() as home:
            empty_known_hosts = os.path.join(home, "known_hosts_empty")
            open(empty_known_hosts, "w").close()
            with RunnerTestServer() as server:
                bad_password = _e2e_runner(server, backend, password="wrong-password")
                auth_result = bad_password.run(["true"])
                unknown_key = _e2e_runner(server, backend, known_hosts_path=empty_known_hosts)
                key_result = unknown_key.run(["true"])
                exec_commands = list(server.exec_commands)
            testbase.assert_equal(server.leftover_threads, [], backend)
        testbase.assert_equal(auth_result.exit_code, -1, backend)
        testbase.assert_true("wrong-password" not in auth_result.stderr, backend)
        testbase.assert_equal(bad_password.get_metrics().last_error_type, SSHErrorType.AUTH_ERROR,
                              "%s: %s" % (backend, bad_password.get_metrics().last_error))
        testbase.assert_equal(key_result.exit_code, -1, backend)
        testbase.assert_equal(unknown_key.get_metrics().last_error_type, SSHErrorType.HOST_KEY_ERROR,
                              "%s: %s" % (backend, unknown_key.get_metrics().last_error))
        testbase.assert_equal(exec_commands, [], backend)
    return


# ----------------------------------------------------------------------
# D69: a command without stdin reads /dev/null
# ----------------------------------------------------------------------
def test_command_without_stdin_reads_devnull_and_with_stdin_does_not():
    agent = _FakeSshAgent()
    runner = _make_runner(agent)
    runner.run(["cat"])
    runner.run(["cat"], stdin="x")
    runner.run(["tool", SecretArg("s")])
    testbase.assert_true(agent.calls[0]["command"].endswith("cat < /dev/null"))
    testbase.assert_true("/dev/null" not in agent.calls[1]["command"])
    testbase.assert_true("/dev/null" not in agent.calls[2]["command"])
    return


def test_end_to_end_command_reading_stdin_without_stdin_ends_on_both_backends():
    """
        Before D69 a command that reads stdin, run without stdin, waited for
        interop's inactivity timeout; now it gets end-of-file at once.
    """
    from ccai.tests.sysman.linux.redhat.runners.sshrunnertestserver import (
        SSH_BACKENDS,
        RunnerTestServer,
        private_home,
    )
    _require_end_to_end()
    program = "import sys; print(len(sys.stdin.buffer.read()))"
    for backend in SSH_BACKENDS:
        with private_home():
            with RunnerTestServer() as server:
                result = _e2e_runner(server, backend).run([sys.executable, "-c", program])
            testbase.assert_equal(server.leftover_threads, [], backend)
        testbase.assert_equal(result.exit_code, 0, "%s: %r" % (backend, result))
        testbase.assert_equal(result.stdout.strip(), "0", backend)
        testbase.assert_false(result.timed_out, backend)
    return


def _installed_paramiko():
    """
        :returns: The paramiko module when it is installed (interop 1.x
                  brings it), otherwise None (interop 2.0 removed it).
    """
    import importlib
    import importlib.util

    rtnval = None
    if importlib.util.find_spec("paramiko") is not None:
        rtnval = importlib.import_module("paramiko")
    return rtnval


# ----------------------------------------------------------------------
# Streaming output (stream_output=True, interop 2.1.0)
# ----------------------------------------------------------------------
class _ChunkingAgent(_FakeSshAgent):
    """
        Passes ``out_chunks`` / ``err_chunks`` to the run_cmd callbacks it is
        given, then returns their concatenation (or raises ``raise_on_run``).
    """

    def __init__(self, out_chunks=(), err_chunks=(), raise_on_run=None):
        super().__init__(raise_on_run=raise_on_run)
        self.out_chunks = list(out_chunks)
        self.err_chunks = list(err_chunks)

    def run_cmd(self, command, **kwargs):
        self.calls.append(dict(kwargs, command=command))
        for name, chunks in (("on_output", self.out_chunks), ("on_error", self.err_chunks)):
            if name in kwargs:
                for chunk in chunks:
                    kwargs[name](chunk)
        if self.raise_on_run is not None:
            raise self.raise_on_run
        return (0, "".join(self.out_chunks), "".join(self.err_chunks))


class _CallbackStop(Exception):
    pass


def test_stream_output_passes_the_chunks_while_the_command_runs():
    agent = _ChunkingAgent(out_chunks=["one ", "two\n"], err_chunks=["warn\n"])
    out, err = [], []
    result = _make_runner(agent).run(["prog"], on_output=out.append, on_error=err.append, stream_output=True)
    testbase.assert_equal(out, ["one ", "two\n"])
    testbase.assert_equal(err, ["warn\n"])
    testbase.assert_equal((result.exit_code, result.stdout, result.stderr), (0, "one two\n", "warn\n"))
    return


def test_without_stream_output_the_callbacks_get_the_output_once():
    agent = _ChunkingAgent(out_chunks=["one ", "two\n"], err_chunks=["warn\n"])
    out, err = [], []
    _make_runner(agent).run(["prog"], on_output=out.append, on_error=err.append)
    testbase.assert_false("on_output" in agent.calls[0] or "on_error" in agent.calls[0], repr(agent.calls))
    testbase.assert_equal((out, err), (["one two\n"], ["warn\n"]))
    return


def test_a_failing_stream_callback_propagates_and_a_transport_failure_is_a_result():
    def on_output(text):
        raise _CallbackStop(text)

    raised = None
    try:
        _make_runner(_ChunkingAgent(out_chunks=["x"])).run(["prog"], on_output=on_output, stream_output=True)
    except _CallbackStop as xcpt:
        raised = xcpt
    testbase.assert_true(raised is not None, "the callback's exception was turned into a result")

    out = []
    agent = _ChunkingAgent(out_chunks=["partial"], raise_on_run=RuntimeError("connection reset"))
    result = _make_runner(agent).run(["prog"], on_output=out.append, stream_output=True)
    testbase.assert_equal(result.exit_code, -1)
    testbase.assert_equal(out, ["partial"])
    return


def test_end_to_end_stream_output_arrives_before_the_command_finishes_on_both_backends():
    """
        The program prints a line, then waits until the callback has created
        a marker file: it only prints 'second' when the first line reached
        the callback while it was running.
    """
    from ccai.tests.sysman.linux.redhat.runners.sshrunnertestserver import (
        SSH_BACKENDS,
        RunnerTestServer,
        private_home,
    )
    _require_end_to_end()
    import tempfile
    program = (
        "import os, sys, time\n"
        "marker = sys.argv[1]\n"
        "print('first', flush=True)\n"
        "end = time.monotonic() + 30\n"
        "while not os.path.exists(marker) and time.monotonic() < end:\n"
        "    time.sleep(0.02)\n"
        "print('second' if os.path.exists(marker) else 'not-streamed', flush=True)\n"
    )
    for backend in SSH_BACKENDS:
        with private_home():
            with RunnerTestServer() as server:
                marker = os.path.join(tempfile.mkdtemp(dir=server.workdir), "marker")
                chunks = []

                def on_output(text, marker=marker, chunks=chunks):
                    chunks.append(text)
                    if not os.path.exists(marker):
                        with open(marker, "w") as marker_file:
                            marker_file.write("x")
                    return

                runner = _e2e_runner(server, backend)
                result = runner.run([sys.executable, "-c", program, marker], on_output=on_output,
                                    stream_output=True)
            testbase.assert_equal(server.leftover_threads, [], backend)
        context = "%s: %r %r" % (backend, result, chunks)
        testbase.assert_equal(result.exit_code, 0, context)
        testbase.assert_equal(result.stdout.splitlines(), ["first", "second"], context)
        testbase.assert_equal("".join(chunks), result.stdout, context)
    return

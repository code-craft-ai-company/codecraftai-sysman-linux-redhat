# Requirements - Command Runner Architecture

## Introduction

The command runner architecture provides the foundational abstraction for executing commands on Red Hat Linux systems, supporting both local and remote (SSH) execution modes. This architecture enables all system management features in the `codecraftai-sysman-linux-redhat` package to operate transparently across local and remote systems while maintaining reliability, auditability, and testability.

The architecture introduces three key concepts:

1. **Command Runner Abstraction**: A unified interface (`ICommandRunner`) with pluggable implementations for local and SSH execution
2. **Measured Reliability**: Automatic tracking and reporting of reliability metrics for SSH operations, including connection stability, retry behavior, and failure modes
3. **Execution Aspects**: Cross-cutting concerns that control command execution behavior, including persistence (command history logging), retry policies, and timeout strategies

A maintenance coordinator instantiates a command runner (local or SSH) and injects it into system management features. The features remain agnostic to the execution mode, while the runner handles transport-specific concerns and applies configured aspects.

---

## Glossary

- **Command Runner**: An implementation of `ICommandRunner` that executes commands either locally or over SSH
- **Execution Aspect**: A reusable behavior that wraps command execution to provide cross-cutting functionality (logging, retries, metrics)
- **Reliability Metric**: A measured value tracking the success, failure, or performance of command execution over SSH
- **Persistence Aspect**: An aspect that logs command execution details to a persistent store for audit and replay purposes
- **Transport**: The mechanism used to execute commands (local subprocess or SSH connection)

---

## Requirements

### Requirement 1: Unified Command Runner Interface

**User Story:** As a system management feature developer, I want a single interface for command execution, so that my feature works identically whether commands run locally or over SSH.

#### Acceptance Criteria

1. WHEN a feature receives an `ICommandRunner` instance THE SYSTEM SHALL execute commands through the runner without knowledge of the underlying transport.
2. WHEN the runner is a `LocalCommandRunner` THE SYSTEM SHALL execute commands via local subprocess invocation.
3. WHEN the runner is an `SSHCommandRunner` THE SYSTEM SHALL execute commands via SSH connection to a remote host.
4. WHEN a command is executed THE SYSTEM SHALL return a `RunResult` with the same structure regardless of transport.
5. WHEN a feature requests elevated execution THE SYSTEM SHALL apply the appropriate elevation mechanism for the transport (sudo for local, sudo over SSH for remote).

---

### Requirement 2: SSH Transport via SshAgent

**User Story:** As a maintenance coordinator, I want SSH connection concerns (credential handling, jump hosts, multi-user exec, PTY, reconnection) to be delegated to a dedicated SSH agent so that the runner does not reimplement transport logic.

#### Acceptance Criteria

1. WHEN an `SSHCommandRunner` is instantiated with `dry_run=False` THE SYSTEM SHALL lazily import the SSH dependencies (`ccai.interop.protocols.ssh.sshagent.SshAgent`, `ccai.interop.aspects.AspectsCmd`, `ccai.credentials.sshcredential.SshCredential`, and interop's SSH exceptions module `ccai.interop.protocols.ssh.exceptions`) and construct an `SshAgent`.  paramiko is not imported by the runner: interop owns the SSH backends (`"paramiko"` or `"native"`, selected with `SSHRunnerConfig.backend`).
2. WHEN the caller supplies a pre-built `agent` in the config THE SYSTEM SHALL use that agent and SHALL NOT construct credentials from the remaining config fields.
3. WHEN no pre-built agent is supplied THE SYSTEM SHALL build an `SshCredential` from the config's `username`, `password`, `key_filename`, and `credential_identifier` fields (defaulting `allow_agent=True`).
4. WHEN `host` is not provided and no pre-built agent is supplied THE SYSTEM SHALL raise `ValueError`.
5. WHEN `username` is not provided, no pre-built credential is supplied, and no pre-built agent is supplied THE SYSTEM SHALL raise `ValueError`.
6. WHEN the SSH dependencies are not installed in the environment THE SYSTEM SHALL raise `ImportError` with an install-hint message.
7. WHEN the runner is instantiated with `dry_run=True` THE SYSTEM SHALL NOT import SSH dependencies and SHALL NOT construct an agent.
8. Retry-over-transient-failures and connection-keepalive policies are NOT the runner's responsibility — callers layer a `RetryAspect` or configure their own `AspectsCmd` via `SSHRunnerConfig.aspects` to shape those behaviours.
9. WHEN `SSHRunnerConfig.backend`, `known_hosts_path` or `verify_host_keys=False` is set THE SYSTEM SHALL pass it to the `SshAgent` it builds; `backend=None` lets interop decide, and `verify_host_keys` defaults to True (unknown host keys rejected; False is an explicit opt-out).

---

### Requirement 3: SSH Reliability Measurement

**User Story:** As a maintenance coordinator, I want detailed metrics on SSH command execution reliability, so that I can identify and diagnose network or host issues affecting maintenance operations.

#### Acceptance Criteria

1. WHEN commands are executed over SSH THE SYSTEM SHALL track the number of successful executions, failed executions, connection errors, and timeouts.
2. WHEN a command execution completes THE SYSTEM SHALL record the execution duration in milliseconds.
3. WHEN a connection retry occurs THE SYSTEM SHALL increment a retry counter and record the retry reason.
4. WHEN reliability metrics are requested THE SYSTEM SHALL return an `SSHReliabilityMetrics` object with cumulative counts and timing statistics.
5. WHEN metrics are reset THE SYSTEM SHALL clear all counters and timing data.

---

### Requirement 4: Execution Aspect Framework

**User Story:** As a maintenance coordinator, I want to apply cross-cutting behaviors to command execution without modifying individual features, so that I can consistently enforce policies like logging, retries, and timeouts across all operations.

#### Acceptance Criteria

1. WHEN a command runner is configured with aspects THE SYSTEM SHALL apply each aspect in order before and after command execution.
2. WHEN an aspect's `before_execute` method is called THE SYSTEM SHALL pass the command arguments and execution context.
3. WHEN an aspect's `after_execute` method is called THE SYSTEM SHALL pass the command arguments, execution context, and `RunResult`.
4. WHEN an aspect raises an exception in `before_execute` THE SYSTEM SHALL abort command execution and propagate the exception.
5. WHEN multiple aspects are configured THE SYSTEM SHALL apply them in the order they were registered.

---

### Requirement 5: Persistence Aspect for Command History

**User Story:** As a maintenance coordinator, I want all executed commands to be logged to a persistent store, so that I can audit what operations were performed and replay them if needed.

#### Acceptance Criteria

1. WHEN a `PersistenceAspect` is configured with a storage backend THE SYSTEM SHALL log every command execution to the backend.
2. WHEN a command is about to execute THE SYSTEM SHALL record the command arguments, working directory, environment variables, timestamp, and execution mode (local/SSH).
3. WHEN a command execution completes THE SYSTEM SHALL update the log entry with exit code, stdout, stderr, duration, and success status.
4. WHEN a command execution fails or times out THE SYSTEM SHALL record the failure reason in the log entry.
5. WHEN the storage backend is unavailable THE SYSTEM SHALL log a warning but SHALL NOT fail the command execution.

---

### Requirement 6: Retry Aspect for Transient Failures

**User Story:** As a maintenance coordinator, I want commands to automatically retry on transient failures, so that temporary issues like network glitches do not cause maintenance workflows to fail.

#### Acceptance Criteria

1. WHEN a `RetryAspect` is configured with a retry policy THE SYSTEM SHALL retry failed commands according to the policy.
2. WHEN a command fails with a retryable error THE SYSTEM SHALL wait for the configured backoff duration and retry the command.
3. WHEN a command fails with a non-retryable error THE SYSTEM SHALL NOT retry and SHALL return the failure immediately.
4. WHEN the maximum retry count is reached THE SYSTEM SHALL return the last failure result.
5. WHEN a retry succeeds THE SYSTEM SHALL return the successful result and record the number of retries in the result metadata.

---

### Requirement 7: Timeout Aspect for Hung Commands

**User Story:** As a maintenance coordinator, I want a global timeout policy applied to all commands, so that hung processes do not block maintenance workflows indefinitely.

#### Acceptance Criteria

1. WHEN a `TimeoutAspect` is configured with a default timeout THE SYSTEM SHALL apply the timeout to all commands that do not specify their own timeout.
2. WHEN a command specifies its own timeout THE SYSTEM SHALL use the command-specific timeout instead of the aspect's default.
3. WHEN a command exceeds the timeout THE SYSTEM SHALL terminate the command and return a `RunResult` with `timed_out=True`.
4. WHEN a timeout occurs over SSH THE SYSTEM SHALL close the SSH channel and mark the connection as potentially unstable.

---

### Requirement 8: Local Command Runner Implementation

**User Story:** As a maintenance coordinator, I want to execute commands on the local system using subprocess, so that I can manage the system where the maintenance process is running.

#### Acceptance Criteria

1. WHEN a `LocalCommandRunner` executes a command THE SYSTEM SHALL invoke the command via `subprocess.run()` or equivalent.
2. WHEN `elevated=True` is requested THE SYSTEM SHALL prepend `sudo` to the command arguments.
3. WHEN a working directory is specified THE SYSTEM SHALL pass it as the `cwd` parameter to subprocess.
4. WHEN environment variables are specified THE SYSTEM SHALL merge them with the process environment and pass to subprocess.
5. WHEN a timeout is specified THE SYSTEM SHALL pass it to subprocess and handle `TimeoutExpired` exceptions.

---

### Requirement 9: SSH Command Runner Implementation

**User Story:** As a maintenance coordinator, I want to execute commands on a remote system over SSH, so that I can manage systems without requiring local access.

#### Acceptance Criteria

1. WHEN an `SSHCommandRunner` is instantiated THE SYSTEM SHALL accept host, port, username, and authentication parameters (password or key).
2. WHEN a command is executed THE SYSTEM SHALL open an SSH channel, execute the command, capture output, and close the channel.
3. WHEN `elevated=True` is requested THE SYSTEM SHALL prepend `sudo` to the command executed over SSH.
4. WHEN a working directory is specified THE SYSTEM SHALL prepend `cd <dir> &&` to the command.
5. WHEN environment variables are specified THE SYSTEM SHALL prepend `export VAR=value &&` statements to the command.
6. WHEN a timeout is specified THE SYSTEM SHALL set a channel timeout and handle timeout exceptions.
7. WHEN an environment variable name is not a shell variable name THE SYSTEM SHALL raise `SemanticError` instead of building the command line.

---

### Requirement 10: Aspect Configuration and Composition

**User Story:** As a maintenance coordinator, I want to configure multiple aspects on a command runner, so that I can compose behaviors like logging + retries + timeouts.

#### Acceptance Criteria

1. WHEN aspects are added to a runner THE SYSTEM SHALL store them in registration order.
2. WHEN a command is executed THE SYSTEM SHALL apply `before_execute` for each aspect in order.
3. WHEN a command completes THE SYSTEM SHALL apply `after_execute` for each aspect in reverse order.
4. WHEN an aspect modifies the execution context THE SYSTEM SHALL pass the modified context to subsequent aspects.
5. WHEN an aspect is disabled THE SYSTEM SHALL skip its `before_execute` and `after_execute` methods.

---

### Requirement 11: Dry-Run Mode Across Transports

**User Story:** As a maintenance coordinator, I want dry-run mode to work identically for local and SSH execution, so that I can safely test maintenance workflows without making changes.

#### Acceptance Criteria

1. WHEN a command runner is configured with `dry_run=True` THE SYSTEM SHALL NOT execute any commands.
2. WHEN dry-run mode is active THE SYSTEM SHALL return a synthetic `RunResult` with `exit_code=0`, empty output, and `dry_run=True`.
3. WHEN dry-run mode is active and aspects are configured THE SYSTEM SHALL still invoke aspect `before_execute` and `after_execute` methods to test aspect logic.
4. WHEN dry-run mode is active over SSH THE SYSTEM SHALL NOT open SSH connections or channels.

---

### Requirement 12: Error Classification for SSH Operations

**User Story:** As a maintenance coordinator, I want SSH errors to be classified by type, so that reliability metrics and diagnostics can distinguish between network issues, authentication failures, and command execution failures.

The `SSHCommandRunner` captures errors into `RunResult` (with `exit_code=-1` and the error text in `stderr`) rather than raising typed connection exceptions.  The classification is recorded on `SSHReliabilityMetrics.last_error_type`.

#### Acceptance Criteria

Classification is `ccai.sysman.common.sshrunnersupport.classify_ssh_error` (sysman-common 1.5.0), so both interop SSH backends (`"paramiko"` and `"native"`) classify alike.  It looks the exception classes up in `sys.modules` and imports neither interop nor paramiko.  Order: interop's SSH exceptions, paramiko's, timeouts, other socket errors, then the message text.

1. WHEN an SSH operation fails with interop's `SshAuthenticationError` or paramiko's `AuthenticationException` THE SYSTEM SHALL set `last_error_type=AUTH_ERROR` on the metrics.
2. WHEN an SSH operation fails with interop's `SshHostKeyError` or paramiko's `BadHostKeyException` THE SYSTEM SHALL set `last_error_type=HOST_KEY_ERROR` on the metrics.
3. WHEN an SSH operation fails with interop's `SshChannelOpenError` or paramiko's `ChannelException` THE SYSTEM SHALL set `last_error_type=CHANNEL_ERROR` on the metrics.
4. WHEN an SSH operation fails with interop's `SshError` or a paramiko `SSHException` that is not one of the more-specific types THE SYSTEM SHALL set `last_error_type=NETWORK_ERROR`.
5. WHEN an SSH operation fails with `socket.timeout` or `TimeoutError` THE SYSTEM SHALL set `last_error_type=TIMEOUT_ERROR` and `RunResult.timed_out=True`.
6. WHEN an SSH operation fails with `socket.error` (non-timeout) THE SYSTEM SHALL set `last_error_type=NETWORK_ERROR`.
7. WHEN a command execution fails over SSH with a non-zero exit status (no exception) THE SYSTEM SHALL return a `RunResult` with the actual exit code and update `failure_count` but SHALL NOT set `last_error_type`.
8. WHEN an exception matches none of the library classes (for example because neither interop's exceptions module nor paramiko is loaded) THE SYSTEM SHALL fall back to string-based classification (`"host key"` → `HOST_KEY_ERROR`, `"timed out"`/`"timeout"` → `TIMEOUT_ERROR`, otherwise `UNKNOWN_ERROR`).
9. WHEN an SSH operation fails with interop's `SshTimeout` or paramiko's `PipeTimeout` THE SYSTEM SHALL set `last_error_type=TIMEOUT_ERROR` on the metrics.
10. WHEN an SSH operation fails with a paramiko `SSHException` whose message mentions `known_hosts` or `host key` (a RejectPolicy "not found in known_hosts" rejection, a changed key) THE SYSTEM SHALL set `last_error_type=HOST_KEY_ERROR`, as interop's native backend does with `SshHostKeyError`.

---

### Requirement 13: Stdin Delivery over SSH

**User Story:** As a maintenance coordinator, I want to pipe arbitrary bytes into a remote command's stdin, so that write-through patterns like `sudo tee <file>` work reliably over SSH without shell-quoting hazards.

#### Acceptance Criteria

1. WHEN the caller supplies a non-None `stdin` parameter to `SSHCommandRunner.run` THE SYSTEM SHALL pass it to `SshAgent.run_cmd(..., stdin=<text>)`, which writes it to the exec channel, AND SHALL NOT put the payload, or any encoding of it, on the remote command line (it can hold file contents, keys or passwords, and the target's process list would show it).
2. WHEN the caller supplies `stdin=None` THE SYSTEM SHALL call `run_cmd` without the `stdin` keyword.
3. WHEN `LocalCommandRunner.run` receives `stdin=<text>` THE SYSTEM SHALL pass it as the `input` keyword to `subprocess.run` so the child process receives it on stdin.

---

### Requirement 14: Execution Duration and Transport Labelling

**User Story:** As a maintenance coordinator, I want every `RunResult` to carry the measured execution duration and the transport that produced it, so that reports, metrics, and diagnostics can attribute cost and origin precisely.

#### Acceptance Criteria

1. WHEN a command completes in either runner THE SYSTEM SHALL populate `RunResult.duration_ms` with the wall-clock execution time measured via `time.monotonic()`.
2. WHEN a command is dispatched through `LocalCommandRunner` THE SYSTEM SHALL set `RunResult.transport="local"`.
3. WHEN a command is dispatched through `SSHCommandRunner` THE SYSTEM SHALL set `RunResult.transport="ssh"`.
4. WHEN a command is synthesised in dry-run mode THE SYSTEM SHALL still set the correct `transport` label for the runner that produced it.

---

### Requirement 15: Elevation Mechanics

**User Story:** As a maintenance coordinator, I want elevation to use non-interactive `sudo -n`, so that the maintenance run fails fast if sudo would otherwise prompt for a password.

#### Acceptance Criteria

1. WHEN `elevated=True` is requested on `LocalCommandRunner` THE SYSTEM SHALL prepend `[sudo_path, "-n"]` to the argument vector before invoking `subprocess.run`.
2. WHEN `elevated=True` is requested on `SSHCommandRunner` THE SYSTEM SHALL prepend `sudo_path` and `-n` to the command arguments in the shell line built for `SshAgent.run_cmd`.
3. WHEN `elevated=False` THE SYSTEM SHALL not modify the argument vector.
4. The default `sudo_path` for both runners is `/usr/bin/sudo`; callers may override it via `LocalRunnerConfig.sudo_path` or `SSHRunnerConfig.sudo_path`.

---

### Requirement 16: Optional Runner Capabilities (foundations 1.4.0, W11)

**User Story:** As a consumer of a runner (interop-hyperv, interop-libvirt, interop-vmworkstation, sysman-uefi, sysman-macos), I want each runner to declare the optional features it really delivers, so that I use bytes stdin, raw output, streaming or secret argv elements only where they are honoured.

#### Acceptance Criteria

1. Each runner SHALL expose a `capabilities` property returning `ccai.interfaces.icommandrunner.RunnerCapabilities` with only the flags it delivers: `LocalCommandRunner` declares `private_stdin`, `binary_stdin`, `streaming_output` and `secret_args`; `SSHCommandRunner` declares `private_stdin`, `binary_stdin` and `secret_args` and SHALL NOT declare `streaming_output` (`SshAgent.run_cmd` returns output only after completion).
2. `run()` SHALL keep its existing parameters, order and defaults and add keyword-only `capture_bytes: bool = False` (both runners) and `stream_output: bool = False` (local only). WHEN neither is passed and `stdin` is text or None THE SYSTEM SHALL run the command exactly as before.
3. WHEN `stdin` is `bytes` THE `LocalCommandRunner` SHALL write it unchanged to the child's stdin pipe, AND THE `SSHCommandRunner` SHALL write it as base64 text to the exec channel and run the command as `base64 -d | <cmd>`; the payload and its encoding SHALL NOT appear on any command line.
4. WHEN `capture_bytes=True` THE SYSTEM SHALL set `RunResult.stdout_bytes` to the raw standard output while `stdout` keeps the decoded text (local: same encoding and newline handling as `text=True`, undecodable bytes replaced; SSH: the text SshAgent returns, from whose lossless `surrogateescape` decoding the bytes are recovered). Otherwise `stdout_bytes` SHALL be None.
5. WHEN `stream_output=True` is passed to `LocalCommandRunner` THE SYSTEM SHALL deliver output chunks to `on_output`/`on_error` on the calling thread as they arrive, return the complete output in the result, stop the command at the timeout (timed-out result with the output read so far) and join its reader threads; an exception from a callback SHALL stop the command and propagate. Without it the callbacks SHALL be called once after completion, as before.
6. `SecretArg` argv elements SHALL be passed to the process unchanged and SHALL NOT appear in a command log entry, a logged result or a recorded feature result: `redact_recorded_command` masks them (through `redact_argv`) before the RHEL and shared flag tables. `RunResult.command` keeps the `SecretArg` elements (masked `repr`), as it keeps the raw argv today. `SSHCommandRunner` SHALL send each value base64-encoded on the exec channel ahead of the caller's stdin and reference it as a shell variable, so the command line that SshAgent logs and quotes in errors holds no secret value.
7. A stdin payload SHALL appear in no argv, command line, log record, command log entry, aspect context or error message (`ExecutionContext` carries only `has_stdin`).

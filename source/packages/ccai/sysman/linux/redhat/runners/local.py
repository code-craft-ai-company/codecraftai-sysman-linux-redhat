# ccai.sysman.linux.redhat.runners.local
#
# Command runner that executes commands via a local subprocess.

import codecs
import errno
import io
import locale
import os
import queue
import subprocess
import threading
import time

from dataclasses import dataclass
from typing import TYPE_CHECKING, Callable, Optional, Union

from ccai.interfaces.icommandrunner import RunnerCapabilities

from ccai.sysman.linux.redhat.runners.models import (
    ExecutionContext,
    RunResult,
    SSHReliabilityMetrics,
)

if TYPE_CHECKING:
    from ccai.sysman.linux.redhat.aspects.base import IExecutionAspect


@dataclass
class LocalRunnerConfig:
    """
        Configuration for :class:`LocalCommandRunner`.

        :param dry_run: When True, no subprocess is spawned; a synthetic
                        success result is returned instead.
        :param sudo_path: Path to the sudo binary used for elevation.
    """

    dry_run: bool = False
    sudo_path: str = "/usr/bin/sudo"


# Exit codes a POSIX shell reports for a command it could not start.
_EXIT_COMMAND_NOT_EXECUTABLE = 126
_EXIT_COMMAND_NOT_FOUND = 127

# The optional foundations runner features this runner delivers on every
# platform it runs on (Linux, macOS, Windows): stdin goes through a pipe
# only, bytes stdin / raw stdout capture, streamed output, and SecretArg
# elements are kept out of every record the runner and its aspects make.
LOCAL_RUNNER_CAPABILITIES = RunnerCapabilities(
    private_stdin=True,
    binary_stdin=True,
    streaming_output=True,
    secret_args=True,
)

# Size of one read from a streamed output pipe.
_STREAM_CHUNK_SIZE = 65536

# Error handler used to decode output on the bytes and streaming paths.
# The plain text path decodes exactly as before (``text=True``); these
# paths use the same encoding and newline handling but never fail on
# output that is not valid text, because the raw bytes are the point.
_BYTES_PATH_DECODE_ERRORS = "replace"


def _text_encoding() -> str:
    """
        The encoding :func:`subprocess.run` uses with ``text=True`` when no
        encoding is given (the locale encoding, or UTF-8 in UTF-8 mode).
    """
    rtnval = locale.getpreferredencoding(False)
    return rtnval


def _decode_like_text_mode(data: Optional[bytes]) -> str:
    """
        Decode output bytes the way ``text=True`` does (same encoding,
        universal newlines), replacing undecodable bytes.

        :param data: Raw output bytes, or None.

        :returns: The decoded text ("" for None).
    """
    if data is None:
        return ""
    decoded = data.decode(_text_encoding(), _BYTES_PATH_DECODE_ERRORS)
    rtnval = decoded.replace("\r\n", "\n").replace("\r", "\n")
    return rtnval


def _encode_stdin(stdin: Union[str, bytes, bytearray, None]) -> Optional[bytes]:
    """
        Turn a stdin payload into the bytes written to the child.  Bytes are
        sent unchanged; text is encoded the way ``text=True`` writes it.

        :param stdin: The payload, or None.

        :returns: The bytes to write, or None.
    """
    if stdin is None:
        return None
    if isinstance(stdin, (bytes, bytearray)):
        rtnval = bytes(stdin)
        return rtnval
    if os.linesep != "\n":
        stdin = stdin.replace("\n", os.linesep)
    rtnval = stdin.encode(_text_encoding())
    return rtnval


class LocalCommandRunner:
    """
        :class:`ICommandRunner` implementation that executes commands through
        :func:`subprocess.run` on the local machine.

        Declares every optional foundations runner capability (see
        :attr:`capabilities`): ``stdin`` reaches the child through a pipe
        only; ``stdin`` may be ``bytes`` and ``capture_bytes=True`` fills
        :attr:`RunResult.stdout_bytes`; ``stream_output=True`` delivers
        output chunks to ``on_output``/``on_error`` as they arrive; and
        :class:`ccai.interfaces.icommandrunner.SecretArg` argv elements are
        redacted from the command log (``RunResult.command`` keeps the
        elements, whose ``repr`` is masked).
    """

    def __init__(self, config: Optional[LocalRunnerConfig] = None) -> None:
        """
            :param config: Runner configuration.  If None, defaults are used.
        """
        if config is None:
            config = LocalRunnerConfig()

        self._config: LocalRunnerConfig = config
        self._aspects: list["IExecutionAspect"] = []
        self._metrics: SSHReliabilityMetrics = SSHReliabilityMetrics()
        return

    @property
    def config(self) -> LocalRunnerConfig:
        """
            The active :class:`LocalRunnerConfig`.
        """
        return self._config

    @property
    def capabilities(self) -> RunnerCapabilities:
        """
            The optional foundations runner features this runner delivers;
            read it with :func:`ccai.interfaces.icommandrunner.runner_capabilities`.
        """
        return LOCAL_RUNNER_CAPABILITIES

    @property
    def aspects(self) -> list["IExecutionAspect"]:
        """
            Snapshot of registered aspects in registration order.
        """
        rtnval = list(self._aspects)
        return rtnval

    def add_aspect(self, aspect: "IExecutionAspect") -> None:
        """
            Register an aspect to be applied to subsequent command executions.
        """
        self._aspects.append(aspect)
        return

    def remove_aspect(self, aspect: "IExecutionAspect") -> None:
        """
            Unregister a previously registered aspect.  No error is raised
            when the aspect was not present.
        """
        if aspect in self._aspects:
            self._aspects.remove(aspect)
        return

    def get_metrics(self) -> Optional[SSHReliabilityMetrics]:
        """
            Return the accumulated execution metrics for this runner.

            The ``SSHReliabilityMetrics`` shape is shared with
            :class:`SSHCommandRunner`; for a local runner, the
            ``connection_error_count`` and ``last_error_type`` fields
            remain at their defaults since they describe SSH-specific
            failure modes.  Every other field is populated from
            subprocess executions.
        """
        return self._metrics

    def reset_metrics(self) -> None:
        """
            Reset all execution counters and timing state.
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
            Execute a command locally and return its :class:`RunResult`.

            :param stdin: Payload written to the command's standard input
                          through a pipe, or None.  ``bytes`` are sent
                          unchanged.
            :param capture_bytes: When True, :attr:`RunResult.stdout_bytes`
                                  holds the raw standard output (``stdout``
                                  still holds the decoded text).
            :param stream_output: When True, ``on_output``/``on_error``
                                  receive output chunks as they arrive
                                  instead of one call after completion;
                                  the returned result still holds the
                                  complete output.

            Without ``capture_bytes``/``stream_output`` and with text (or
            no) ``stdin`` the command runs exactly as before, through
            :func:`subprocess.run` with ``text=True``.
        """
        context = ExecutionContext(
            args=list(args),
            elevated=elevated,
            cwd=cwd,
            env=env,
            timeout=timeout,
            transport="local",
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
                transport="local",
                stdout_bytes=b"" if capture_bytes else None,
            )
            final_dry = self._apply_after_aspects(context=context, result=dry_result)
            return final_dry

        invocation_args = list(context.args)
        if context.elevated:
            invocation_args = [self._config.sudo_path, "-n"] + invocation_args

        merged_env: Optional[dict[str, str]] = None
        if context.env is not None:
            merged_env = dict(os.environ)
            merged_env.update(context.env)

        start_monotonic = time.monotonic()
        if stream_output:
            result = self._invoke_streaming(
                args=invocation_args,
                cwd=context.cwd,
                env=merged_env,
                timeout=context.timeout,
                capture_output=capture_output,
                on_output=on_output,
                on_error=on_error,
                stdin=stdin,
                capture_bytes=capture_bytes,
            )
        elif capture_bytes or isinstance(stdin, (bytes, bytearray)):
            result = self._invoke_subprocess_bytes(
                args=invocation_args,
                cwd=context.cwd,
                env=merged_env,
                timeout=context.timeout,
                capture_output=capture_output,
                on_output=on_output,
                on_error=on_error,
                stdin=stdin,
                capture_bytes=capture_bytes,
            )
        else:
            result = self._invoke_subprocess(
                args=invocation_args,
                cwd=context.cwd,
                env=merged_env,
                timeout=context.timeout,
                capture_output=capture_output,
                on_output=on_output,
                on_error=on_error,
                stdin=stdin,
            )
        end_monotonic = time.monotonic()

        result.duration_ms = (end_monotonic - start_monotonic) * 1000.0
        self._update_metrics(result=result)
        final_result = self._apply_after_aspects(context=context, result=result)
        return final_result

    def _update_metrics(self, *, result: RunResult) -> None:
        """
            Update execution metrics with the outcome of a single
            subprocess invocation.  Mirrors the SSH runner's metric
            semantics; the SSH-specific ``connection_error_count`` and
            ``last_error_type`` fields are not touched here.
        """
        if result.exit_code == 0 and not result.timed_out:
            self._metrics.success_count += 1
        else:
            self._metrics.failure_count += 1

        if result.timed_out:
            self._metrics.timeout_count += 1

        if len(result.stderr) > 0 and result.exit_code != 0:
            self._metrics.last_error = result.stderr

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
            Invoke the 'after_execute' phase on all enabled aspects in reverse
            registration order, threading the :class:`RunResult` through each.
        """
        current = result
        for aspect in reversed(self._aspects):
            if aspect.enabled:
                current = aspect.after_execute(context, current)
        return current

    def _invoke_subprocess(
        self,
        *,
        args: list[str],
        cwd: Optional[str],
        env: Optional[dict[str, str]],
        timeout: Optional[float],
        capture_output: bool,
        on_output: Optional[Callable[[str], None]],
        on_error: Optional[Callable[[str], None]],
        stdin: Optional[str] = None,
    ) -> RunResult:
        """
            Invoke :func:`subprocess.run` with the provided parameters and map
            the outcome to a :class:`RunResult`.
        """
        try:
            proc = subprocess.run(
                args,
                cwd=cwd,
                env=env,
                timeout=timeout,
                capture_output=capture_output,
                text=True,
                input=stdin,
            )
        except subprocess.TimeoutExpired as te:
            partial_stdout = te.stdout if te.stdout is not None else ""
            partial_stderr = te.stderr if te.stderr is not None else "Command timed out"
            if isinstance(partial_stdout, bytes):
                partial_stdout = partial_stdout.decode(errors="replace")
            if isinstance(partial_stderr, bytes):
                partial_stderr = partial_stderr.decode(errors="replace")

            timeout_result = RunResult(
                exit_code=-1,
                stdout=partial_stdout,
                stderr=partial_stderr,
                command=list(args),
                timed_out=True,
                transport="local",
            )
            return timeout_result
        except FileNotFoundError as fnf:
            # The program (or the working directory) does not exist.
            # Report it the way a shell does, exit 127, so callers see
            # the same RunResult contract as with the SSH runner.
            missing_result = RunResult(
                exit_code=_EXIT_COMMAND_NOT_FOUND,
                stdout="",
                stderr=str(fnf),
                command=list(args),
                transport="local",
            )
            return missing_result
        except PermissionError as perm:
            # The program exists but cannot be executed: shell exit 126.
            denied_result = RunResult(
                exit_code=_EXIT_COMMAND_NOT_EXECUTABLE,
                stdout="",
                stderr=str(perm),
                command=list(args),
                transport="local",
            )
            return denied_result

        stdout_text = proc.stdout if proc.stdout is not None else ""
        stderr_text = proc.stderr if proc.stderr is not None else ""

        if on_output is not None and len(stdout_text) > 0:
            on_output(stdout_text)
        if on_error is not None and len(stderr_text) > 0:
            on_error(stderr_text)

        subprocess_result = RunResult(
            exit_code=proc.returncode,
            stdout=stdout_text,
            stderr=stderr_text,
            command=list(args),
            transport="local",
        )
        return subprocess_result

    def _invoke_subprocess_bytes(
        self,
        *,
        args: list[str],
        cwd: Optional[str],
        env: Optional[dict[str, str]],
        timeout: Optional[float],
        capture_output: bool,
        on_output: Optional[Callable[[str], None]],
        on_error: Optional[Callable[[str], None]],
        stdin: Union[str, bytes, None],
        capture_bytes: bool,
    ) -> RunResult:
        """
            Invoke :func:`subprocess.run` in binary mode: ``bytes`` stdin is
            sent unchanged and, when ``capture_bytes`` is set, the raw
            standard output is kept on :attr:`RunResult.stdout_bytes`.  The
            text fields are decoded as on the text path.
        """
        stdin_bytes = _encode_stdin(stdin)
        try:
            proc = subprocess.run(
                args,
                cwd=cwd,
                env=env,
                timeout=timeout,
                capture_output=capture_output,
                input=stdin_bytes,
            )
        except subprocess.TimeoutExpired as te:
            partial_raw = te.stdout if te.stdout is not None else b""
            if isinstance(partial_raw, str):
                partial_raw = partial_raw.encode(_text_encoding())
            partial_stderr = "Command timed out"
            if te.stderr is not None:
                partial_stderr = _decode_like_text_mode(te.stderr)

            timeout_result = RunResult(
                exit_code=-1,
                stdout=_decode_like_text_mode(partial_raw),
                stderr=partial_stderr,
                command=list(args),
                timed_out=True,
                transport="local",
                stdout_bytes=partial_raw if capture_bytes else None,
            )
            return timeout_result
        except (FileNotFoundError, PermissionError) as start_error:
            start_result = _start_failure_result(
                error=start_error, args=args, capture_bytes=capture_bytes,
            )
            return start_result

        stdout_raw = proc.stdout if proc.stdout is not None else b""
        stdout_text = _decode_like_text_mode(proc.stdout)
        stderr_text = _decode_like_text_mode(proc.stderr)

        if on_output is not None and len(stdout_text) > 0:
            on_output(stdout_text)
        if on_error is not None and len(stderr_text) > 0:
            on_error(stderr_text)

        subprocess_result = RunResult(
            exit_code=proc.returncode,
            stdout=stdout_text,
            stderr=stderr_text,
            command=list(args),
            transport="local",
            stdout_bytes=stdout_raw if capture_bytes else None,
        )
        return subprocess_result

    def _invoke_streaming(
        self,
        *,
        args: list[str],
        cwd: Optional[str],
        env: Optional[dict[str, str]],
        timeout: Optional[float],
        capture_output: bool,
        on_output: Optional[Callable[[str], None]],
        on_error: Optional[Callable[[str], None]],
        stdin: Union[str, bytes, None],
        capture_bytes: bool,
    ) -> RunResult:
        """
            Run the command with :class:`subprocess.Popen` and one reader
            thread per output pipe, handing each chunk to ``on_output`` /
            ``on_error`` on the calling thread as it arrives.

            The timeout is enforced as on the other paths: when it expires
            the process is killed, the reader (and stdin writer) threads are
            joined, and a ``timed_out`` result with the output read so far is
            returned.  If a callback raises, the process is killed, the
            threads are joined and the exception propagates.
        """
        stdin_bytes = _encode_stdin(stdin)
        stdin_target = subprocess.PIPE if stdin_bytes is not None else None

        try:
            proc = subprocess.Popen(
                args,
                cwd=cwd,
                env=env,
                stdin=stdin_target,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except (FileNotFoundError, PermissionError) as start_error:
            start_result = _start_failure_result(
                error=start_error, args=args, capture_bytes=capture_bytes,
            )
            return start_result

        chunk_queue: "queue.Queue[tuple[str, Optional[bytes]]]" = queue.Queue()
        threads: list[threading.Thread] = [
            threading.Thread(
                target=_pump_output,
                args=(proc.stdout, "stdout", chunk_queue),
                name="ccai-local-runner-stdout",
                daemon=True,
            ),
            threading.Thread(
                target=_pump_output,
                args=(proc.stderr, "stderr", chunk_queue),
                name="ccai-local-runner-stderr",
                daemon=True,
            ),
        ]
        if stdin_bytes is not None:
            threads.append(threading.Thread(
                target=_feed_stdin,
                args=(proc.stdin, stdin_bytes),
                name="ccai-local-runner-stdin",
                daemon=True,
            ))
        for thread in threads:
            thread.start()

        stdout_chunks: list[bytes] = []
        decoders = {
            "stdout": _new_stream_decoder(),
            "stderr": _new_stream_decoder(),
        }
        texts: dict[str, list[str]] = {"stdout": [], "stderr": []}
        callbacks = {"stdout": on_output, "stderr": on_error}

        def _deliver(stream_name: str, chunk: bytes, final: bool) -> None:
            if stream_name == "stdout":
                stdout_chunks.append(chunk)
            text = decoders[stream_name].decode(chunk, final=final)
            texts[stream_name].append(text)
            callback = callbacks[stream_name]
            if callback is not None and len(text) > 0:
                callback(text)
            return

        deadline: Optional[float] = None
        if timeout is not None:
            deadline = time.monotonic() + timeout

        timed_out = False
        open_streams = 2
        try:
            while open_streams > 0:
                wait_for: Optional[float] = None
                if deadline is not None:
                    wait_for = deadline - time.monotonic()
                    if wait_for <= 0:
                        timed_out = True
                        break
                try:
                    stream_name, chunk = chunk_queue.get(timeout=wait_for)
                except queue.Empty:
                    timed_out = True
                    break
                if chunk is None:
                    open_streams -= 1
                    continue
                _deliver(stream_name, chunk, final=False)

            if not timed_out:
                wait_for = None
                if deadline is not None:
                    wait_for = max(deadline - time.monotonic(), 0.0)
                try:
                    proc.wait(timeout=wait_for)
                except subprocess.TimeoutExpired:
                    timed_out = True
        finally:
            # Stop the command if it is still running (timeout, or a
            # callback raised), then join every helper thread.
            if proc.poll() is None:
                proc.kill()
            proc.wait()
            for thread in threads:
                thread.join()

        # Chunks that arrived between the timeout and the end of the pipes.
        while True:
            try:
                stream_name, chunk = chunk_queue.get_nowait()
            except queue.Empty:
                break
            if chunk is not None:
                _deliver(stream_name, chunk, final=False)
        _deliver("stdout", b"", final=True)
        _deliver("stderr", b"", final=True)

        stdout_text = "".join(texts["stdout"]) if capture_output else ""
        stderr_text = "".join(texts["stderr"]) if capture_output else ""
        stdout_raw = b"".join(stdout_chunks) if capture_output else b""

        if timed_out:
            if len(stderr_text) == 0:
                stderr_text = "Command timed out"
            timeout_result = RunResult(
                exit_code=-1,
                stdout=stdout_text,
                stderr=stderr_text,
                command=list(args),
                timed_out=True,
                transport="local",
                stdout_bytes=stdout_raw if capture_bytes else None,
            )
            return timeout_result

        streamed_result = RunResult(
            exit_code=proc.returncode,
            stdout=stdout_text,
            stderr=stderr_text,
            command=list(args),
            transport="local",
            stdout_bytes=stdout_raw if capture_bytes else None,
        )
        return streamed_result


def _start_failure_result(
    *,
    error: OSError,
    args: list[str],
    capture_bytes: bool,
) -> RunResult:
    """
        Map a failure to start the program to the shell exit codes the text
        path reports: 127 when it (or the working directory) does not exist,
        126 when it cannot be executed.
    """
    exit_code = _EXIT_COMMAND_NOT_FOUND
    if isinstance(error, PermissionError):
        exit_code = _EXIT_COMMAND_NOT_EXECUTABLE

    rtnval = RunResult(
        exit_code=exit_code,
        stdout="",
        stderr=str(error),
        command=list(args),
        transport="local",
        stdout_bytes=b"" if capture_bytes else None,
    )
    return rtnval


def _new_stream_decoder() -> io.IncrementalNewlineDecoder:
    """
        An incremental decoder that turns output chunks into text the way
        ``text=True`` does (locale encoding, universal newlines), keeping a
        character or a CR/LF pair that is split across two chunks intact.
    """
    byte_decoder = codecs.getincrementaldecoder(_text_encoding())(
        errors=_BYTES_PATH_DECODE_ERRORS,
    )
    rtnval = io.IncrementalNewlineDecoder(byte_decoder, translate=True)
    return rtnval


def _pump_output(
    pipe: io.BufferedReader,
    stream_name: str,
    chunk_queue: "queue.Queue[tuple[str, Optional[bytes]]]",
) -> None:
    """
        Reader thread body: forward each chunk read from ``pipe`` to
        ``chunk_queue`` and finish with ``(stream_name, None)`` at the end
        of the stream.
    """
    try:
        while True:
            chunk = pipe.read1(_STREAM_CHUNK_SIZE)
            if len(chunk) == 0:
                break
            chunk_queue.put((stream_name, chunk))
    finally:
        pipe.close()
        chunk_queue.put((stream_name, None))
    return


def _feed_stdin(pipe: io.BufferedWriter, payload: bytes) -> None:
    """
        Writer thread body: write the whole stdin payload, then close the
        pipe so the command sees end-of-file.  A command that exits without
        reading all of its input is not an error (as with
        :meth:`subprocess.Popen.communicate`, which also ignores EINVAL,
        what Windows reports for a pipe the child has closed).
    """
    try:
        pipe.write(payload)
        pipe.close()
    except OSError as write_error:
        if not _is_closed_pipe_error(write_error):
            raise
    finally:
        if not pipe.closed:
            try:
                pipe.close()
            except OSError as close_error:
                if not _is_closed_pipe_error(close_error):
                    raise
    return


def _is_closed_pipe_error(error: OSError) -> bool:
    """
        Whether ``error`` only says the child closed its stdin early.
    """
    rtnval = isinstance(error, BrokenPipeError) or error.errno == errno.EINVAL
    return rtnval

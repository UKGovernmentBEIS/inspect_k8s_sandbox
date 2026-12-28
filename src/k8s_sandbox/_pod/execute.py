import base64
import logging
import re
import shlex
import time
from contextlib import contextmanager
from typing import Generator

from inspect_ai.util import ExecResult, OutputLimitExceededError
from inspect_ai.util import SandboxEnvironmentLimits as limits
from kubernetes.stream.ws_client import WSClient  # type: ignore[import-untyped]

from k8s_sandbox._pod.buffer import LimitedBuffer
from k8s_sandbox._pod.error import PodError
from k8s_sandbox._pod.get_returncode import get_returncode
from k8s_sandbox._pod.op import PodOperation
from k8s_sandbox._pod.user import (
    EXEC_USER_URL,
    NO_RUNUSER,
    NO_SETGID,
    NOT_ROOT,
    raise_for_unknown_user,
    run_as,
)

COMPLETED_SENTINEL = "completed-sentinel-value"
COMPLETED_SENTINEL_PATTERN = re.compile(rf"<{COMPLETED_SENTINEL}-(\d+)>")

# 48 KiB encodes to a 64 KiB shell argument. Split on three-byte boundaries
# so only the final chunk can have base64 padding.
_ECHO_CHUNK_BYTES = 48 * 1024

logger = logging.getLogger(__name__)


def _shell_command(user: str | None) -> list[str]:
    """The command to open the interactive shell an exec() runs inside."""
    return run_as(user, ["/bin/sh"])


class ExecuteOperation(PodOperation):
    def exec(
        self,
        cmd: list[str],
        stdin: str | bytes | None,
        cwd: str | None,
        env: dict[str, str],
        user: str | None,
        timeout: int | None,
    ) -> ExecResult[str]:
        shell_script = self._build_shell_script(cmd, stdin, cwd, env, timeout)
        with self._interactive_shell(user) as ws_client:
            # The pod's `timeout` starts once the shell has read the script, so timing
            # from before the write can never come out shorter than the command ran.
            started = time.monotonic()
            # Write the script to the shell's stdin rather than passing it as a command
            # argument (-c) to better support potentially long commands.
            self._write_stdin_chunked(ws_client, shell_script)
            result = self._handle_shell_output(
                ws_client, user, timeout, started=started
            )
        return result

    @contextmanager
    def _interactive_shell(self, user: str | None) -> Generator[WSClient, None, None]:
        # ExecutableNotFoundError from here now only means /bin/sh is missing. A
        # missing `runuser` is exec'd by the shell rather than by the API server,
        # so it surfaces as a 127 on stderr and is handled by
        # _check_for_runuser_error instead.
        yield from self.create_websocket_client_for_exec(
            command=_shell_command(user),
            stderr=True,
            stdin=True,
            stdout=True,
            # Leave stdout and stderr as binary. Has no effect on stdin.
            binary=True,
        )

    def _build_shell_script(
        self,
        command: list[str],
        stdin: str | bytes | None,
        cwd: str | None,
        env: dict[str, str],
        timeout: int | None,
    ) -> str:
        def generate() -> Generator[str, None, None]:
            if cwd is not None:
                yield f"cd {shlex.quote(cwd)} || exit $?\n"
            for key, value in env.items():
                yield f"export {shlex.quote(key)}={shlex.quote(value)}\n"
            if stdin is not None:
                yield from self._pipe_user_input(stdin)
            # The WebSocket stays open; only the user command should see EOF.
            input_redirect = " </dev/null" if stdin is None else ""
            yield (
                f"{self._prefix_timeout(timeout)}{shlex.join(command)}{input_redirect}\n"
            )
            # Store the returncode so that the `echo` below doesn't overwrite it.
            yield "returncode=$?\n"
            # Ensure stdout and stderr are flushed before writing the sentinel value.
            yield "sync\n"
            # Write a sentinel value to stdout to determine when the user command
            # has completed. Also write the returncode as we won't have access to it if
            # we manually close the websocket connection.
            yield f'echo -n "<{COMPLETED_SENTINEL}-$returncode>"\n'
            # Exit the shell. This won't actually close the websocket connection until
            # stdout and stderr (which have been inherited by the user command) are
            # closed. But it will force the echo above to be flushed.
            yield "exit $returncode\n"

        return "".join(generate())

    def _pipe_user_input(self, stdin: str | bytes) -> Generator[str, None, None]:
        # Base64 protects shell metacharacters and preserves binary input.
        data = stdin if isinstance(stdin, bytes) else stdin.encode("utf-8")
        # The pipe supplies EOF even though v4.channel.k8s.io keeps stdin open.
        if len(data) <= _ECHO_CHUNK_BYTES:
            yield f"echo '{base64.b64encode(data).decode('ascii')}' | base64 -d | "
            return

        # A single large echo can run out of memory expanding its argument,
        # leaving a successful command with empty stdin. Feed one decoder with
        # bounded shell arguments, independently of WebSocket frame boundaries.
        yield "{\n"
        for start in range(0, len(data), _ECHO_CHUNK_BYTES):
            chunk = data[start : start + _ECHO_CHUNK_BYTES]
            yield f"echo '{base64.b64encode(chunk).decode('ascii')}'\n"
        yield "} | base64 -d | "

    def _prefix_timeout(self, timeout: int | None) -> str:
        if timeout is None:
            return ""
        # Enforce timeout using `timeout` on the Pod. Simpler than alternative of
        # enforcing this on the client side (requires terminating the remote process).
        # `-k 5s` sends SIGKILL after grace period in case user command doesn't respect
        # SIGTERM.
        return f"timeout -k 5s {timeout}s "

    def _handle_shell_output(
        self,
        ws_client: WSClient,
        user: str | None,
        timeout: int | None,
        *,
        started: float,
    ) -> ExecResult[str]:
        def stream_output() -> tuple[ExecResult[str], bool]:
            stdout = LimitedBuffer(limits.MAX_EXEC_OUTPUT_SIZE)
            stderr = LimitedBuffer(limits.MAX_EXEC_OUTPUT_SIZE)
            returncode: int | None = None
            while ws_client.is_open():
                try:
                    # `timeout=None` means `update` will block
                    # indefinitely until there is data to read.
                    ws_client.update(timeout=None)
                    # Note: `peek_*()` and `read_*()` may call `update(timeout=0)`.
                    if ws_client.peek_stderr():
                        stderr.append(ws_client.read_stderr())
                    # Handle stdout _after_ stderr to guarantee that, if buffered, the
                    # sentinel is actioned before the blocking `ws_client.update(None)`.
                    if ws_client.peek_stdout():
                        frame = ws_client.read_stdout()
                        # Assumption: The sentinel value is written to
                        # stdout in a single frame, not split across frames.
                        filtered, returncode = self._filter_sentinel_and_returncode(
                            frame
                        )
                        stdout.append(filtered)
                        if returncode is not None:
                            ws_client.close()
                    self._verify_output_limit(stdout, stderr)
                except (BrokenPipeError, ConnectionResetError) as e:
                    if returncode is not None:
                        # Sentinel already received — we have the result.
                        # This commonly happens after ws_client.close() when
                        # the next update() hits the closed socket.
                        break
                    raise PodError(
                        "WebSocket connection lost during exec",
                        pod=self._pod.name,
                    ) from e
            saw_completed_sentinel = returncode is not None
            # returncode won't be set if setup commands e.g. `cd` failed.
            if returncode is None:
                returncode = get_returncode(ws_client)
            return (
                ExecResult(
                    success=returncode == 0,
                    returncode=returncode,
                    stdout=str(stdout),
                    stderr=str(stderr),
                ),
                saw_completed_sentinel,
            )

        result, saw_completed_sentinel = stream_output()
        # A command can exit 124 itself (e.g. from its own `timeout`); ours can only
        # have killed it once the time limit has passed.
        if (
            timeout is not None
            and result.returncode == 124
            and time.monotonic() - started >= timeout
        ):
            raise TimeoutError(f"Command timed out after {timeout}s. {result}")
        # The Inspect SandboxEnvironment interface expects us to raise a
        # PermissionError for exit code 126 and stderr containing "permission denied".
        if result.returncode == 126 and "permission denied" in result.stderr.casefold():
            raise PermissionError(f"Permission denied executing command. {result}")
        # Only parse runuser errors if the wrapper failed before it could run the
        # shell script and write our sentinel. If the sentinel was seen, any runuser
        # stderr came from the user-supplied command.
        if result.returncode != 0 and user is not None and not saw_completed_sentinel:
            self._check_for_runuser_error(result.stderr, user)
        return result

    def _check_for_runuser_error(self, stderr: str, user: str) -> None:
        raise_for_unknown_user(stderr, user)
        # The three arms below describe an environment that cannot perform the
        # switch, not a caller asking for something that does not exist. Callers
        # are entitled to handle that: inspect-ai probes with `user="root"` and
        # falls back to the default user when it fails. Preserve the failed
        # ExecResult for that fallback and for direct callers. Rootless probes
        # are expected and can occur for every sample, so keep their diagnostics
        # at DEBUG rather than emitting a warning each time. Unknown users still
        # raise because no fallback makes a name that isn't there work.
        if NOT_ROOT.search(stderr):
            logger.debug(
                "exec(user=%r) failed: the container is not running as root, so "
                "runuser cannot switch users. Docs: %s\n%s",
                user,
                EXEC_USER_URL,
                stderr,
            )
            return
        if NO_SETGID.search(stderr):
            logger.warning(
                "exec(user=%r) failed: runuser needs CAP_SETGID to call "
                "setgroups(2), and the container's capabilities appear to have "
                "been dropped. Docs: %s\n%s",
                user,
                EXEC_USER_URL,
                stderr,
            )
            return
        if NO_RUNUSER.search(stderr):
            logger.warning(
                "exec(user=%r) failed: switching users needs the runuser binary, "
                "which is not installed in this container. Docs: %s\n%s",
                user,
                EXEC_USER_URL,
                stderr,
            )
            return

    def _filter_sentinel_and_returncode(self, frame: bytes) -> tuple[bytes, int | None]:
        # latin-1 maps each byte 1:1 to a codepoint, so it decodes arbitrary binary
        # without raising and re-encodes losslessly. We use it only to locate and strip
        # the ASCII sentinel; the surrounding bytes round-trip unchanged.
        # Assumption: the sentinel is not split across frames.
        decoded = frame.decode("latin-1")
        split_frame = re.split(COMPLETED_SENTINEL_PATTERN, decoded)
        if len(split_frame) == 1:
            return frame, None
        return (split_frame[0] + split_frame[2]).encode("latin-1"), int(split_frame[1])

    def _verify_output_limit(
        self, stdout: LimitedBuffer, stderr: LimitedBuffer
    ) -> None:
        if stdout.truncated or stderr.truncated:
            raise OutputLimitExceededError(
                limit_str=limits.MAX_EXEC_OUTPUT_SIZE_STR,
                truncated_output=str(stdout) + str(stderr),
            )

import logging
import os
import shlex
import shutil
import signal
import subprocess
import time
from contextlib import contextmanager
from typing import Generator
from unittest.mock import MagicMock, patch

import pytest
from inspect_ai.util import ExecResult, SandboxUserUnsupportedError
from kubernetes.stream.ws_client import WSClient  # type: ignore

import k8s_sandbox._pod.op as op_module
from k8s_sandbox._pod.error import PodError
from k8s_sandbox._pod.execute import ExecuteOperation, _shell_command


def _make_ws_client(
    stdout_frames: list[bytes],
    stderr_frames: list[bytes] | None = None,
    error_after_close: Exception | None = None,
) -> WSClient:
    """Create a mock WSClient that delivers frames then optionally raises after close.

    Simulates the real WSClient behavior where, after the sentinel triggers close(),
    the next call to ws_client.update() (called internally by peek_stdout/peek_stderr)
    raises BrokenPipeError or ConnectionResetError because the socket is gone.

    In the real code, peek_stdout()/peek_stderr() call update(timeout=0) internally,
    which can raise these errors. We simulate this by having update() raise after
    close() has been called.
    """
    ws = MagicMock(spec=WSClient)

    stdout_queue = list(stdout_frames)
    stderr_queue = list(stderr_frames or [])
    current_stdout: bytes | None = None
    current_stderr: bytes | None = None
    closed = False

    def close_ws(**kwargs: object) -> None:
        nonlocal closed
        closed = True

    ws.close.side_effect = close_ws

    # After close(), is_open still returns True for one more loop iteration.
    # This is realistic: the while loop checks is_open(), which may briefly still
    # return True before the socket state propagates. The error comes from update().
    is_open_calls_after_close = 0

    def is_open() -> bool:
        nonlocal is_open_calls_after_close
        if closed:
            is_open_calls_after_close += 1
            # Return True once after close so the loop re-enters
            return is_open_calls_after_close <= 1
        return True

    ws.is_open.side_effect = is_open

    def update(timeout: float | None = None) -> None:
        nonlocal current_stdout, current_stderr
        if closed and error_after_close is not None:
            raise error_after_close
        if closed:
            return
        current_stderr = stderr_queue.pop(0) if stderr_queue else None
        current_stdout = stdout_queue.pop(0) if stdout_queue else None

    ws.update.side_effect = update

    def peek_stderr(**kwargs: object) -> bytes:
        return current_stderr or b""

    def read_stderr(**kwargs: object) -> bytes:
        nonlocal current_stderr
        data = current_stderr or b""
        current_stderr = None
        return data

    ws.peek_stderr.side_effect = peek_stderr
    ws.read_stderr.side_effect = read_stderr

    def peek_stdout(**kwargs: object) -> bytes:
        return current_stdout or b""

    def read_stdout(**kwargs: object) -> bytes:
        nonlocal current_stdout
        data = current_stdout or b""
        current_stdout = None
        return data

    ws.peek_stdout.side_effect = peek_stdout
    ws.read_stdout.side_effect = read_stdout

    return ws


class TestBrokenPipeAfterSentinel:
    """Tests for BrokenPipeError/ConnectionResetError after the sentinel is received.

    After the sentinel is processed, ws_client.close() is called. On the next loop
    iteration, update() (called directly or from peek_*) raises BrokenPipeError or
    ConnectionResetError because the underlying socket is closed. Currently these
    propagate uncaught — after the fix, they should be caught and the already-captured
    result should be returned.
    """

    def test_broken_pipe_after_sentinel_with_timeout_raises_timeout_error(self) -> None:
        """Sentinel rc=124 after the time limit: raise TimeoutError."""
        ws = _make_ws_client(
            stdout_frames=[b"output<completed-sentinel-value-124>"],
            error_after_close=BrokenPipeError("socket closed"),
        )

        executor = ExecuteOperation(MagicMock())
        with pytest.raises(TimeoutError):
            executor._handle_shell_output(
                ws, user=None, timeout=30, started=time.monotonic() - 30
            )

    def test_broken_pipe_after_sentinel_without_timeout_returns_result(self) -> None:
        """Sentinel rc=0, no timeout: return ExecResult."""
        ws = _make_ws_client(
            stdout_frames=[b"hello<completed-sentinel-value-0>"],
            error_after_close=BrokenPipeError("socket closed"),
        )

        executor = ExecuteOperation(MagicMock())
        result = executor._handle_shell_output(ws, user=None, timeout=None, started=0.0)
        assert result.returncode == 0
        assert result.stdout == "hello"
        assert result.stderr == ""

    def test_connection_reset_after_sentinel_returns_result(self) -> None:
        """Same as above but with ConnectionResetError."""
        ws = _make_ws_client(
            stdout_frames=[b"hello<completed-sentinel-value-0>"],
            error_after_close=ConnectionResetError("connection reset"),
        )

        executor = ExecuteOperation(MagicMock())
        result = executor._handle_shell_output(ws, user=None, timeout=None, started=0.0)
        assert result.returncode == 0
        assert result.stdout == "hello"
        assert result.stderr == ""


class TestExit124:
    """A 124 is a timeout only once the time limit has passed on the client's clock."""

    @pytest.fixture
    def now(self, monkeypatch: pytest.MonkeyPatch) -> list[float]:
        clock = [0.0]
        monkeypatch.setattr("k8s_sandbox._pod.execute.time.monotonic", lambda: clock[0])
        return clock

    @pytest.mark.parametrize("elapsed", [30.0, 45.0])
    def test_124_at_or_after_the_limit_raises_timeout_error(
        self, now: list[float], elapsed: float
    ) -> None:
        ws = _make_ws_client(stdout_frames=[b"<completed-sentinel-value-124>"])
        now[0] = 100.0 + elapsed

        executor = ExecuteOperation(MagicMock())
        with pytest.raises(TimeoutError, match="Command timed out after 30s"):
            executor._handle_shell_output(ws, user=None, timeout=30, started=100.0)

    @pytest.mark.parametrize("elapsed", [0.0, 29.99])
    def test_124_before_the_limit_is_returned(
        self, now: list[float], elapsed: float
    ) -> None:
        ws = _make_ws_client(stdout_frames=[b"out<completed-sentinel-value-124>"])
        now[0] = 100.0 + elapsed

        executor = ExecuteOperation(MagicMock())
        result = executor._handle_shell_output(ws, user=None, timeout=30, started=100.0)

        assert result.returncode == 124
        assert not result.success
        assert result.stdout == "out"

    def test_124_without_a_timeout_is_returned(self, now: list[float]) -> None:
        ws = _make_ws_client(stdout_frames=[b"<completed-sentinel-value-124>"])
        now[0] = 1000.0

        executor = ExecuteOperation(MagicMock())
        result = executor._handle_shell_output(ws, user=None, timeout=None, started=0.0)

        assert result.returncode == 124


class TestBrokenPipeWithoutSentinel:
    """Tests for BrokenPipeError before the sentinel is received."""

    def _make_dead_ws(
        self,
        error: Exception,
    ) -> MagicMock:
        ws = MagicMock(spec=WSClient)
        ws.is_open.return_value = True
        ws.update.side_effect = error
        return ws

    def test_broken_pipe_without_sentinel_raises(self) -> None:
        """BrokenPipe before sentinel → PodError."""
        ws = self._make_dead_ws(BrokenPipeError("socket closed"))

        executor = ExecuteOperation(MagicMock())
        with pytest.raises(PodError, match="WebSocket connection lost"):
            executor._handle_shell_output(ws, user=None, timeout=None, started=0.0)


class TestNonUtf8Output:
    """A command emitting non-UTF-8 bytes must not abort exec()."""

    def test_binary_byte_with_sentinel_in_same_frame(self) -> None:
        ws = _make_ws_client(
            stdout_frames=[b"before \xbb after<completed-sentinel-value-0>"],
        )

        executor = ExecuteOperation(MagicMock())
        result = executor._handle_shell_output(ws, user=None, timeout=None, started=0.0)

        assert result.returncode == 0
        assert result.stdout == "before \ufffd after"

    def test_binary_byte_on_stderr(self) -> None:
        ws = _make_ws_client(
            stdout_frames=[b"<completed-sentinel-value-0>"],
            stderr_frames=[b"warn \xbb done\n"],
        )

        executor = ExecuteOperation(MagicMock())
        result = executor._handle_shell_output(ws, user=None, timeout=None, started=0.0)

        assert result.returncode == 0
        assert result.stderr == "warn \ufffd done\n"

    def test_binary_byte_in_earlier_frame_than_sentinel(self) -> None:
        ws = _make_ws_client(
            stdout_frames=[b"raw \xbb bytes", b"more<completed-sentinel-value-0>"],
        )

        executor = ExecuteOperation(MagicMock())
        result = executor._handle_shell_output(ws, user=None, timeout=None, started=0.0)

        assert result.returncode == 0
        assert result.stdout == "raw \ufffd bytesmore"


class TestRunuserErrors:
    def test_user_command_runuser_error_with_sentinel_returns_result(self) -> None:
        ws = _make_ws_client(
            stdout_frames=[b"<completed-sentinel-value-1>"],
            stderr_frames=[b"runuser: user foo does not exist\n"],
        )

        executor = ExecuteOperation(MagicMock())
        result = executor._handle_shell_output(
            ws, user="nobody", timeout=None, started=0.0
        )

        assert result.returncode == 1
        assert result.stderr == "runuser: user foo does not exist\n"

    def test_wrapper_runuser_error_without_sentinel_raises(self) -> None:
        ws = MagicMock(spec=WSClient)
        current_stderr: bytes | None = None

        ws.is_open.side_effect = [True, False]
        ws.close.return_value = None

        def update(timeout: float | None = None) -> None:
            nonlocal current_stderr
            current_stderr = b"runuser: user foo does not exist\n"

        def peek_stderr(**kwargs: object) -> bytes:
            return current_stderr or b""

        def read_stderr(**kwargs: object) -> bytes:
            nonlocal current_stderr
            data = current_stderr or b""
            current_stderr = None
            return data

        ws.update.side_effect = update
        ws.peek_stderr.side_effect = peek_stderr
        ws.read_stderr.side_effect = read_stderr
        ws.peek_stdout.return_value = b""

        with patch("k8s_sandbox._pod.execute.get_returncode", return_value=1):
            executor = ExecuteOperation(MagicMock())
            with pytest.raises(SandboxUserUnsupportedError, match="does not exist"):
                executor._handle_shell_output(ws, user="foo", timeout=None, started=0.0)

    def test_non_runuser_error_without_sentinel_returns_result(self) -> None:
        ws = MagicMock(spec=WSClient)
        ws.is_open.return_value = False

        executor = ExecuteOperation(MagicMock())
        with patch("k8s_sandbox._pod.execute.get_returncode", return_value=1):
            result = executor._handle_shell_output(
                ws, user="foo", timeout=None, started=0.0
            )

        assert result.returncode == 1


class TestConnectionResetWithoutSentinel:
    def test_connection_reset_without_sentinel_raises(self) -> None:
        """ConnectionReset before sentinel → PodError."""
        ws = MagicMock(spec=WSClient)
        ws.is_open.return_value = True
        ws.update.side_effect = ConnectionResetError("connection reset")

        executor = ExecuteOperation(MagicMock())
        with pytest.raises(PodError, match="WebSocket connection lost"):
            executor._handle_shell_output(ws, user=None, timeout=None, started=0.0)


class TestExecChunksStdin:
    def test_exec_writes_shell_script_in_chunks(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Tiny chunk size (patched in op.py, where _write_stdin_chunked reads it)
        # plus stubbed shell creation + output handling, so only the write path runs.
        monkeypatch.setattr(op_module, "_STDIN_CHUNK_SIZE", 16)
        ws = MagicMock(spec=WSClient)

        @contextmanager
        def fake_interactive_shell(
            user: str | None,
        ) -> Generator[MagicMock, None, None]:
            yield ws

        op = ExecuteOperation(MagicMock())
        monkeypatch.setattr(op, "_interactive_shell", fake_interactive_shell)
        sentinel = ExecResult(success=True, returncode=0, stdout="", stderr="")
        monkeypatch.setattr(op, "_handle_shell_output", lambda *a, **k: sentinel)

        # The assembled script (base64 input + pipeline) is several hundred bytes,
        # well above the 16-byte chunk size, so it splits into many frames.
        result = op.exec(
            ["cat"], stdin=b"x" * 100, cwd=None, env={}, user=None, timeout=None
        )

        expected_script = op._build_shell_script(["cat"], b"x" * 100, None, {}, None)
        written = "".join(call.args[0] for call in ws.write_stdin.call_args_list)
        assert written == expected_script
        assert ws.write_stdin.call_count > 1
        assert all(len(c.args[0]) <= 16 for c in ws.write_stdin.call_args_list)
        assert result is sentinel


class TestShellCommand:
    """`runuser` is only reached for when the container is not already that user."""

    def test_no_user_opens_a_plain_shell(self) -> None:
        assert _shell_command(None) == ["/bin/sh"]

    def test_user_falls_back_to_runuser(self) -> None:
        command = _shell_command("agent")

        assert command[:2] == ["/bin/sh", "-c"]
        assert "exec runuser -u agent -- /bin/sh" in command[2]

    def test_user_skips_runuser_when_already_that_user(self) -> None:
        """A no-op switch still needs CAP_SETGID, so avoid runuser when we can."""
        script = _shell_command("agent")[2]

        assert '[ "$(id -un 2>/dev/null)" = agent ]' in script
        assert "then exec /bin/sh; fi" in script

    def test_a_name_is_compared_against_the_name_and_a_uid_against_the_uid(
        self,
    ) -> None:
        """Cross-comparing would match an account *named* "0" against uid 0."""
        by_name = _shell_command("agent")[2]
        by_uid = _shell_command("1000")[2]

        assert "id -un" in by_name and "id -u " not in by_name
        assert '[ "$(id -u 2>/dev/null)" = 1000 ]' in by_uid
        assert "id -un" not in by_uid

    def test_an_empty_user_is_left_to_runuser(self) -> None:
        """It matches nothing, and an empty `id` output must not look equal."""
        assert _shell_command("") == ["runuser", "-u", "", "--", "/bin/sh"]

    @pytest.mark.parametrize("user", ["a b", "a;rm -rf /", "$(whoami)", "'"])
    def test_user_is_quoted(self, user: str) -> None:
        """The user reaches two more shell words than it used to; quote all three."""
        script = _shell_command(user)[2]

        assert script.count(shlex.quote(user)) == 2
        assert user not in script.replace(shlex.quote(user), "")


class TestRunuserErrorMessages:
    def test_an_unknown_user_raises_user_unsupported(self) -> None:
        """The one case no fallback can rescue: the name isn't there."""
        executor = ExecuteOperation(MagicMock())

        with pytest.raises(SandboxUserUnsupportedError, match="'agent' does not exist"):
            executor._check_for_runuser_error(
                "runuser: user agent does not exist", "agent"
            )

    @pytest.mark.parametrize(
        "stderr",
        [
            "runuser: may not be used by non-root users",
            "runuser: cannot set groups: Operation not permitted",
            "/bin/sh: 1: exec: runuser: not found",
        ],
    )
    def test_environment_failures_return_to_the_caller(self, stderr: str) -> None:
        """inspect-ai probes with user="root" and falls back when it fails.

        All three describe an environment that cannot switch users, rather than a
        caller naming something that does not exist. Preserve the failed-result
        contract so callers can fall back to the container's default user.
        """
        executor = ExecuteOperation(MagicMock())

        executor._check_for_runuser_error(stderr, "agent")  # does not raise

    @pytest.mark.parametrize(
        "stderr",
        [
            "ls: /nope: No such file",
            "newgrp: cannot set groups: Operation not permitted",
            "su: cannot set groups: Operation not permitted",
        ],
    )
    def test_unrelated_stderr_is_not_claimed_as_a_runuser_error(
        self, stderr: str
    ) -> None:
        executor = ExecuteOperation(MagicMock())

        executor._check_for_runuser_error(stderr, "agent")  # does not raise


class TestRootlessProbeLogging:
    @pytest.mark.parametrize("user", ["root", "0", "agent"])
    @pytest.mark.parametrize(
        "stderr",
        [
            "runuser: may not be used by non-root users",
            "RUNUSER: MAY NOT BE USED BY NON-ROOT USERS",
        ],
    )
    def test_repeated_rootless_probes_keep_failed_results_without_warnings(
        self, user: str, stderr: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        logger_name = "k8s_sandbox._pod.execute"
        caplog.set_level(logging.DEBUG, logger=logger_name)
        results = []

        for _ in range(3):
            # Each sample creates a fresh operation. The wrapper fails before
            # emitting a completion sentinel, so its actual stderr is inspected.
            ws = MagicMock(spec=WSClient)
            ws.is_open.side_effect = [True, False]
            ws.peek_stderr.return_value = stderr.encode()
            ws.read_stderr.return_value = stderr.encode()
            ws.peek_stdout.return_value = b""
            executor = ExecuteOperation(MagicMock())
            with patch("k8s_sandbox._pod.execute.get_returncode", return_value=1):
                results.append(
                    executor._handle_shell_output(
                        ws, user=user, timeout=None, started=0.0
                    )
                )

        assert all(not result.success and result.returncode == 1 for result in results)
        assert all(
            result.stderr == stderr and result.stdout == "" for result in results
        )
        records = [record for record in caplog.records if record.name == logger_name]
        assert len(records) == 3
        assert all(record.levelno == logging.DEBUG for record in records)
        assert all(stderr in record.getMessage() for record in records)
        assert all(repr(user) in record.getMessage() for record in records)

    @pytest.mark.parametrize(
        "stderr",
        [
            "runuser: cannot set groups: Operation not permitted",
            "/bin/sh: 1: exec: runuser: not found",
        ],
    )
    def test_other_environment_diagnostics_still_warn(
        self, stderr: str, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING, logger="k8s_sandbox._pod.execute")
        executor = ExecuteOperation(MagicMock())

        executor._check_for_runuser_error(stderr, "root")

        assert len(caplog.records) == 1
        assert caplog.records[0].levelno == logging.WARNING
        assert stderr in caplog.records[0].getMessage()

    def test_user_command_stderr_is_not_reclassified(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        stderr = "runuser: may not be used by non-root users"
        caplog.set_level(logging.DEBUG, logger="k8s_sandbox._pod.execute")
        ws = _make_ws_client(
            stdout_frames=[b"<completed-sentinel-value-1>"],
            stderr_frames=[stderr.encode()],
        )
        executor = ExecuteOperation(MagicMock())

        result = executor._handle_shell_output(
            ws, user="root", timeout=None, started=0.0
        )

        assert not result.success
        assert result.returncode == 1
        assert result.stderr == stderr
        assert not [r for r in caplog.records if r.name == "k8s_sandbox._pod.execute"]


class TestCommandStdin:
    def test_large_input_keeps_shell_lines_bounded(self) -> None:
        executor = ExecuteOperation(MagicMock())

        script = executor._build_shell_script(
            ["cat"], b"x" * 256 * 1024, None, {}, None
        )

        # Catch a single oversized echo even on hosts with ample memory.
        assert max(map(len, script.splitlines())) < 128 * 1024

    @pytest.mark.skipif(os.name != "posix", reason="Requires a POSIX shell")
    def test_large_binary_input_round_trips(self) -> None:
        # Use a 257-byte pattern so adjacent chunks differ and the last needs padding.
        data = (bytes(range(256)) + b"\x00") * 1024
        executor = ExecuteOperation(MagicMock())
        script = "".join(executor._pipe_user_input(data)) + "cat\n"

        result = subprocess.run(
            ["/bin/sh"],
            input=script.encode(),
            capture_output=True,
            timeout=10,
            check=True,
        )

        assert result.stdout == data
        assert result.stderr == b""

    @pytest.mark.parametrize("timeout", [None, 30])
    @pytest.mark.parametrize("stdin", [None, "", b"", "hello"])
    def test_only_missing_input_is_redirected(
        self, stdin: str | bytes | None, timeout: int | None
    ) -> None:
        executor = ExecuteOperation(MagicMock())

        script = executor._build_shell_script(["cat"], stdin, None, {}, timeout)

        assert ("</dev/null" in script) == (stdin is None)
        assert ("base64 -d | " in script) == (stdin is not None)
        if timeout is not None:
            assert "timeout -k 5s 30s cat" in script

    @pytest.mark.skipif(os.name != "posix", reason="Requires a POSIX shell")
    @pytest.mark.parametrize(
        ("command", "stdin", "expected", "returncode"),
        [
            (["cat"], None, b"", 0),
            (["/bin/sh"], None, b"", 0),
            (["/bin/sh", "-c", "read value"], None, b"", 1),
            (["cat"], "", b"", 0),
            (["cat"], b"", b"", 0),
            (["cat"], "hello 'world'\n\u03bb", "hello 'world'\n\u03bb".encode(), 0),
            (["cat"], b"\x00\xff\n", b"\x00\xff\n", 0),
        ],
    )
    def test_commands_finish_while_transport_stdin_remains_open(
        self,
        command: list[str],
        stdin: str | bytes | None,
        expected: bytes,
        returncode: int,
    ) -> None:
        bash = shutil.which("bash")
        if bash is None:
            pytest.skip("Bash is needed for the generated script's echo -n protocol")
        executor = ExecuteOperation(MagicMock())
        script = executor._build_shell_script(command, stdin, None, {}, None)

        # Keep the parent pipe open, as with the v4 Kubernetes exec WebSocket.
        # The generated script, not closing the transport, must supply EOF.
        with subprocess.Popen(
            [bash, "--noprofile", "--norc", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            start_new_session=True,
        ) as process:
            try:
                process.wait(timeout=10)
                assert process.stdout is not None
                assert process.stderr is not None
                stdout = process.stdout.read()
                stderr = process.stderr.read()
            finally:
                if process.poll() is None:
                    os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=5)

        assert process.returncode == returncode
        assert stdout == expected + f"<completed-sentinel-value-{returncode}>".encode()
        assert stderr == b""

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import websocket
from inspect_ai.util import ExecResult, OutputLimitExceededError
from kubernetes.client.exceptions import ApiException
from tenacity import wait_none

from k8s_sandbox import _sandbox_environment
from k8s_sandbox._pod.error import (
    ContainerRestartedError,
    ExecutableNotFoundError,
    GetReturncodeError,
    PodError,
    PodReplacedError,
)
from k8s_sandbox._sandbox_environment import (
    K8sError,
    K8sSandboxEnvironment,
)
from test.k8s_sandbox.pod.test_check_for_pod_restart import (
    _k8s_pod,
    _make_pod,
    _restarted,
)


@pytest.fixture(autouse=True)
def _no_retry_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """Disable tenacity's exponential backoff in tests."""
    original = _sandbox_environment._retry

    def _fast_retry():
        r = original()
        r.wait = wait_none()
        return r

    monkeypatch.setattr(_sandbox_environment, "_retry", _fast_retry)


def _make_sandbox() -> tuple[K8sSandboxEnvironment, MagicMock]:
    """Create a K8sSandboxEnvironment with mocked internals.

    Returns the sandbox and the mock pod (MagicMock) so callers can assign
    specific AsyncMock methods without mypy method-assign errors.
    """
    sandbox = object.__new__(K8sSandboxEnvironment)
    mock_pod = MagicMock()
    sandbox._pod = mock_pod
    mock_pod.info = MagicMock()
    mock_pod.info.name = "test-pod"
    sandbox._config = MagicMock()
    sandbox._config.default_user = None
    sandbox.release = MagicMock()
    sandbox.release.task_name = "test-task"
    mock_pod.check_for_pod_restart = AsyncMock()
    return sandbox, mock_pod


def _make_sandbox_with_mock_pod() -> tuple[K8sSandboxEnvironment, AsyncMock]:
    """Create a K8sSandboxEnvironment with a mocked _pod.exec."""
    sandbox, mock_pod = _make_sandbox()
    mock_exec = AsyncMock()
    mock_pod.exec = mock_exec
    return sandbox, mock_exec


def _make_sandbox_with_mock_read() -> tuple[K8sSandboxEnvironment, AsyncMock]:
    """Create a K8sSandboxEnvironment with a mocked _pod.read_file."""
    sandbox, mock_pod = _make_sandbox()
    mock_read = AsyncMock()
    mock_pod.read_file = mock_read
    return sandbox, mock_read


def _make_sandbox_with_mock_write() -> tuple[K8sSandboxEnvironment, AsyncMock]:
    """Create a K8sSandboxEnvironment with a mocked _pod.write_file."""
    sandbox, mock_pod = _make_sandbox()
    mock_write = AsyncMock()
    mock_pod.write_file = mock_write
    return sandbox, mock_write


def _success_result() -> ExecResult[str]:
    return ExecResult(success=True, returncode=0, stdout="ok", stderr="")


class TestExecRetryTransient:
    """Transient errors should be retried up to 5 times."""

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                ApiException(status=503, reason="Service Unavailable"),
                id="ApiException",
            ),
            pytest.param(
                websocket.WebSocketConnectionClosedException("gone"),
                id="WebSocketException",
            ),
            pytest.param(
                ConnectionError("connection refused"),
                id="ConnectionError",
            ),
            pytest.param(
                OSError("socket error"),
                id="OSError",
            ),
            pytest.param(
                PodError("WebSocket connection lost", pod="test-pod"),
                id="PodError",
            ),
            pytest.param(
                GetReturncodeError("no return code"),
                id="GetReturncodeError",
            ),
        ],
    )
    async def test_transient_error_is_retried(self, error: Exception) -> None:
        sandbox, mock_exec = _make_sandbox_with_mock_pod()
        mock_exec.side_effect = [error, _success_result()]

        result = await sandbox.exec(["echo", "hello"])

        assert result.success
        assert result.stdout == "ok"
        assert mock_exec.call_count == 2

    async def test_transient_error_retried_multiple_times(self) -> None:
        sandbox, mock_exec = _make_sandbox_with_mock_pod()
        mock_exec.side_effect = [
            ApiException(status=503, reason="Service Unavailable"),
            ApiException(status=503, reason="Service Unavailable"),
            _success_result(),
        ]

        result = await sandbox.exec(["echo", "hello"])

        assert result.success
        assert mock_exec.call_count == 3


class TestExecRetryPermanent:
    """Permanent errors should NOT be retried."""

    @pytest.mark.parametrize(
        "error, expected_exception",
        [
            pytest.param(
                ExecutableNotFoundError("/bin/sh not found"),
                K8sError,
                id="ExecutableNotFoundError",
            ),
            pytest.param(
                RuntimeError("Pod UID mismatch"),
                K8sError,
                id="RuntimeError",
            ),
            pytest.param(
                PermissionError("permission denied"),
                PermissionError,
                id="PermissionError",
            ),
        ],
    )
    async def test_permanent_error_is_not_retried(
        self, error: Exception, expected_exception: type[Exception]
    ) -> None:
        sandbox, mock_exec = _make_sandbox_with_mock_pod()
        mock_exec.side_effect = error

        with pytest.raises(expected_exception):
            await sandbox.exec(["echo", "hello"])

        assert mock_exec.call_count == 1


class TestExecRetryExpectedExceptions:
    """Expected exceptions should pass through without retry."""

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(TimeoutError("timed out"), id="TimeoutError"),
            pytest.param(
                UnicodeDecodeError("utf-8", b"\xff", 0, 1, "invalid start byte"),
                id="UnicodeDecodeError",
            ),
            pytest.param(
                OutputLimitExceededError(limit_str="10MB", truncated_output="..."),
                id="OutputLimitExceededError",
            ),
        ],
    )
    async def test_expected_exception_passes_through(self, error: Exception) -> None:
        sandbox, mock_exec = _make_sandbox_with_mock_pod()
        mock_exec.side_effect = error

        with pytest.raises(type(error)):
            await sandbox.exec(["echo", "hello"])

        assert mock_exec.call_count == 1


class TestExecRetryExhausted:
    """After 5 failed attempts, the error should propagate."""

    async def test_retries_exhausted_raises_k8s_error(self) -> None:
        sandbox, mock_exec = _make_sandbox_with_mock_pod()
        mock_exec.side_effect = ApiException(status=503, reason="Service Unavailable")

        with pytest.raises(K8sError):
            await sandbox.exec(["echo", "hello"])

        assert mock_exec.call_count == 5


_UNREADABLE = ApiException(status=503, reason="Service Unavailable")


def _make_sandbox_sending(
    operation: str, *, resent: bool = True, behavior: str = "raise"
) -> tuple[K8sSandboxEnvironment, MagicMock, AsyncMock]:
    """A sandbox whose ``operation`` succeeds, after one failure if ``resent``."""
    sandbox, mock_pod = _make_sandbox()
    mock_pod.info.restarted_container_behavior = behavior
    failures = [ConnectionError("cut")] if resent else []
    sent = AsyncMock(side_effect=[*failures, _success_result()])
    setattr(mock_pod, operation, sent)
    return sandbox, mock_pod, sent


class TestRestartCheckAfterResend:
    """In "raise" mode an operation sent again is not answered from a new container."""

    @pytest.mark.parametrize("answer", [_success_result(), FileNotFoundError("/f")])
    @pytest.mark.parametrize(
        ("operation", "args", "checks_before_resend"),
        [
            # exec() checks in Pod.exec, which is replaced here.
            pytest.param("exec", (["echo", "hello"],), 0, id="exec"),
            pytest.param("read_file", ("/f",), 1, id="read_file"),
            pytest.param("write_file", ("/f", "x"), 1, id="write_file"),
        ],
    )
    async def test_an_answer_from_a_restarted_container_raises_the_restart(
        self,
        operation: str,
        args: tuple[object, ...],
        checks_before_resend: int,
        answer: object,
    ) -> None:
        """Kubernetes may show a restart only after the check that precedes a resend."""
        sandbox, mock_pod, sent = _make_sandbox_sending(operation)
        sent.side_effect = [ConnectionError("cut"), answer]
        mock_pod.check_for_pod_restart.side_effect = [
            *[None] * checks_before_resend,
            _restarted(137),
        ]

        with pytest.raises(K8sError) as error:
            await getattr(sandbox, operation)(*args)

        assert isinstance(error.value.__cause__, ContainerRestartedError)
        assert sent.call_count == 2

    async def test_the_last_attempts_error_does_not_hide_a_restart(self) -> None:
        sandbox, mock_pod, sent = _make_sandbox_sending("read_file")
        sent.side_effect = PodError("unrecognised error reading file")
        mock_pod.check_for_pod_restart.side_effect = [*[None] * 4, _restarted(137)]

        with pytest.raises(K8sError) as error:
            await sandbox.read_file("/f")

        assert isinstance(error.value.__cause__, ContainerRestartedError)
        assert sent.call_count == 5

    async def test_a_failed_pod_read_does_not_send_it_a_third_time(self) -> None:
        sandbox, mock_pod, sent = _make_sandbox_sending("exec")
        mock_pod.check_for_pod_restart.side_effect = [_UNREADABLE, None]

        await sandbox.exec(["echo", "hello"])

        assert sent.call_count == 2
        assert mock_pod.check_for_pod_restart.await_count == 2

    @pytest.mark.parametrize(
        ("behavior", "resent"),
        [
            # Every operation would read its pod once more.
            pytest.param("raise", False, id="sent-once"),
            # "warn" mode adopts a restarted container at the next operation.
            pytest.param("warn", True, id="warn-mode"),
        ],
    )
    async def test_no_other_operation_reads_its_pod_at_its_end(
        self, behavior: str, resent: bool
    ) -> None:
        sandbox, mock_pod, _ = _make_sandbox_sending(
            "exec", resent=resent, behavior=behavior
        )

        await sandbox.exec(["echo", "hello"])

        mock_pod.check_for_pod_restart.assert_not_awaited()

    async def test_a_pod_that_cannot_be_read_is_checked_before_the_next_file_operation(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        sandbox, mock_pod, sent = _make_sandbox_sending("exec")
        mock_pod.write_file = AsyncMock()
        mock_pod.check_for_pod_restart.side_effect = [*[_UNREADABLE] * 5, None]

        with caplog.at_level("WARNING"):
            result = await sandbox.exec(["echo", "hello"])

        assert result.success
        assert sent.call_count == 2
        assert "keeping the operation's outcome" in caplog.text
        await sandbox.write_file("/f", "x")
        assert mock_pod.check_for_pod_restart.await_count == 6
        await sandbox.write_file("/f", "x")
        assert mock_pod.check_for_pod_restart.await_count == 6


async def test_a_check_that_began_before_another_was_owed_does_not_settle_it() -> None:
    sandbox, mock_pod, _ = _make_sandbox_sending("read_file")
    mock_pod.write_file = AsyncMock()
    reading, answer = asyncio.Event(), asyncio.Event()

    async def slow_check() -> None:
        reading.set()
        await answer.wait()

    mock_pod.check_for_pod_restart.side_effect = slow_check
    read = asyncio.create_task(sandbox.read_file("/tmp/f"))
    await reading.wait()
    mock_pod.check_for_pod_restart.side_effect = _UNREADABLE
    mock_pod.exec = AsyncMock(side_effect=[ConnectionError("cut"), _success_result()])
    await sandbox.exec(["echo", "hello"])
    mock_pod.check_for_pod_restart.side_effect = None
    answer.set()
    await read
    mock_pod.check_for_pod_restart.reset_mock()

    await sandbox.write_file("/tmp/f", "x")

    assert mock_pod.check_for_pod_restart.await_count == 1


# -- read_file retry tests --


def _read_file_side_effect(error: Exception, content: bytes = b"file-content"):
    """Return a side_effect that fails once then writes content to dst."""
    calls = 0

    async def impl(src: Path, dst, user=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            raise error
        dst.write(content)

    return impl


class TestReadFileRetryTransient:
    """Transient errors during read_file should be retried."""

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                ApiException(status=503, reason="Service Unavailable"),
                id="ApiException",
            ),
            pytest.param(
                websocket.WebSocketConnectionClosedException("gone"),
                id="WebSocketException",
            ),
            pytest.param(
                ConnectionError("connection refused"),
                id="ConnectionError",
            ),
            pytest.param(
                PodError("WebSocket connection lost", pod="test-pod"),
                id="PodError",
            ),
        ],
    )
    async def test_transient_error_is_retried(self, error: Exception) -> None:
        sandbox, mock_read = _make_sandbox_with_mock_read()
        mock_read.side_effect = _read_file_side_effect(error)

        contents = await sandbox.read_file("/tmp/test.txt")

        assert contents == "file-content"
        assert mock_read.call_count == 2


class TestReadFileRetryPermanent:
    """Permanent errors during read_file should NOT be retried."""

    async def test_permission_error_not_retried(self) -> None:
        sandbox, mock_read = _make_sandbox_with_mock_read()
        mock_read.side_effect = PermissionError("permission denied")

        with pytest.raises(PermissionError):
            await sandbox.read_file("/tmp/test.txt")

        assert mock_read.call_count == 1

    async def test_file_not_found_not_retried(self) -> None:
        sandbox, mock_read = _make_sandbox_with_mock_read()
        mock_read.side_effect = FileNotFoundError("no such file")

        with pytest.raises(FileNotFoundError):
            await sandbox.read_file("/tmp/test.txt")

        assert mock_read.call_count == 1


class TestReadFileRetryExhausted:
    """After 5 failed attempts, read_file should propagate the error."""

    async def test_retries_exhausted_raises_k8s_error(self) -> None:
        sandbox, mock_read = _make_sandbox_with_mock_read()
        mock_read.side_effect = ApiException(status=503, reason="Service Unavailable")

        with pytest.raises(K8sError):
            await sandbox.read_file("/tmp/test.txt")

        assert mock_read.call_count == 5


# -- write_file retry tests --


class TestWriteFileRetryTransient:
    """Transient errors during write_file should be retried."""

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(
                ApiException(status=503, reason="Service Unavailable"),
                id="ApiException",
            ),
            pytest.param(
                websocket.WebSocketConnectionClosedException("gone"),
                id="WebSocketException",
            ),
            pytest.param(
                ConnectionError("connection refused"),
                id="ConnectionError",
            ),
            pytest.param(
                PodError("WebSocket connection lost", pod="test-pod"),
                id="PodError",
            ),
        ],
    )
    async def test_transient_error_is_retried(self, error: Exception) -> None:
        sandbox, mock_write = _make_sandbox_with_mock_write()
        mock_write.side_effect = [error, None]

        await sandbox.write_file("/tmp/test.txt", "hello")

        assert mock_write.call_count == 2


class TestWriteFileRetryPermanent:
    """Permanent errors during write_file should NOT be retried."""

    async def test_permission_error_not_retried(self) -> None:
        sandbox, mock_write = _make_sandbox_with_mock_write()
        mock_write.side_effect = PermissionError("permission denied")

        with pytest.raises(PermissionError):
            await sandbox.write_file("/tmp/test.txt", "hello")

        assert mock_write.call_count == 1

    async def test_is_a_directory_not_retried(self) -> None:
        sandbox, mock_write = _make_sandbox_with_mock_write()
        mock_write.side_effect = IsADirectoryError("is a directory")

        with pytest.raises(IsADirectoryError):
            await sandbox.write_file("/tmp/test.txt", "hello")

        assert mock_write.call_count == 1


class TestWriteFileRetryExhausted:
    """After 5 failed attempts, write_file should propagate the error."""

    async def test_retries_exhausted_raises_k8s_error(self) -> None:
        sandbox, mock_write = _make_sandbox_with_mock_write()
        mock_write.side_effect = ApiException(status=503, reason="Service Unavailable")

        with pytest.raises(K8sError):
            await sandbox.write_file("/tmp/test.txt", "hello")

        assert mock_write.call_count == 5


async def test_kept_restart_is_raised_once_per_call_as_the_cause_of_a_k8s_error():
    sandbox, _ = _make_sandbox()
    pod = _make_pod()
    sandbox._pod = pod
    with (
        patch("k8s_sandbox._pod.op.k8s_client") as mock_client,
        patch("k8s_sandbox._pod.pod.ExecuteOperation") as exec_op,
        patch("k8s_sandbox._pod.pod.ReadFileOperation") as read_op,
        patch("k8s_sandbox._pod.pod.WriteFileOperation") as write_op,
        patch.object(pod, "exec", wraps=pod.exec) as pod_exec,
        patch.object(pod, "read_file", wraps=pod.read_file) as pod_read,
        patch.object(pod, "write_file", wraps=pod.write_file) as pod_write,
    ):
        read = mock_client.return_value.read_namespaced_pod
        read.return_value = _k8s_pod("uid-NEW", "default", 0)
        for call in (
            lambda: sandbox.exec(["ls"]),  # detects the replacement
            lambda: sandbox.exec(["ls"]),
            lambda: sandbox.read_file("/x"),
            lambda: sandbox.write_file("/x", "y"),
        ):
            with pytest.raises(K8sError) as raised:
                await call()
            assert isinstance(raised.value.__cause__, PodReplacedError)
    assert read.call_count == 1
    # One attempt each: a kept restart is not retried.
    assert (pod_exec.call_count, pod_read.call_count, pod_write.call_count) == (2, 1, 1)
    exec_op.return_value.exec.assert_not_called()
    read_op.return_value.read_file.assert_not_called()
    write_op.return_value.write_file.assert_not_called()


@pytest.mark.parametrize(
    ("operation", "args", "op_class"),
    [
        ("read_file", ("/x",), "ReadFileOperation"),
        ("write_file", ("/x", "y"), "WriteFileOperation"),
    ],
)
async def test_a_file_operation_is_not_sent_again_to_a_replaced_pod(
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    args: tuple[object, ...],
    op_class: str,
) -> None:
    """With its own check off, a resend reached the pod's replacement unchecked."""
    monkeypatch.setenv("INSPECT_POD_RESTART_CHECK", "false")
    sandbox, _ = _make_sandbox()
    sandbox._pod = _make_pod()
    with (
        patch("k8s_sandbox._pod.op.k8s_client") as mock_client,
        patch(f"k8s_sandbox._pod.pod.{op_class}") as file_op,
    ):
        mock_client.return_value.read_namespaced_pod.return_value = _k8s_pod(
            "uid-NEW", "default", 0
        )
        send = getattr(file_op.return_value, operation)
        send.side_effect = [ConnectionError("cut"), None]

        with pytest.raises(K8sError) as raised:
            await getattr(sandbox, operation)(*args)

    assert isinstance(raised.value.__cause__, PodReplacedError)
    assert send.call_count == 1

"""Retries on a new node whose kubelet has no approved serving certificate yet."""

from collections.abc import Awaitable, Callable
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import tenacity
from kubernetes.client.exceptions import ApiException

from k8s_sandbox import _sandbox_environment
from k8s_sandbox._sandbox_environment import K8sError, K8sSandboxEnvironment
from test.k8s_sandbox.test_exec_retry import _make_sandbox, _success_result

# What an EKS API server sent for an operation on such a node, without its headers.
NO_CERTIFICATE = (
    "Handshake status 500 Internal Server Error -+-+- {} -+-+- "
    '{"kind":"Status","apiVersion":"v1","metadata":{},"status":"Failure","message":'
    '"error dialing backend: remote error: tls: internal error","code":500}'
)
DIAL_TIMEOUT = NO_CERTIFICATE.replace("tls: internal error", "i/o timeout")
# A certificate problem elsewhere, such as an admission webhook's.
OTHER_TLS_ERROR = NO_CERTIFICATE.replace("dialing backend", "calling webhook")
NOT_A_HANDSHAKE = NO_CERTIFICATE.replace("Handshake status 500 ", "")


class _Clock:
    """Time that passes only while an operation runs or waits to be sent again."""

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.now += seconds


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> _Clock:
    clock = _Clock()
    original = _sandbox_environment._retry

    def _retry() -> tenacity.AsyncRetrying:
        retrying = original()
        monkeypatch.setattr(retrying, "sleep", clock.sleep)
        return retrying

    monkeypatch.setattr(_sandbox_environment, "_retry", _retry)
    fake_time = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(tenacity, "time", fake_time)
    monkeypatch.setattr(_sandbox_environment, "time", fake_time, raising=False)
    return clock


def _sandbox_on_new_node(
    clock: _Clock, approved_at: float = float("inf"), attempt_takes: float = 0.01
) -> tuple[K8sSandboxEnvironment, AsyncMock]:
    """A sandbox whose node refuses every operation until ``approved_at``."""

    async def run(*args: object) -> object:
        clock.now += attempt_takes
        if clock.now < approved_at:
            raise ApiException(status=0, reason=NO_CERTIFICATE)
        return _success_result()

    sandbox, mock_pod = _make_sandbox()
    sent = AsyncMock(side_effect=run)
    mock_pod.exec = mock_pod.read_file = mock_pod.write_file = sent
    return sandbox, sent


@pytest.mark.parametrize(
    "operate",
    [
        pytest.param(lambda s: s.exec(["true"]), id="exec"),
        pytest.param(lambda s: s.read_file("/f"), id="read_file"),
        pytest.param(lambda s: s.write_file("/f", "x"), id="write_file"),
    ],
)
async def test_an_operation_waits_for_the_certificate(
    clock: _Clock, operate: Callable[[K8sSandboxEnvironment], Awaitable[object]]
) -> None:
    sandbox, _ = _sandbox_on_new_node(clock, approved_at=100)

    await operate(sandbox)

    # The longest wait between two attempts is 10 s.
    assert 100 <= clock.now <= 111


async def test_a_certificate_that_never_comes_fails_with_a_hint(clock: _Clock) -> None:
    sandbox, _ = _sandbox_on_new_node(clock)

    with pytest.raises(K8sError, match=r"Gave up after 1[23]\ds: .* certificate"):
        await sandbox.write_file("/f", "x")

    assert 120 <= clock.now <= 131


async def test_slow_attempts_still_get_five_tries(clock: _Clock) -> None:
    sandbox, sent = _sandbox_on_new_node(clock, attempt_takes=60)

    with pytest.raises(K8sError):
        await sandbox.write_file("/f", "x")

    assert sent.call_count == 5


@pytest.mark.parametrize(
    "reason",
    [
        pytest.param(DIAL_TIMEOUT, id="dial-timeout"),
        pytest.param(OTHER_TLS_ERROR, id="other-tls-error"),
        pytest.param(NOT_A_HANDSHAKE, id="not-a-handshake"),
    ],
)
async def test_other_errors_get_five_tries_of_their_own(
    clock: _Clock, reason: str
) -> None:
    sandbox, sent = _sandbox_on_new_node(clock)
    sent.side_effect = [ApiException(status=0, reason=NO_CERTIFICATE)] * 8 + [
        ApiException(status=0, reason=reason)
    ] * 6

    with pytest.raises(K8sError):
        await sandbox.write_file("/f", "x")

    assert sent.call_count == 8 + 5

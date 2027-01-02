import asyncio
import copy
import io
import json
import pathlib
import pickle
from unittest.mock import MagicMock, patch

import pytest

from k8s_sandbox._pod.error import ContainerRestartedError, PodReplacedError
from k8s_sandbox._pod.op import PodInfo, check_for_pod_restart
from k8s_sandbox._pod.pod import Pod


def _raw_pod_response(body: dict) -> MagicMock:
    """Mimic the raw urllib3 response returned by ``_preload_content=False``."""
    response = MagicMock()
    response.data = json.dumps(body).encode()
    return response


def _k8s_pod(uid: str, container_name: str, restart_count: int) -> MagicMock:
    return _raw_pod_response(
        {
            "metadata": {"uid": uid, "name": "agent-env-abc-default-0"},
            "spec": {"nodeName": "node-1", "runtimeClassName": "gvisor"},
            "status": {
                "containerStatuses": [
                    {
                        "name": container_name,
                        "restartCount": restart_count,
                        "lastState": {
                            "terminated": {"reason": "OOMKilled", "exitCode": 137}
                        },
                    }
                ]
            },
        }
    )


def _pod_info(uid: str = "uid-1", restart_count: int = 0) -> PodInfo:
    return PodInfo(
        name="agent-env-abc-default-0",
        namespace="ns",
        context_name=None,
        default_container_name="default",
        uid=uid,
        initial_restart_count=restart_count,
        restarted_container_behavior="raise",
    )


def test_no_change_does_not_raise():
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        mock_client.return_value.read_namespaced_pod.return_value = _k8s_pod(
            uid="uid-1", container_name="default", restart_count=0
        )
        # Should not raise
        check_for_pod_restart(_pod_info())


def test_missing_container_statuses_skips_restart_check():
    # Briefly possible right after pod scheduling: same UID but kubelet
    # hasn't published container_statuses yet. Must not raise.
    pod = _raw_pod_response(
        {"metadata": {"uid": "uid-1", "name": "agent-env-abc-default-0"}, "status": {}}
    )
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        mock_client.return_value.read_namespaced_pod.return_value = pod
        check_for_pod_restart(_pod_info(uid="uid-1"))


def test_pod_replaced_raises_typed_with_new_restart_count():
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        mock_client.return_value.read_namespaced_pod.return_value = _k8s_pod(
            uid="uid-NEW", container_name="default", restart_count=2
        )
        with pytest.raises(PodReplacedError) as excinfo:
            check_for_pod_restart(_pod_info(uid="uid-OLD", restart_count=0))
    err = excinfo.value
    assert err.old_uid == "uid-OLD"
    assert err.new_uid == "uid-NEW"
    assert err.new_restart_count == 2
    assert err.pod_name == "agent-env-abc-default-0"


def test_container_restarted_raises_typed():
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        mock_client.return_value.read_namespaced_pod.return_value = _k8s_pod(
            uid="uid-1", container_name="default", restart_count=3
        )
        with pytest.raises(ContainerRestartedError) as excinfo:
            check_for_pod_restart(_pod_info(uid="uid-1", restart_count=1))
    err = excinfo.value
    assert err.restart_count == 3
    assert err.container_name == "default"
    assert err.last_reason == "OOMKilled"
    assert (err.last_exit_code, err.node_name, err.runtime_class_name) == (
        137,
        "node-1",
        "gvisor",
    )
    assert "(last reason: OOMKilled, exit code 137)" in str(err)
    # The message can reach the agent under evaluation, so it names neither.
    assert "node-1" not in str(err) and "gvisor" not in str(err)


def _restarted(last_exit_code: int | None) -> ContainerRestartedError:
    return ContainerRestartedError(
        pod_name="pod",
        container_name="default",
        restart_count=1,
        last_reason="Error",
        last_exit_code=last_exit_code,
    )


@pytest.mark.parametrize("last_exit_code", [137, 0])
def test_container_restarted_error_gives_a_known_exit_code(last_exit_code):
    message = str(_restarted(last_exit_code))
    assert f"(last reason: Error, exit code {last_exit_code})" in message
    assert f'"last_exit_code": "{last_exit_code}"' in message


def test_container_restarted_error_leaves_out_an_unknown_exit_code():
    message = str(_restarted(None))
    assert "(last reason: Error)" in message
    assert "exit_code" not in message


def _make_pod(restarted_container_behavior: str = "raise") -> Pod:
    return Pod(
        name="agent-env-abc-default-0",
        namespace="ns",
        context_name=None,
        default_container_name="default",
        uid="uid-OLD",
        initial_restart_count=0,
        restarted_container_behavior=restarted_container_behavior,  # type: ignore[arg-type]
    )


def test_pod_can_be_copied_and_pickled():
    pod = _make_pod()
    assert copy.deepcopy(pod).info == pod.info
    assert pickle.loads(pickle.dumps(pod)).info == pod.info


_RESTARTS = [
    pytest.param("uid-NEW", 2, PodReplacedError, id="pod-replaced"),
    pytest.param("uid-OLD", 4, ContainerRestartedError, id="container-restarted"),
]


@pytest.mark.parametrize(("uid", "restart_count", "error"), _RESTARTS)
async def test_raise_mode_keeps_raising_without_reading_the_pod_again(
    uid, restart_count, error
):
    pod = _make_pod()
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        read = mock_client.return_value.read_namespaced_pod
        read.return_value = _k8s_pod(uid, "default", restart_count)
        with pytest.raises(error) as first:
            await pod.check_for_pod_restart()
        with pytest.raises(error) as again:
            await pod.check_for_pod_restart()
        with pytest.raises(error) as third:
            await pod.check_for_pod_restart()
    assert read.call_count == 1
    # A fresh exception each time, saying the same thing.
    assert third.value is not again.value
    assert str(again.value) == str(first.value)
    assert (pod.info.uid, pod.info.initial_restart_count) == ("uid-OLD", 0)


def test_a_check_that_detects_while_a_restart_is_kept_raises_the_kept_one():
    pod = _make_pod()
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        read = mock_client.return_value.read_namespaced_pod
        read.return_value = _k8s_pod("uid-NEW", "default", 0)
        with pytest.raises(PodReplacedError):
            pod._check_for_pod_restart_sync()
        # A check that began before that one kept its restart, and is answered
        # after the pod was replaced again.
        read.return_value = _k8s_pod("uid-NEWER", "default", 0)
        with pytest.raises(PodReplacedError) as raised:
            pod._check_for_pod_restart_sync()
    assert (raised.value.old_uid, raised.value.new_uid) == ("uid-OLD", "uid-NEW")


def test_warn_mode_logs_and_does_not_raise_but_still_refreshes(caplog):
    pod = _make_pod(restarted_container_behavior="warn")
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        mock_client.return_value.read_namespaced_pod.return_value = _k8s_pod(
            uid="uid-NEW", container_name="default", restart_count=0
        )
        with caplog.at_level("WARNING"):
            pod._check_for_pod_restart_sync()
    assert pod.info.uid == "uid-NEW"
    assert any("has been replaced" in r.message for r in caplog.records)


def test_warn_mode_logs_the_node_and_runtime_class_of_a_restart(caplog):
    pod = _make_pod(restarted_container_behavior="warn")
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        mock_client.return_value.read_namespaced_pod.return_value = _k8s_pod(
            uid="uid-OLD", container_name="default", restart_count=1
        )
        with caplog.at_level("WARNING"):
            pod._check_for_pod_restart_sync()
    assert "(node node-1, runtime class gvisor)" in caplog.text


def test_raise_mode_logs_the_node_and_runtime_class_of_a_restart_once(caplog):
    pod = _make_pod()
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        mock_client.return_value.read_namespaced_pod.return_value = _k8s_pod(
            uid="uid-OLD", container_name="default", restart_count=1
        )
        with caplog.at_level("WARNING"):
            for _ in range(2):
                with pytest.raises(ContainerRestartedError):
                    pod._check_for_pod_restart_sync()
    assert caplog.text.count("(node node-1, runtime class gvisor)") == 1


async def test_an_operation_queued_when_a_restart_is_kept_does_not_run(monkeypatch):
    monkeypatch.setenv("INSPECT_POD_RESTART_CHECK", "false")
    pod = _make_pod()

    async def queue(callable):
        # Another operation's check keeps a restart while this one waits its turn.
        with pytest.raises(PodReplacedError):
            pod._check_for_pod_restart_sync()
        return callable()

    with (
        patch("k8s_sandbox._pod.op.k8s_client") as mock_client,
        patch("k8s_sandbox._pod.pod.WriteFileOperation") as write_op,
        patch("k8s_sandbox._pod.executor.PodOpExecutor.get_instance") as get_instance,
    ):
        mock_client.return_value.read_namespaced_pod.return_value = (
            _make_replaced_pod_response()
        )
        get_instance.return_value.queue_operation = queue
        with pytest.raises(PodReplacedError):
            await pod.write_file(b"", pathlib.Path("/x"))
    write_op.return_value.write_file.assert_not_called()


async def test_raising_a_kept_restart_lets_other_tasks_run():
    pod = _make_pod()
    ran = []

    async def other() -> None:
        ran.append(True)

    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        mock_client.return_value.read_namespaced_pod.return_value = (
            _make_replaced_pod_response()
        )
        with pytest.raises(PodReplacedError):
            await pod.check_for_pod_restart()
        task = asyncio.create_task(other())
        with pytest.raises(PodReplacedError):
            await pod.check_for_pod_restart()
        assert ran
    await task


@pytest.mark.parametrize(("uid", "restart_count", "error"), _RESTARTS)
async def test_acknowledge_restart_returns_the_error_and_targets_the_new_pod(
    uid, restart_count, error
):
    pod = _make_pod()
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        mock_client.return_value.read_namespaced_pod.return_value = _k8s_pod(
            uid, "default", restart_count
        )
        with pytest.raises(error):
            await pod.check_for_pod_restart()
        accepted = pod.acknowledge_restart()
        assert isinstance(accepted, error)
        assert (pod.info.uid, pod.info.initial_restart_count) == (uid, restart_count)
        assert await pod.check_for_pod_restart() is None
    assert pod.acknowledge_restart() is None


def test_a_check_reading_the_pod_during_an_acknowledge_raises_a_further_restart():
    pod = _make_pod()
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        read = mock_client.return_value.read_namespaced_pod
        read.return_value = _k8s_pod("uid-NEW", "default", 0)
        with pytest.raises(PodReplacedError):
            pod._check_for_pod_restart_sync()

        # A second check that began before the restart was kept. While it reads
        # the pod, that restart is acknowledged and the pod is replaced again.
        def acknowledge_then_answer(*args, **kwargs):
            pod.acknowledge_restart()
            return _k8s_pod("uid-NEWER", "default", 0)

        read.side_effect = acknowledge_then_answer
        with pytest.raises(PodReplacedError) as further:
            pod._check_for_pod_restart_sync()
    assert (further.value.old_uid, further.value.new_uid) == ("uid-NEW", "uid-NEWER")
    assert isinstance(pod.acknowledge_restart(), PodReplacedError)


def test_a_read_answered_before_an_acknowledge_is_repeated_against_the_new_identity():
    pod = _make_pod()
    with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
        read = mock_client.return_value.read_namespaced_pod

        def answered_late(*args, **kwargs):
            # While this read's answer is on its way, another operation detects a
            # replacement, it is acknowledged, and the pod is replaced again.
            read.side_effect = None
            read.return_value = _k8s_pod("uid-NEW", "default", 0)
            with pytest.raises(PodReplacedError):
                pod._check_for_pod_restart_sync()
            pod.acknowledge_restart()
            read.return_value = _k8s_pod("uid-NEWER", "default", 0)
            return _k8s_pod("uid-OLD", "default", 0)

        read.side_effect = answered_late
        with pytest.raises(PodReplacedError) as raised:
            pod._check_for_pod_restart_sync()
    assert (raised.value.old_uid, raised.value.new_uid) == ("uid-NEW", "uid-NEWER")


# --- INSPECT_POD_RESTART_CHECK gating (METR-private; not upstream) -----------


def _make_replaced_pod_response() -> MagicMock:
    return _k8s_pod(uid="uid-NEW", container_name="default", restart_count=0)


def test_env_var_skips_file_op_check_but_not_exec(monkeypatch):
    # Sandbox provider: Pod.read_file / Pod.write_file must skip the pre-op
    # restart check when INSPECT_POD_RESTART_CHECK=false, while Pod.exec must
    # always run it. Gate the file-op API hammer; keep the high-signal exec
    # check unconditional.
    monkeypatch.setenv("INSPECT_POD_RESTART_CHECK", "false")

    # Patch the executor to run callables inline so we don't need a real
    # threadpool / event loop boundary here.
    with patch(
        "k8s_sandbox._pod.executor.PodOpExecutor.get_instance"
    ) as mock_get_instance:
        executor = MagicMock()

        async def queue(callable):
            return callable()

        executor.queue_operation = queue
        mock_get_instance.return_value = executor

        with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
            mock_client.return_value.read_namespaced_pod.return_value = (
                _make_replaced_pod_response()
            )
            # Patch the actual file ops so they don't try to hit a real pod.
            with (
                patch("k8s_sandbox._pod.pod.ReadFileOperation"),
                patch("k8s_sandbox._pod.pod.WriteFileOperation"),
                patch("k8s_sandbox._pod.pod.ExecuteOperation"),
            ):
                pod = _make_pod()

                # read_file: env var should suppress the check entirely.
                asyncio.run(pod.read_file(pathlib.Path("/x"), io.BytesIO()))
                assert mock_client.return_value.read_namespaced_pod.call_count == 0

                # write_file: same.
                asyncio.run(pod.write_file(b"", pathlib.Path("/x")))
                assert mock_client.return_value.read_namespaced_pod.call_count == 0

                # exec: must always check, env var notwithstanding.
                with pytest.raises(PodReplacedError):
                    asyncio.run(pod.exec(["true"], None, None, {}, None, None))
                assert mock_client.return_value.read_namespaced_pod.call_count == 1


def test_env_var_default_keeps_file_op_check(monkeypatch):
    monkeypatch.delenv("INSPECT_POD_RESTART_CHECK", raising=False)

    with patch(
        "k8s_sandbox._pod.executor.PodOpExecutor.get_instance"
    ) as mock_get_instance:
        executor = MagicMock()

        async def queue(callable):
            return callable()

        executor.queue_operation = queue
        mock_get_instance.return_value = executor

        with patch("k8s_sandbox._pod.op.k8s_client") as mock_client:
            mock_client.return_value.read_namespaced_pod.return_value = (
                _make_replaced_pod_response()
            )
            with patch("k8s_sandbox._pod.pod.ReadFileOperation"):
                pod = _make_pod()
                with pytest.raises(PodReplacedError):
                    asyncio.run(pod.read_file(pathlib.Path("/x"), io.BytesIO()))
                assert mock_client.return_value.read_namespaced_pod.call_count == 1

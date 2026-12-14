"""Integration tests for behaviour after the sandbox pod has been replaced.

These exercise the full path: `K8sSandboxEnvironment.exec` → tenacity retry →
`Pod.exec` → `check_for_pod_restart` → identity refresh, and in "raise" mode
`K8sSandboxEnvironment.acknowledge_restart()`. The unit tests in
`test/k8s_sandbox/pod/test_check_for_pod_restart.py` cover those layers in
isolation; this module guards against callers looping on a stale UID.

Each test starts a sandbox, deletes the underlying pod from inside the solver
so the StatefulSet recreates it with a new UID, and then exercises
`sandbox.exec` against the new pod.
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from inspect_ai import Task, eval
from inspect_ai.dataset import MemoryDataset, Sample
from inspect_ai.solver import Generate, Solver, TaskState, solver
from inspect_ai.util import sandbox
from kubernetes import client  # type: ignore
from kubernetes import config as kube_config  # type: ignore

from k8s_sandbox import (
    K8sError,
    K8sSandboxEnvironment,
    K8sSandboxEnvironmentConfig,
)

pytestmark = pytest.mark.req_k8s


def _replace_pod_sync(
    name: str, namespace: str, context_name: str | None, old_uid: str
) -> str:
    """Delete the pod and block until the StatefulSet brings up a Ready replacement."""
    kube_config.load_kube_config(context=context_name)
    core = client.CoreV1Api()
    core.delete_namespaced_pod(name=name, namespace=namespace, grace_period_seconds=0)
    deadline = time.monotonic() + 120.0
    while time.monotonic() < deadline:
        try:
            pod = core.read_namespaced_pod(name=name, namespace=namespace)
        except client.ApiException as e:
            if e.status != 404:
                raise
            time.sleep(1.0)
            continue
        assert pod.metadata is not None and pod.metadata.uid is not None
        if pod.metadata.uid == old_uid:
            time.sleep(1.0)
            continue
        statuses = (pod.status.container_statuses if pod.status else None) or []
        ready = bool(statuses) and all(cs.ready for cs in statuses)
        if pod.status and pod.status.phase == "Running" and ready:
            return pod.metadata.uid
        time.sleep(1.0)
    raise TimeoutError(
        f"Pod {namespace}/{name} did not reach Ready with a new UID in time"
    )


class _ReplacedWarnings(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.count = 0

    def emit(self, record: logging.LogRecord) -> None:
        if "has been replaced" in record.getMessage():
            self.count += 1


@solver
def _replacement_probe() -> Solver:
    """Replaces the pod, then records two execs, an acknowledge and a third exec."""

    async def solve(state: TaskState, generate: Generate) -> TaskState:
        sb = sandbox()
        k8s = sb.as_type(K8sSandboxEnvironment)
        info = k8s._pod.info

        before = await sb.exec(["echo", "before"])
        assert before.success and before.stdout.strip() == "before"

        original_uid = info.uid
        new_uid = await asyncio.to_thread(
            _replace_pod_sync,
            info.name,
            info.namespace,
            info.context_name,
            original_uid,
        )

        async def attempt(label: str) -> dict:
            try:
                result = await sb.exec(["echo", label])
            except K8sError as e:
                cause = e.__cause__
                return {
                    "stdout": None,
                    "cause": type(cause).__name__ if cause else None,
                    "cause_new_uid": getattr(cause, "new_uid", None),
                }
            return {"stdout": result.stdout.strip(), "cause": None}

        warnings = _ReplacedWarnings()
        pod_logger = logging.getLogger("k8s_sandbox._pod.pod")
        pod_logger.addHandler(warnings)
        try:
            first = await attempt("after-1")
            second = await attempt("after-2")
            acknowledged = await k8s.acknowledge_restart()
            third = await attempt("after-3")
        finally:
            pod_logger.removeHandler(warnings)

        state.metadata["probe"] = {
            "original_uid": original_uid,
            "new_uid": new_uid,
            "first": first,
            "second": second,
            "acknowledged": type(acknowledged).__name__ if acknowledged else None,
            "acknowledged_new_uid": getattr(acknowledged, "new_uid", None),
            "third": third,
            "cached_uid_after": k8s._pod.info.uid,
            "replaced_warnings": warnings.count,
        }
        return state

    return solve


def _run_probe(behavior: str) -> dict:
    task = Task(
        dataset=MemoryDataset(samples=[Sample(input="", target="")]),
        solver=_replacement_probe(),
        sandbox=(
            "k8s",
            K8sSandboxEnvironmentConfig(restarted_container_behavior=behavior),  # type: ignore[arg-type]
        ),
    )
    logs = eval(task, model="mockllm/model")
    log = logs[0]
    assert log.status == "success", f"eval failed: {log.error}"
    assert log.samples is not None and log.samples[0].metadata is not None
    return log.samples[0].metadata["probe"]


def test_warn_mode_warns_once_and_recovers_from_pod_replacement() -> None:
    """Every exec after the replacement succeeds, and it is warned about once."""
    probe = _run_probe("warn")
    assert probe["original_uid"] != probe["new_uid"]
    assert probe["first"] == {"stdout": "after-1", "cause": None}
    assert probe["second"] == {"stdout": "after-2", "cause": None}
    # Warn mode has already moved to the new pod, so there is nothing to accept.
    assert probe["acknowledged"] is None
    assert probe["third"] == {"stdout": "after-3", "cause": None}
    assert probe["cached_uid_after"] == probe["new_uid"]
    # A second warning means a later exec still compared against the old UID.
    assert probe["replaced_warnings"] == 1


def test_raise_mode_raises_until_the_replacement_is_acknowledged() -> None:
    """Every exec raises PodReplacedError until acknowledge_restart() is called."""
    probe = _run_probe("raise")
    assert probe["original_uid"] != probe["new_uid"]
    raised = {
        "stdout": None,
        "cause": "PodReplacedError",
        "cause_new_uid": probe["new_uid"],
    }
    assert probe["first"] == raised
    assert probe["second"] == raised
    assert probe["acknowledged"] == "PodReplacedError"
    assert probe["acknowledged_new_uid"] == probe["new_uid"]
    assert probe["third"] == {"stdout": "after-3", "cause": None}
    assert probe["cached_uid_after"] == probe["new_uid"]

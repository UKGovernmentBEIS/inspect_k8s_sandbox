from __future__ import annotations

import asyncio
import dataclasses
import logging
import os
import threading
from pathlib import Path
from typing import IO, Callable, Literal, TypeVar

from inspect_ai.util import ExecResult

from k8s_sandbox._pod.error import ContainerRestartedError, PodReplacedError
from k8s_sandbox._pod.execute import ExecuteOperation
from k8s_sandbox._pod.executor import PodOpExecutor
from k8s_sandbox._pod.op import PodInfo, check_for_pod_restart
from k8s_sandbox._pod.read import ReadFileOperation
from k8s_sandbox._pod.write import WriteFileOperation

T = TypeVar("T")

logger = logging.getLogger(__name__)

# One lock for every pod: it guards a few attribute reads and writes, and a lock on
# each Pod would stop it being copied or pickled.
_restart_lock = threading.Lock()


def _file_op_restart_check_enabled() -> bool:
    # Gates the pre-op `read_namespaced_pod` call inside read_file / write_file
    # (only — exec is unaffected and always checks). At high concurrency
    # (200+ ops) the per-op reads can overwhelm the K8s API server; exec's
    # check is the high-signal way we learn a sandbox pod was replaced and
    # stays unconditional, while file-op API errors are self-revealing.
    return os.environ.get("INSPECT_POD_RESTART_CHECK", "true").lower() != "false"


def _copy(
    error: PodReplacedError | ContainerRestartedError,
) -> PodReplacedError | ContainerRestartedError:
    # Without the frames the original collected as it was raised. Both errors keep
    # exactly their constructor's keyword arguments as attributes.
    return type(error)(**vars(error))


def _refreshed(
    info: PodInfo, error: PodReplacedError | ContainerRestartedError
) -> PodInfo:
    """Return ``info`` with the pod identity that ``error`` recorded."""
    if isinstance(error, PodReplacedError):
        return dataclasses.replace(
            info, uid=error.new_uid, initial_restart_count=error.new_restart_count
        )
    return dataclasses.replace(info, initial_restart_count=error.restart_count)


class Pod:
    def __init__(
        self,
        name: str,
        namespace: str,
        context_name: str | None,
        default_container_name: str,
        uid: str,
        initial_restart_count: int,
        restarted_container_behavior: Literal["warn", "raise"],
    ) -> None:
        self._info = PodInfo(
            name,
            namespace,
            context_name,
            default_container_name,
            uid,
            initial_restart_count,
            restarted_container_behavior,
        )
        # What a check in "raise" mode detected, which every later operation raises.
        self._restart_error: PodReplacedError | ContainerRestartedError | None = None

    @property
    def info(self) -> PodInfo:
        """The current cached pod identity.

        Note that ``uid`` and ``initial_restart_count`` are replaced once a
        replacement or restart is observed: by ``check_for_pod_restart`` in "warn"
        mode, by ``acknowledge_restart`` in "raise" mode.
        """
        return self._info

    async def check_for_pod_restart(
        self, *, concurrency: bool = True
    ) -> PodReplacedError | ContainerRestartedError | None:
        """Check whether the pod has been replaced or its container has restarted.

        What a detection does is governed by ``restarted_container_behavior``:

        - ``"warn"``: log a warning, refresh the cached identity (``uid`` and/or
          ``initial_restart_count``) so subsequent operations target the new pod
          without reporting the same condition, and return the detected error.
        - ``"raise"``: raise ``PodReplacedError`` or ``ContainerRestartedError``, and
          raise it again on every later operation, without reading the pod, until
          ``acknowledge_restart`` is called.
        """
        return await self._run_async(
            self._check_for_pod_restart_sync, concurrency=concurrency
        )

    def _check_for_pod_restart_sync(
        self,
    ) -> PodReplacedError | ContainerRestartedError | None:
        # In "raise" mode acknowledge_restart() can move the cached identity while
        # this reads the pod. The answer was then compared with the old identity, so
        # the pod is read again and compared with the new one.
        while True:
            info = self._info
            try:
                check_for_pod_restart(info)
            except (PodReplacedError, ContainerRestartedError) as e:
                if info.restarted_container_behavior == "raise":
                    with _restart_lock:
                        if self._info is not info:
                            continue
                        # The first restart detected is kept, so that later
                        # operations raise it too. The cached identity is left as
                        # it is: only acknowledge_restart() moves it.
                        if self._restart_error is None:
                            self._restart_error = _copy(e)
                            raise
                        kept = self._restart_error
                    # Another check kept one first. Raise that one, as later
                    # operations will and as acknowledge_restart() returns.
                    raise _copy(kept) from None
                self._info = _refreshed(self._info, e)
                if isinstance(e, PodReplacedError):
                    logger.warning(str(e))
                else:
                    logger.warning(
                        "%s (node %s, runtime class %s)",
                        e,
                        e.node_name,
                        e.runtime_class_name,
                    )
                return e
            if info.restarted_container_behavior == "warn" or self._info is info:
                return None

    def _raise_restart(self) -> None:
        if (error := self._restart_error) is not None:
            raise _copy(error)

    def acknowledge_restart(
        self,
    ) -> PodReplacedError | ContainerRestartedError | None:
        """Accept the restart that a check in "raise" mode detected, if any.

        Operations then run in the new pod or container.
        """
        with _restart_lock:
            error = self._restart_error
            if error is not None:
                self._restart_error = None
                # The identity the error recorded, not the pod's current one: a
                # restart since then is still to be raised.
                self._info = _refreshed(self._info, error)
            return error

    async def exec(
        self,
        cmd: list[str],
        stdin: str | bytes | None,
        cwd: str | None,
        env: dict[str, str],
        user: str | None,
        timeout: int | None,
        *,
        concurrency: bool = True,
    ) -> ExecResult[str]:
        """
        Execute a command in a pod.

        This method will return when and only when the supplied command exits, even if
        the command has launched background processes (e.g. with `bash -c "foo &"`).
        Any background processes will continue to run and will not be subject to the
        optional timeout.

        When executing a command over connect_get_namespaced_pod_exec, the websocket
        connection is not "naturally" closed until both:
        - The command has exited.
        - The stdout and stderr streams have been closed (including by any commands
          which have inherited them).
        This is behaviour of the CRI-O implementation which is running on the Kubernetes
        nodes.

        To support the required functionality, the supplied command is executed in a
        shell (/bin/sh).

        To allow this method to return when the supplied command has completed, even if
        backgrounded processes which inherit stdout or stderr are still running, a
        sentinel value is written to stdout after the supplied command has completed.
        When this sentinel value is detected, we close the websocket connection. This
        sentinel value also includes the exit code of the supplied command, as we won't
        have access to /bin/sh's return code if we manually close the websocket.

        Args:
          cmd (list[str]): The command and arguments to execute.
          stdin (str | bytes | None): The optional standard input to pipe into cmd.
            The stdin file descriptor will be closed after the input has been written.
          cwd (str | None): The working directory to change to before executing cmd.
            Relative directories will be resolved relative to the pod's default working
            directory. If None, the default working directory is used. If the provided
            directory does not exist, an unsuccessful ExecResult will be returned and
            cmd will not be run.
          env (dict[str, str]): The environment variables to set before running cmd.
          user (str | None): The user to run the command as. If None, the default user
            for the pod will be used. The container must be running as root to run as a
            different user and the runuser command must be available in the container.
          timeout (int | None): The optional timeout for cmd to complete in. Defaults to
            no timeout. If provided, SIGTERM will be sent to cmd once the timeout has
            elapsed. This is enforced by the `timeout` command on the pod. This will not
            terminate background processes started by cmd.
          concurrency (bool): Whether the command and its restart checks count
            towards the pod operation limit.
        """
        warned_restart = await self.check_for_pod_restart(concurrency=concurrency)
        executor = ExecuteOperation(self._info)
        result = await self._run_async(
            lambda: executor.exec(cmd, stdin, cwd, env, user, timeout),
            concurrency=concurrency,
        )
        if not result.success:
            if warned_restart is not None:
                raise warned_restart
            await self._diagnose_restart_after_failed_exec(concurrency=concurrency)
        return result

    async def _diagnose_restart_after_failed_exec(self, *, concurrency: bool) -> None:
        try:
            restart = await self.check_for_pod_restart(concurrency=concurrency)
        except (PodReplacedError, ContainerRestartedError):
            raise
        except Exception:
            logger.warning(
                "Post-exec restart re-check failed; returning original exec result",
                exc_info=True,
            )
            return
        if restart is not None:
            raise restart

    async def write_file(self, data: bytes, dst: Path, user: str | None = None) -> None:
        """
        Write ``data`` from the client to a path on the pod (dst).

        Existing files on the pod will be overwritten.

        Args:
          data (bytes): The contents to write to the pod.
          dst (Path): The path to write the file to on the pod. Relative paths will be
            resolved relative to the pod's default working directory.
          user (str | None): The user to write the file as, so that their
            permissions apply. Defaults to the container's user.
        """
        if _file_op_restart_check_enabled():
            await self.check_for_pod_restart()
        writer = WriteFileOperation(self._info)
        await self._run_async(lambda: writer.write_file(data, dst, user))

    async def read_file(
        self, src: Path, dst: IO[bytes], user: str | None = None
    ) -> None:
        """
        Copy a file from the pod (src) to a file-like object (dst) on the client.

        The file-like object will not be seeked before or after the read. The file-like
        object must be opened for writing in binary mode.

        Args:
          src (Path): The path to the file on the pod. Relative paths will be resolved
            relative to the pod's default working directory.
          dst (IO[bytes]): A file-like object to write the file to on the client system.
          user (str | None): The user to read the file as, so that their
            permissions apply. Defaults to the container's user.
        """
        if _file_op_restart_check_enabled():
            await self.check_for_pod_restart()
        reader = ReadFileOperation(self._info)
        await self._run_async(lambda: reader.read_file(src, dst, user))

    async def _run_async(
        self, callable: Callable[[], T], *, concurrency: bool = True
    ) -> T:
        """Run a synchronous function asynchronously."""
        if self._restart_error is not None:
            # Suspended first, as queueing would: a caller that retries in a loop
            # must not hold the event loop.
            await asyncio.sleep(0)
            self._raise_restart()

        def run() -> T:
            # Checked again in the worker: a restart may have been kept while this
            # operation waited in the executor's queue.
            self._raise_restart()
            return callable()

        if not concurrency:
            # Bypass both the semaphore and the bounded pod worker pool. A command
            # holding the last slot may be waiting for this call to complete.
            return await asyncio.to_thread(run)

        executor = PodOpExecutor.get_instance()
        return await executor.queue_operation(run)

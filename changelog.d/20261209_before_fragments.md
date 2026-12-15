- Commands run with `exec()` and no input now receive end-of-input instead of
  waiting until the timeout when they read stdin.
- Init containers take `env` and `volumeMounts`, so one can write a file into a volume
  the service's container then reads.
- Fix orphaned processes exhausting PID slots in sandboxes using the default
  entrypoint. The default entrypoint requires `sh` and `sleep`. Services explicitly
  configured to run `tail -f /dev/null` still accumulate zombies; they must use the
  reaping loop instead to benefit from this fix. See
  [Init Process](https://k8s-sandbox.aisi.org.uk/helm/compose-to-helm/#init-process).
- A warning is logged when Compose `init: true` is ignored on non-default services
  or on the default service with an explicit `command` or `entrypoint`.
- Fix `read_file()` failing with a `ValidationError` on `kubernetes` 37.
- Add a `priorityClassName` value for the sandbox pods' PriorityClass. It is a cluster
  setting, so set it in the `INSPECT_SANDBOX_VALUES` file.
- **BREAKING CHANGE**: Requires Python 3.11 and inspect-ai 0.3.286 or later.
- `read_file()` and `write_file()` take a `user`, and read or write the file with that
  user's permissions. They raise `SandboxUserUnsupportedError` if the user does not
  exist or the container cannot switch to it. See
  [Limitations](https://k8s-sandbox.aisi.org.uk/design/limitations/#exec-user).
- `exec()` with a `user` that does not exist raises `SandboxUserUnsupportedError` (a
  `RuntimeError`) instead of `K8sError`.
- Fix `exec()` with a `timeout` raising `TimeoutError` when the command exits 124
  before the time limit (e.g. because it ran its own `timeout`). It now returns the
  result with `returncode` 124.
- Fix `exec()`, `read_file()` and `write_file()` failing with `KeyError: 'details'` on
  containerd 2.3 and later when the cluster could not run the command, as when
  containerd times out starting an exec (`failed to load task: context deadline
  exceeded`). That timeout is retried instead.
- Fix Compose `healthcheck.test` given as a string (e.g. `test: curl -f localhost`)
  being rejected; it is now treated as `["CMD-SHELL", ...]`, as in Docker Compose.
- `ContainerRestartedError` reports the exit code Kubernetes last recorded for the
  container, in its message and as `last_exit_code`, and the pod's node and runtime
  class as `node_name` and `runtime_class_name`, where Kubernetes gives them. In `warn`
  mode the logged warning names the node and runtime class too.
- Avoid repeated user-switch warnings on rootless containers; the failed command
  result is unchanged and diagnostic details remain available at debug log level.
- Fix sample initialisation failing with an `AttributeError` when a chart references
  a non-string sample metadata value, e.g. an integer sample id via
  `sampleMetadataSampleId`.
- When a Helm release fails or never becomes ready, the error now shows each failed
  container's termination message (its log tail under
  `terminationMessagePolicy: FallbackToLogsOnError`) without cutting it off, and no
  longer lists init containers that completed.
- **BREAKING CHANGE**: With `restarted_container_behavior="raise"`, every `exec()`,
  `read_file()` and `write_file()` after a detected Pod replacement or container restart
  fails with the same `PodReplacedError` or `ContainerRestartedError` (as the cause of a
  `K8sError`). Previously only the first operation failed and later ones ran in the new
  Pod or container; to carry on there now, call `acknowledge_restart()`.
- Add `K8sSandboxEnvironment.acknowledge_restart()` for a solver that wants to carry on
  after a restart detected with `restarted_container_behavior="raise"`: later operations
  run in the new Pod or container. It returns the `PodReplacedError` or
  `ContainerRestartedError` it accepted, or `None`.

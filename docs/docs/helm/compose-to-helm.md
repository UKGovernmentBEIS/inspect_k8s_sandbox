# Automatic Docker Compose to Helm Values Translation

The `k8s_sandbox` package supports automatically converting Docker Compose files to Helm
values files which are compatible with the [built-in Helm chart](built-in-chart.md) at
run time. This is done transparently: files won't be added to your repository.

```py
return Task(
    ...,
    sandbox=("k8s", "compose.yaml"),
)
```

The following file names are supported for automatic translation: `compose.yaml`,
`compose.yml`, `docker-compose.yaml`, `docker-compose.yml`. You must explicitly specify
the relevant compose file name in the `sandbox` parameter; only `helm-values.yaml` and
`values.yaml` are automatically discovered. This is to prevent unintentional translation
of Docker Compose files (e.g. if your Helm values file were misnamed).

Docker Compose files are first validated against the [Compose
Spec](https://github.com/compose-spec/compose-spec).

## Rationale

This functionality intends to facilitate running some of the community-maintained evals
which have not been (and may never be) ported to Helm `values.yaml`. Whilst it is easy
to convert a `compose.yaml` file to a `values.yaml` file, it does add a maintenance
burden, especially if an individual making changes in future does not have access to a
Kubernetes cluster to test the changes.

## Limitations

Only basic Docker compose functionality is supported. For more complex needs, please
write a Helm values file directly.

Images will have to be available to the Kubernetes cluster; they won't be built or
pushed for you.

For internal, non-community eval suites, native Helm `values.yaml` files are still
preferred over the automatic translation of `compose.yaml` files for a number of
reasons:

- To support the whole set of Helm chart and Kubernetes features
- To explicitly _not_ support Docker for certain evals (reducing maintenance burden and
  discourage use of Docker which lacks security features of Kubernetes)
- To be more expressive about which services should get a DNS entry
- To support more powerful readiness and liveness probes

## Default Service

The default service resolution follows the same rules as [Inspect sandboxing doc](https://inspect.aisi.org.uk/sandboxing.html#multiple-environments):

> If you define multiple sandbox environments the default sandbox environment will be
> determined as follows:
>
> 1. First, take any sandbox environment named `default`;
> 2. Then, take any environment with the `x-default` key set to `true`;
> 3. Finally, use the first sandbox environment as the default.

During conversion, services matching rules 2 or 3 are renamed to `default` to ensure
consistent default service resolution regardless of Kubernetes pod ordering. For rule 2,
the service with `x-default: true` is renamed. For rule 3, the "first" service (determined
by YAML order, not alphabetical order) is renamed. Single-service compose files are left
unchanged.

## Command and Entrypoint

Compose `entrypoint:` maps to Helm `command` (the container entrypoint).
Compose `command:` maps to Helm `args` (the container args, i.e. the image CMD).

If you set `command:` without `entrypoint:`, the image's ENTRYPOINT is used.
The converter emits `command: null` so Helm deletes the chart default
(the idle loop on the `default` service) rather than appending your command
to it.

## Init Process

`init: true` is ignored; no init process is added. The default service's idle loop
reaps orphaned processes regardless of this setting. A warning is logged for other
services and when an explicit `command` or `entrypoint` overrides the default loop.

For Kubernetes-only configurations, removing an explicit idle command such as
`tail -f /dev/null` lets the default service use the chart's loop. In Docker, removing
it instead uses the image's own entrypoint and command, which may exit immediately.
For files shared with Docker, set the loop explicitly to avoid relying on the image's
defaults (requires `sh` and `sleep`):

```yaml
services:
  default:
    image: ubuntu:24.04
    entrypoint:
      - sh
      - -c
      - "trap '' HUP INT QUIT TERM; while true; do sleep 3600 & wait; done"
```

This loop is only for idle containers. Services that run an application need to retain
their application entrypoint and handle orphaned processes themselves, or run the
application under an init process such as `tini` installed in the image.

## Internet Access

As per the built-in Helm chart, internet access is disabled by default. This is in
contrast to Docker Compose. There is no native way of specifying which domains should be
accessible in Docker Compose. To express which domains should be accessible when running
an eval in k8s, use the `x-inspect_k8s_sandbox` extension in the Docker Compose file.

```yaml
services:
  myservice:
    image: ubuntu
x-inspect_k8s_sandbox:
  allow_domains:
    - google.com
```

or

```yaml
services:
  myservice:
    image: ubuntu
x-inspect_k8s_sandbox:
  allow_entities:
    - world
```

## Service Accounts

Use the top-level `x-inspect_k8s_sandbox` extension to select a ServiceAccount and
control Kubernetes API token access. The ServiceAccount must already exist by default,
which allows concurrent sandbox releases to reference an externally managed identity:

```yaml
services:
  myservice:
    image: ubuntu
x-inspect_k8s_sandbox:
  service_account_name: dedicated-sandbox-api-client
  service_account_create: false
  automount_service_account_token: true
  allow_entities:
    - kube-apiserver
```

Only enable `automount_service_account_token` when sandbox code must call the Kubernetes
API. See [Service accounts and Kubernetes API
access](built-in-chart.md#service-accounts-and-kubernetes-api-access) for the security
and RBAC requirements.

## Network Modes

The only supported `network_mode` is `none`, which completely isolates a service from
all network traffic (both ingress and egress). This is useful for evals where the agent
should not have any network access.

```yaml
services:
  isolated-service:
    image: ubuntu
    network_mode: none
```

## Resource Requests and Limits

Use the per-service `x-inspect_k8s_sandbox` extension to set Kubernetes resource
requests and limits that the Docker Compose shortcuts (`mem_limit`, `cpus` and
`deploy.resources`) cannot express. The `resources` block is merged into the
`requests`/`limits` that the converter derives from those shortcuts.

The motivating case is a _request-only_ resource such as `ephemeral-storage` — a
scheduling floor with no eviction cap:

```yaml
services:
  default:
    image: ubuntu
    mem_limit: 32g
    cpus: 4.0
    x-inspect_k8s_sandbox:
      resources:
        requests:
          ephemeral-storage: 80Gi
```

This produces the following Helm values for the service:

```yaml
services:
  default:
    resources:
      limits: {memory: 32Gi, cpu: 4.0}
      requests: {memory: 32Gi, cpu: 4.0, ephemeral-storage: 80Gi}
```

Resource names and values are passed through verbatim, so any Kubernetes resource
(e.g. `hugepages-2Mi`) can be set under either `requests` or `limits`. Setting a
key that a Compose shortcut already populated (e.g. `requests.memory` alongside
`mem_limit`) is rejected rather than silently overridden.

This extension exists because Docker Compose cannot express many Kubernetes
resources. It covers CPU and memory requests/limits (via `cpus`/`mem_limit` and
`deploy.resources`), but has no concept of a disk (`ephemeral-storage`) request or
limit, nor of resources such as `hugepages-*`.

### GPUs

The standard Compose NVIDIA GPU reservation is converted to the `nvidia.com/gpu`
extended resource:

```yaml
services:
  default:
    image: nvidia/cuda:12.6.3-base-ubuntu24.04
    runtime: nvidia
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
```

produces:

```yaml
services:
  default:
    runtimeClassName: nvidia
    resources:
      limits: {nvidia.com/gpu: 1}
      requests: {nvidia.com/gpu: 1}
```

Notes:

- You will typically also need `runtime: nvidia` (as above; also valid Docker
  Compose): the chart's default `gvisor` runtime class does not support GPUs.
- Kubernetes requires extended resources on `limits` (with `requests` equal), so a
  Compose _reservation_ populates both — unlike `cpus`/`memory` reservations, which
  map only to `requests`.
- An explicit integer `count` is required; `count: all` (Docker's default when
  `count` is omitted), `device_ids`, and non-NVIDIA drivers are rejected. `driver`
  may be omitted (NVIDIA is Docker's default GPU driver).
- `capabilities` must be exactly `[gpu]`. Other driver capabilities Docker accepts
  (`utility`, `compute`, ...) have no Kubernetes equivalent and are rejected rather
  than dropped.
- Tolerations/node selectors for tainted GPU nodes are cluster convention and not
  generated: add them via a hand-written Helm values file, or rely on cluster-side
  admission defaults (e.g.
  [ExtendedResourceToleration](https://kubernetes.io/docs/reference/access-authn-authz/admission-controllers/#extendedresourcetoleration)).

### Swap (`memswap_limit`)

`memswap_limit` is ignored (with an info-level log) because Kubernetes has no
Compose-equivalent per-container swap limit. On typical clusters, swap is disabled on
nodes, so this is a no-op. However, if your cluster enables swap (via the Kubernetes
[NodeSwap](https://kubernetes.io/docs/concepts/cluster-administration/swap-memory-management/)
feature) and your Compose file set `memswap_limit` equal to `mem_limit` to disable swap
for the container, the converted workload may instead be able to use swap. If that
matters, disable swap at the node or pod level.

## Security Options

A `security_opt` **seccomp** entry (`seccomp=<value>` or `seccomp:<value>`) is converted
to a `seccompProfile` in the pod's `securityContext` (merged with any context derived
from `user` or `no-new-privileges`). Docker's special values map to Kubernetes profile
types:

| Compose value                  | Kubernetes `seccompProfile`                                 |
| ------------------------------ | ----------------------------------------------------------- |
| `seccomp=unconfined`           | `{type: Unconfined}`                                        |
| `seccomp=builtin`              | `{type: RuntimeDefault}`                                    |
| `seccomp=<relative/path.json>` | `{type: Localhost, localhostProfile: <relative/path.json>}` |

Notes:

- `builtin` is Docker's (undocumented) value for its built-in default profile.
  `RuntimeDefault` — the container runtime's default profile — is the closest Kubernetes
  analog, though the runtime's default may differ slightly from Docker's built-in
  profile.
- A profile path must be relative and descending (no absolute paths or `..`); it is
  passed through as `localhostProfile`. **Kubernetes resolves this relative to the
  kubelet's seccomp root, so the profile file must already be pre-staged on every node
  (default `/var/lib/kubelet/seccomp/<path>`).** This is not verified at conversion time;
  a missing profile fails only when the pod is launched. The converter logs an info-level
  reminder.
- **Runtime caveat (gVisor).** A seccomp profile only changes which syscalls the kernel
  *allows*; it can't add syscalls the runtime doesn't implement. The chart defaults to the
  `gvisor` runtime, whose `personality()` does not support `ADDR_NO_RANDOMIZE`. So a
  profile that permits `personality` in order to run `setarch -R` (the portable way to
  disable ASLR, e.g. for exploitation workloads) has no effect under gVisor — `setarch -R`
  fails with `EINVAL` regardless of the profile. Set `runtime: runc` on the service
  (mapped to `runtimeClassName: runc`) for those workloads.

```yaml
services:
  my-service:
    image: ubuntu
    runtime: runc  # gVisor (the default) can't disable ASLR; see the runtime caveat above
    security_opt:
      - seccomp=profiles/no-aslr.json
```

A `security_opt` **no-new-privileges** entry (a bare `no-new-privileges`, or
`no-new-privileges=true` / `no-new-privileges:true`) is converted to
`allowPrivilegeEscalation: false` in the pod's `securityContext` (merged with any
context derived from `user` or `seccomp`). Both flags control Linux `no_new_privs`.
Docker treats the bare flag the same as `true`.

| Compose value             | Kubernetes `securityContext`        |
| ------------------------- | ----------------------------------- |
| `no-new-privileges`       | `{allowPrivilegeEscalation: false}` |
| `no-new-privileges=true`  | `{allowPrivilegeEscalation: false}` |
| `no-new-privileges=false` | field omitted                       |

An explicit `false` omits the Kubernetes field rather than setting it to `true`, so
the conversion does not override a stricter cluster policy default.
Empty values, and anything other than `true` or `false`, are rejected.

Other `security_opt` entries (e.g. `apparmor=...`) have no mapping here and are
rejected rather than silently dropped, so a workload can't believe a security control
is applied when it isn't.

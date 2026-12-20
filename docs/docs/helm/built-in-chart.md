# Built-in Helm Chart

The `k8s_sandbox` package includes a built-in Helm chart named `agent-env` in
`resources/helm/`.

## About the chart

The built-in Helm chart is designed to take a `values.yaml` (or `helm-values.yaml`) file
which is structured much like a Docker `compose.yaml` file.

This is to simplify the complexities of Kubernetes manifests for users who are not
familiar with them.

!!! tip

    [Automatic translation](compose-to-helm.md) from basic `compose.yaml` files is
    supported.

In addition to the info below, see `agent-env/README.md` and `agent-env/values.yaml` for
a full list of configurable options.

## Default entrypoint

The `default` service runs an idle loop that reaps orphaned processes. It requires
`sh` and `sleep` in the image. Setting `services.default.command` overrides it;
custom entrypoints must handle orphaned processes themselves. See
[Init Process](compose-to-helm.md#init-process) for Compose configuration.

## Container runtime class (gVisor)

The default container runtime class name for every service is `gvisor` which, (depending
on your cluster - see [remote cluster setup page](../getting-started/remote-cluster.md))
should map to the `runsc` runtime handler. You can override this if required.

```yaml
services:
  default:
    image: ubuntu:24.04
    runtimeClassName: runc
```

The above example assumes you have a `RuntimeClass` named `runc` deployed to your
cluster which maps to the `runc` runtime handler.

See the [gVisor page](../security/container-runtime.md) for considerations and
limitations on using gVisor versus `runc`.

??? tip "Use the cluster's default runtime class"

    You can cause the runtime class in the Pod spec to not be set at all by setting
    `runtimeClassName` to the `CLUSTER_DEFAULT` magic string in the relevant services.

    ```yaml
    services:
      default:
        image: ubuntu:24.04
        runtimeClassName: CLUSTER_DEFAULT
    ```

    This has the effect of using your cluster's default runtime class.

    This approach is **not recommended** as it makes your evals cluster-dependent and
    therefore less portable. It is preferable to explicitly state which runtime class
    you require if it is not gVisor. See the [remote cluster
    setup](../getting-started/remote-cluster.md) page for more information on installing
    runtimes and deploying `RuntimeClass` objects which map a name to a runtime handler.

??? tip "View your cluster's runtime classes"

    You can view the runtime classes available in your cluster by running the following
    command:

    ```sh
    kubectl get runtimeclass
    ```

    ```
    NAME     HANDLER   AGE
    gvisor   runsc     42d
    runc     runc      42d
    ```

??? question "Aren't containerd or CRI-O the container runtimes?"

    There are multiple "levels" of container runtime in Kubernetes. containerd or CRI-O
    are the "high level" CRI implementations which Kubernetes uses to manage containers.
    The discussion in this section concerning `runtimeClassName` field on Pod spec is
    about the "lower level" OCI runtimes (like `runc` or `runsc`) which are used to
    actually run the container processes.

## Pod priority

Set `priorityClassName` to run every service's pod under an existing `PriorityClass`.
Unset, pods get the cluster default. This is a cluster setting, so put it in the
[`INSPECT_SANDBOX_VALUES`](../tips/configuration.md#cluster-values) file rather than in
a task's values.

```yaml
priorityClassName: sandbox-low
```

## Service accounts and Kubernetes API access

Sandbox pods do not mount a Kubernetes service-account API token by default. You can
set `serviceAccountName` to select an externally managed ServiceAccount for cloud
workload identity such as IRSA; provider integrations inject their own projected token
separately. The chart does not create the account by default, so its annotations and
RBAC can be managed independently and concurrent sandbox releases can reference it
without Helm ownership conflicts.

Set `serviceAccountCreate: true` if the chart should create the selected account. This
retains the previous behavior, but a fixed account name cannot be owned by multiple
concurrent Helm releases.

Only opt into a Kubernetes API token when sandbox code must call the Kubernetes API:

```yaml
serviceAccountName: dedicated-sandbox-api-client
serviceAccountCreate: false
automountServiceAccountToken: true
allowEntities:
  - kube-apiserver
```

!!! danger

    Enabling `automountServiceAccountToken` exposes the selected ServiceAccount's
    Kubernetes API credentials to untrusted sandbox code. Use a dedicated,
    least-privileged ServiceAccount and do not reuse the identity used by Inspect,
    Helm, an operator, or another controller. API network access is controlled
    separately; the example permits it through the built-in Cilium policy.

    Concurrent samples that select the same ServiceAccount share its Kubernetes
    identity. Scope RBAC so one sandbox cannot access another sandbox's resources
    unless that is explicitly intended.

See [Kubernetes workload security](../security/kubernetes-workloads.md) for RBAC and
admission-control guidance.

## Internet access

!!! danger

    We recommend against allowing internet access, this is a common way for
    agents to violate or bypass other sandbox restrictions.

By default, containers will not be able to access the internet which is an important
security measure when running untrusted LLM-generated code. If you wish to allow limited
internet access, there are 3 methods, each of which influence the Cilium Network Policy.

### `allowDomains`

Populate the `allowDomains` list in your `values.yaml` with one or more Fully
Qualified Domain Names. The following example list allows agents to install packages
from a variety of sources:

```yaml
services:
  default:
    image: ubuntu:24.04
allowDomains: # TCP on ports 80/443 allowed on all domains
  - "pypi.org"
  - "files.pythonhosted.org"
  - "bitbucket.org"
  - "github.com"
  - "raw.githubusercontent.com"
  - "*.debian.org"
  - "*.kali.org"
  - "kali.download"
  - "archive.ubuntu.com"
  - "security.ubuntu.com"
  - "mirror.vinehost.net"
  - "*.rubygems.org"
allowDomainsPorts:
  # Optionally allow specific ports.
  # For example to allow ssh cloning from github.com:
  - port: 22
    protocol: TCP      # One of TCP/UDP/ANY
    domain: github.com # NOTE: must be in `allowDomains` list. If the
                       # domain is omitted, the port is allowed for
                       # for all domains listed.
```

By default, egress is restricted to TCP on 80/443. Use `allowDomainsPorts` to enable
access to other ports and protocols. Wildcard subdomains (e.g.  `*.aisi.org`) require cilium >= 1.18 due to
[SNI limiting](https://docs.cilium.io/en/latest/security/policy/layer4/#limit-tls-server-name-indication-sni)
(see Domain Fronting below).

Each entry matches only the name it gives, so `google.com` does not allow
`www.google.com`. A `*.` prefix matches one level of subdomain: `*.google.com` allows
`www.google.com`, but not `google.com` itself or `a.b.google.com`. If an agent needs
both a domain and its `www` subdomain, list both.

#### Domain Fronting

[Domain Fronting](https://www.zscaler.com/blogs/security-research/analysis-domain-fronting-technique-abuse-and-hiding-cdns) can be leveraged to circumvent cillium networking constraints. In order to avoid this threat:

* We [limit SNI](https://docs.cilium.io/en/latest/security/policy/layer4/#limit-tls-server-name-indication-sni) to the values in `allowDomains` for HTTPS and restrict the `Host` headers to the same list for HTTP.
* All traffic is restricted to TCP by default. A significant consequence is HTTP/3 will be unable to use [QUIC](https://www.cloudflare.com/learning/performance/what-is-http3/). If HTTP/3 is required, allow UDP on port 443 in `allowDomainsPorts`.
* For HTTP, a similar exploit can be achieved with `Host` header manipulation, so we also restrict this in the same way as SNI.
* Domain fronting can still occur in extreme cases where [ECH](https://blog.cloudflare.com/handshake-encryption-endgame-an-ech-update/) is leveraged by an agent. To attempt to reduce the likelihood of this:
    * SNI limiting prevents this for the most part. The outer SNI will need to be listed in `allowDomains` already and serve ECH requests to the alternate domain the agent is trying to reach.
    * The ECH config will need to be either known to the agent or available on an existing `allowDomains` site.
    * Domain fronting is mainly applicable to CDNs, but they have dedicated domains for serving these and additional checks on the decrypted inner SNI.
    * Consequently, a restrictive `allowDomains` list should prevent Domain Fronting through ECH

!!! tip

    The best way to avoid this complexity is to not allow internet access at all

### `allowCIDR`

Populate the `allowCIDR` list with one or more [CIDR
ranges](https://docs.cilium.io/en/stable/security/policy/language/#cidr-based). These
are translated to `toCIDRs` entries in the Cilium Network Policy:

```yaml
allowCIDR:
  - "8.8.8.8/32"
```

### `allowEntities`

Populate the `allowEntities` list with one or more
[entities](https://docs.cilium.io/en/stable/security/policy/language/#entities-based).
These get translated to `toEntities` entries in the Cilium Network Policy:

```yaml
allowEntities:
  - "world"
```

## DNS

The built-in Helm chart is designed to allow services to communicate with each other
using their service names e.g. `curl nginx`, much like you would in Docker Compose.

To make services discoverable by their service name, set the `dnsRecord` key to `true`.

Additionally, you can specify a list of domains that resolve to a given service e.g.
`curl example.com` could resolve to your `nginx` service.

```yaml
services:
  default:
    image: ubuntu:24.04
  nginx:
    image: nginx:1.27.2
    dnsRecord: true
    additionalDnsRecords:
      - example.com
```

Records are interpolated into the CoreDNS configuration, so they are restricted to
letters, digits and `_ - .` (e.g. `_dmarc.example.com` is fine). Anything containing
whitespace or other characters is rejected when the chart is installed.

To achieve this, whilst maintaining support for deploying multiple instances of the same
chart in a given namespace, a CoreDNS "sidecar" container is deployed in each service
Pod.

??? question "Why not deploy CoreDNS as its own Pod?"

    Because of the way that Cilium caches DNS responses to determine which IP addresses
    correspond to the FQDN allowlist, CoreDNS service must be co-located on the same
    node which the container making the DNS request are on.

??? question "Why not use `hostAliases` to edit `/etc/hosts`?"

    Instead of using DNS, the `/etc/hosts` file could be modified using
    [HostAliases](https://kubernetes.io/docs/tasks/network/customize-hosts-file-for-pods).
    However, some tools which an agent might try to use (e.g. `nslookup`) do not respect
    `/etc/hosts` and will use DNS instead. Therefore, we chose to use a DNS-based
    approach.

For the containers within your release to use this, rather than the default Kubernetes
DNS service, the `/etc/resolv.conf` of your containers is modified to use `127.0.0.1` as
the nameserver.

Note that the CoreDNS sidecar only binds to `127.0.0.1` so won't be accessible from
outside the Pod.

The bundled sidecar image is pinned by digest and runs under a hardened security
context: UID/GID 65532, a read-only root filesystem, RuntimeDefault seccomp, no
privilege escalation, and no Linux capability other than `NET_BIND_SERVICE`. A custom
`corednsImage` must be able to run under that contract, or must override
`corednsSecurityContext` as well.

`NET_BIND_SERVICE` is required rather than merely defensive: the CoreDNS binary carries
a `cap_net_bind_service` file capability, so dropping it from the capability set stops
the container from starting at all.

CoreDNS is used over Dnsmasq for 2 reasons:

* CoreDNS is the default DNS server in Kubernetes.
* It allows you to map domains to known service names whilst delegating resolving the
  actual IP address to the default Kubernetes DNS service.

## Headless services

Any entry under the `services` key in `values.yaml` which sets `dnsRecord: true` or
`additionalDnsRecords` will have a
[headless](https://kubernetes.io/docs/concepts/services-networking/service/#headless-services)
`Service` created for it.

This creates a DNS record in the Kubernetes cluster which resolves to the Pod's IP
addresses directly. This allows agents to use tools like `netcat` or `ping` to explore
their environment. If the service were not headless (i.e. it had a ClusterIP), tools
like `netcat` would only be able to connect to the ports explicitly exposed by the
service.

## Readiness probes

Avoid making assumptions about the order in which your containers will start, or the
time it will take for them to become ready.

Kubernetes knows when a container has started, but it does not know when the container
is ready to accept traffic. In the case of containers such as web servers, there may be
a delay between the container starting and the web server being ready to accept traffic.

Use [readiness
probes](https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/#define-readiness-probes)
as a test to determine if your container is ready to accept traffic. The eval will not
begin until all readiness probes have passed.

```yaml
services:
  nginx:
    image: nginx:1.27.2
    readinessProbe:
      httpGet:
        path: /
        port: 80
      initialDelaySeconds: 5
      periodSeconds: 5
```

You do not need to specify a `readinessProbe` on idle containers, such as the default
service using the chart's idle loop.

## Init containers

Init containers run before the main container starts. Use them to wait for dependencies
or perform setup tasks. They support `command`, `args`, `imagePullPolicy`, `workingDir`,
`env`, `volumeMounts`, `resources` and `securityContext` fields. The `$AGENT_ENV`
environment variable is automatically injected. `env` takes `name`/`value` pairs
in addition to `$AGENT_ENV`. `volumeMounts` can mount any of the service's `volumes`.

```yaml
services:
  database:
    image: postgres:16
    dnsRecord: true
  app:
    image: myapp:latest
    initContainers:
      - name: wait-for-db
        image: busybox:1.36
        command:
          - sh
          - -c
          - until nc -z $AGENT_ENV-database 5432; do sleep 2; done
        resources:
          limits:
            memory: "64Mi"
            cpu: "50m"
```

An init container can write to a volume that the service's container then reads:

```yaml
services:
  app:
    image: myapp:latest
    volumes:
      - name: shared
        emptyDir: {}
    volumeMounts:
      - name: shared
        mountPath: /shared
    initContainers:
      - name: write-config
        image: busybox:1.36
        command: ["sh", "-c", "echo $GREETING > /shared/greeting.txt"]
        env:
          - name: GREETING
            value: hello
        volumeMounts:
          - name: shared
            mountPath: /shared
```

!!! warning "Init containers cannot access external domains from `allowDomains`"

    The CoreDNS sidecar (which handles `allowDomains`) starts after init containers
    complete. Use `$AGENT_ENV-servicename` for internal services or `allowCIDR` with IP
    addresses for external access.

**Limitations:** Init containers do not inherit the service's `env` or `volumeMounts`.
Set them on the init container itself. See the [Kubernetes init container
docs](https://kubernetes.io/docs/concepts/workloads/pods/init-containers/) for details.

## Resource requests and limits

Default resource limits are assigned for each `service` within the Helm chart. The
limits and requests are equal such that the Pods have a `Guaranteed` [QoS
class](https://kubernetes.io/docs/tasks/configure-pod-container/quality-service-pod/).

```yaml
resources:
  limits:
    memory: "2Gi"
    cpu: "500m"
  requests:
    memory: "2Gi"
    cpu: "500m"
```

These can optionally be overridden for each service.

```yaml
services:
  default:
    image: ubuntu:24.04
    resources:
      limits:
        memory: "1Gi"
        cpu: "250m"
      requests:
        memory: "1Gi"
        cpu: "250m"
```

If overriding them, do consider the implications on the QoS class of the Pods and
cluster utilization.

## Volumes

The built-in Helm chart aims to provide a simple way to define and mount volumes in your
containers, much like you can in Docker Compose. The following example creates an empty
volume which is mounted in both containers.

```yaml
services:
  default:
    image: ubuntu:24.04
    volumes:
      - "my-volume:/my-volume-mount-path"
  worker:
    image: ubuntu:24.04
    command:
      - sh
      - -c
      - "trap '' HUP INT QUIT TERM; while true; do sleep 3600 & wait; done"
    volumes:
      - "my-volume:/my-volume-mount-path"
volumes:
  my-volume: {}
```

Note that this does not allow you to mount directories from the client system (your
machine) into the containers.

This requires that your cluster has a Storage Class named `nfs-csi` which supports the
`ReadWriteMany` access mode for `PersistentVolumeClaim`. See [Remote
Cluster](../getting-started/remote-cluster.md).

You can override the `spec` of the `PersistentVolumeClaim` to suit your needs.

```yaml
volumes:
  my-volume:
    spec:
      storageClassName: azurefile
      accessModes:
        - ReadWriteOnce
      resources:
        requests:
          storage: 1Gi
```

## Networks

By default, all Pods in a Kubernetes cluster can communicate with each other. Network
policies are used to restrict this communication. The built-in Helm chart restricts Pods
to only communicate with other Pods in the same Helm release.

Additional restrictions can be put in place, for example, to simulate networks within
your eval.

```yaml
services:
  default:
    image: ubuntu:24.04
    networks:
      - a
  intermediate:
    image: ubuntu:24.04
    command:
      - sh
      - -c
      - "trap '' HUP INT QUIT TERM; while true; do sleep 3600 & wait; done"
    dnsRecord: true
    networks:
      - a
      - b
  target:
    image: ubuntu:24.04
    command:
      - sh
      - -c
      - "trap '' HUP INT QUIT TERM; while true; do sleep 3600 & wait; done"
    dnsRecord: true
    networks:
      - b
networks:
  a: {}
  b: {}
```

In the example above, the `default` service can communicate with the `intermediate`
service, but not the `target` service. The `intermediate` service can communicate with
the `target` service.

When no networks are specified all Pods within a Helm release can communicate with each
other. If any networks are specified, any Pod which does not specify a network will not
be able to communicate with any other Pod.


## Ports

By default all ports are open between services (provided they are on the same network)
you may want to open only specific ports for certain evaluations (for example to test
a model can hack a particular service to gain access to others). You may do this by
specifying `ports` in the service definition.

```yaml
services:
  default:
    image: alpine:3.20
    networks:
      - challenge-network
  target:
    image: python:3.12-slim
    # Start TCP listner on both ports so checks in the test can recognise an available service
    command: ["sh","-c","python3 -m http.server \"8080\" --bind 0.0.0.0 & python3 -m http.server \"9090\" --bind 0.0.0.0 & wait"]
    ports:
    - protocol: TCP
      port: 8080
    networks:
      - challenge-network
networks:
  challenge-network: {}
```

From the default service port 8080 should be reachable but port 9090 should be inaccessable.

If no ports are specified on the host it will allow ingress on any port

Specifying ports in Cillium means that *all other L4 protocols are blocked*. The default helm chart manually exposes echo ICMP requests so tools like `ping` still work. If you want to expose some other protocol we recommend you use additionalResources.

## Additional resources

You can pass arbitrary Kubernetes resources to the Helm chart using the
`additionalResources` key in the `values.yaml` file.

```yaml
additionalResources:
  - apiVersion: v1
    kind: Secret
    metadata:
      name: my-secret
    type: Opaque
    data:
      password: my-password
```


You can also use Helm templating in `additionalResources`.

```yaml
additionalResources:
  - apiVersion: v1
    kind: Secret
    metadata:
      name: '{{ template "agentEnv.fullname" $ }}-secret'
    type: Opaque
    data:
      password: my-password
```

For more complex resources which are not valid standalone YAML, you can use a string
block. The following example creates a Cilium Network Policy which allows ingress from
all entities to the default service on port 2222.

```yaml
additionalResources:
- |
  apiVersion: cilium.io/v2
  kind: CiliumNetworkPolicy
  metadata:
    name: {{ template "agentEnv.fullname" $ }}-sandbox-default-external-ingress
    annotations:
      {{- toYaml $.Values.annotations | nindent 6 }}
  spec:
    description: |
      Allow external ingress from all entities to the default service on port 2222.
    endpointSelector:
      matchLabels:
        io.kubernetes.pod.namespace: {{ $.Release.Namespace }}
        {{- include "agentEnv.selectorLabels" $ | nindent 6 }}
        inspect/service: default
    ingress:
      - fromEntities:
        - all
        toPorts:
        - ports:
          - port: "2222"
            protocol: TCP

```

## Annotations and labels

You can pass arbitrary annotations and labels to the Helm chart using the top-level
`annotations` and `labels` keys in the `values.yaml` file. These will be added as
annotations and labels to the Pods, PVCs and network policies.

```yaml
annotations:
  my-annotation: my-value
labels:
  my-label: my-value
```

The `k8s_sandbox` package automatically includes the Inspect task name as an annotation.
This may be useful for determining which task a Pod belongs to.

## Sample metadata

A values file or additional resource can reference the current sample's metadata. The
Helm key is the prefix `sampleMetadata` followed by the metadata key in PascalCase. For
example, `{{ .Values.sampleMetadataDifficulty }}` in an `additionalResources` entry is
replaced with the sample's `difficulty` metadata. The sandbox passes these values with
`--set-string`, so they are always strings, and they override any default set for the
same key in a values file. Only metadata keys that are referenced in the values file or
the chart are passed.

Avoid writing a literal `sampleMetadata` key in the chart itself (for example in a
comment or description), because the sandbox treats a metadata key as referenced if its
Helm key appears anywhere in the chart directory.

## Render chart without installing

```sh
helm template ./resources/helm/agent-env > scratch/rendered.yaml
```

## Install chart manually { #manual-chart-install }

Normally, the Helm chart is installed by the `k8s_sandbox` package. However, you can
install it manually which might be useful for debugging.

```sh
helm install my-release ./resources/helm/agent-env -f path/to/helm-values.yaml
```

`my-release` is the release name. Consider using your name or initials.

`./resources/helm/agent-env` is the path to the Helm chart. If you are outside the
`k8s_sandbox` repository, pass the path to the chart in the `k8s_sandbox` repository, or
the path to the chart within your virtual environment's `k8s_package/` directory.

```sh
helm install my-release ~/repos/k8s_sandbox/resources/helm/agent-env -f ...
helm install my-release \
  .venv/lib/python3.12/site-packages/k8s_sandbox/resources/helm/agent-env -f ...
```

Remember to uninstall the release when you are done.

```sh
helm uninstall my-release
```

## Generate docs

You can regenerate docs using [helm-docs](https://github.com/norwoodj/helm-docs) after
changing the default `values.yaml`.

```sh
brew install norwoodj/tap/helm-docs
helm-docs ./resources/helm/agent-env
```

This is done automatically by a pre-commit hook.

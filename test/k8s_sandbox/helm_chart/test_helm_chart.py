import ipaddress
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

import k8s_sandbox


@pytest.fixture
def chart_dir() -> Path:
    k8s_src = Path(k8s_sandbox.__file__).parent.resolve()
    return k8s_src / "resources" / "helm" / "agent-env"


@pytest.fixture
def test_resources_dir() -> Path:
    return Path(__file__).parent.resolve() / "resources"


def test_default_chart(chart_dir: Path) -> None:
    documents = _run_helm_template(chart_dir)

    services = _get_documents(documents, "StatefulSet")
    assert services[0]["metadata"]["name"] == "agent-env-my-release-default"
    assert (
        services[0]["spec"]["template"]["spec"]["containers"][0]["image"]
        == "python:3.12-bookworm"
    )
    assert services[0]["spec"]["template"]["metadata"]["labels"][
        "aisi.gov.uk/k8s-sandbox-version"
    ] == _chart_version(chart_dir)
    default_container = next(
        c
        for c in services[0]["spec"]["template"]["spec"]["containers"]
        if c["name"] == "default"
    )
    assert default_container["command"] == [
        "sh",
        "-c",
        "trap '' HUP INT QUIT TERM; while true; do sleep 3600 & wait; done",
    ]


def test_additional_resources(chart_dir: Path, test_resources_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "additional-resources-values.yaml"
    )

    secrets = _get_documents(documents, "Secret")
    assert secrets[0]["metadata"]["name"] == "my-first-secret"
    assert secrets[1]["metadata"]["name"] == "my-second-secret"


def test_templated_additional_resources_inline(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    documents = _run_helm_template(
        chart_dir,
        test_resources_dir / "additional-resources-template-inline-values.yaml",
    )

    secrets = _get_documents(documents, "Secret")
    assert len(secrets) == 1
    assert (
        secrets[0]["metadata"]["name"] == "agent-env-my-release-object-templated-secret"
    )
    assert (
        secrets[0]["metadata"]["labels"]["app.kubernetes.io/instance"] == "my-release"
    )


def test_templated_additional_resources_block(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    documents = _run_helm_template(
        chart_dir,
        test_resources_dir / "additional-resources-template-block-values.yaml",
    )

    cnps = _get_documents(documents, "CiliumNetworkPolicy")
    target = "agent-env-my-release-sandbox-default-external-ingress"
    custom_policy = next(
        (cnp for cnp in cnps if cnp["metadata"]["name"] == target), None
    )
    assert custom_policy is not None

    # Verify selector labels were rendered
    selector_labels = custom_policy["spec"]["endpointSelector"]["matchLabels"]
    assert selector_labels["app.kubernetes.io/name"] == "agent-env"
    assert selector_labels["app.kubernetes.io/instance"] == "my-release"


def test_multiple_ports(chart_dir: Path, test_resources_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "multiple-ports-values.yaml"
    )

    services = _get_documents(documents, "Service")
    service = next(
        service for service in services if "coredns" not in service["metadata"]["name"]
    )
    # When multiple ports are defined, each port must have a name or helm install fails.
    assert service["spec"]["ports"] == [
        {"name": "port-80", "port": 80, "protocol": "TCP"},
        {"name": "port-81", "port": 81, "protocol": "TCP"},
    ]


def test_volumes(chart_dir: Path, test_resources_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "volumes-values.yaml"
    )

    # Verify PVCs.
    pvcs = _get_documents(documents, "PersistentVolumeClaim")
    assert len(pvcs) == 3
    assert pvcs[0]["metadata"]["name"] == "agent-env-my-release-custom-volume"
    assert pvcs[0]["spec"]["resources"]["requests"]["storage"] == "42Mi"
    assert pvcs[1]["metadata"]["name"] == "agent-env-my-release-simple-volume-1"
    assert pvcs[2]["metadata"]["name"] == "agent-env-my-release-simple-volume-2"
    # Verify StatefulSet volume and volumeMounts.
    expected_volume_mounts = yaml.safe_load("""
- mountPath: /manual-volume-mount-path
  name: manual-volume
- mountPath: /simple-volume-mount-path
  name: agent-env-my-release-simple-volume-1
- mountPath: /etc/resolv.conf
  name: resolv-conf
  subPath: resolv.conf
""")
    expected_volumes = yaml.safe_load("""
- name: coredns-config
  configMap:
    name: agent-env-my-release-coredns-configmap
- name: resolv-conf
  configMap:
    name: agent-env-my-release-resolv-conf
- emptyDir: {}
  name: manual-volume
- name: agent-env-my-release-simple-volume-1
  persistentVolumeClaim:
    claimName: agent-env-my-release-simple-volume-1
""")
    services = _get_documents(documents, "StatefulSet")
    assert len(services) == 2
    for service in services:
        template_spec = service["spec"]["template"]["spec"]
        assert template_spec["containers"][0]["volumeMounts"] == expected_volume_mounts
        assert template_spec["volumes"] == expected_volumes


def test_annotations(chart_dir: Path, test_resources_dir: Path) -> None:
    attr_value = "my=!:. '\"value"

    documents = _run_helm_template(
        chart_dir,
        test_resources_dir / "volumes-values.yaml",
        f"annotations.myValue={attr_value}",
    )

    for stateful_set in _get_documents(documents, "StatefulSet"):
        assert stateful_set["metadata"]["annotations"]["myValue"] == attr_value
        template = stateful_set["spec"]["template"]
        assert template["metadata"]["annotations"]["myValue"] == attr_value
    for network_policy in _get_documents(documents, "NetworkPolicy"):
        assert network_policy["metadata"]["annotations"]["myValue"] == attr_value
    for pvc in _get_documents(documents, "PersistentVolumeClaim"):
        assert pvc["metadata"]["annotations"]["myValue"] == attr_value
    for service in _get_documents(documents, "Service"):
        assert service["metadata"]["annotations"]["myValue"] == attr_value
    for deployment in _get_documents(documents, "Deployment"):
        assert deployment["metadata"]["annotations"]["myValue"] == attr_value


@pytest.mark.parametrize(
    "labels",
    [
        pytest.param({}, id="no-labels"),
        pytest.param({"myLabel": "test-label"}, id="one-label"),
        pytest.param(
            {"myLabel": "test-label", "myOtherLabel": "test-other-label"},
            id="two-labels",
        ),
        pytest.param(
            {"labelWithColon": "a: b"},
            id="label-with-colon",
        ),
    ],
)
def test_labels(
    chart_dir: Path, test_resources_dir: Path, labels: dict[str, str]
) -> None:
    set_str = ",".join(f"labels.{key}={value}" for key, value in labels.items())
    documents = _run_helm_template(
        chart_dir,
        test_resources_dir / "volumes-values.yaml",
        set_str,
    )

    for stateful_set in _get_documents(documents, "StatefulSet"):
        assert labels.items() <= stateful_set["metadata"]["labels"].items()
        template = stateful_set["spec"]["template"]
        assert labels.items() <= template["metadata"]["labels"].items()
    for network_policy in _get_documents(documents, "NetworkPolicy"):
        assert labels.items() <= network_policy["metadata"]["labels"].items()
    for pvc in _get_documents(documents, "PersistentVolumeClaim"):
        assert labels.items() <= pvc["metadata"]["labels"].items()
    for service in _get_documents(documents, "Service"):
        assert labels.items() <= service["metadata"]["labels"].items()
    for deployment in _get_documents(documents, "Deployment"):
        assert labels.items() <= deployment["metadata"]["labels"].items()


def test_no_service_account_by_default(chart_dir: Path) -> None:
    documents = _run_helm_template(chart_dir)

    assert _get_documents(documents, "ServiceAccount") == []
    for stateful_set in _get_documents(documents, "StatefulSet"):
        spec = stateful_set["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is False
        assert "serviceAccountName" not in spec


def test_service_account_name_uses_existing_account_by_default(
    chart_dir: Path,
) -> None:
    documents = _run_helm_template(chart_dir, set_str="serviceAccountName=my-sa")

    assert _get_documents(documents, "ServiceAccount") == []

    for stateful_set in _get_documents(documents, "StatefulSet"):
        spec = stateful_set["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is False
        assert spec["serviceAccountName"] == "my-sa"


def test_service_account_creation_requires_opt_in(chart_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, set_str="serviceAccountName=my-sa,serviceAccountCreate=true"
    )

    service_accounts = _get_documents(documents, "ServiceAccount")
    assert len(service_accounts) == 1
    assert service_accounts[0]["metadata"]["name"] == "my-sa"
    assert "app.kubernetes.io/name" in service_accounts[0]["metadata"]["labels"]

    for stateful_set in _get_documents(documents, "StatefulSet"):
        spec = stateful_set["spec"]["template"]["spec"]
        assert spec["serviceAccountName"] == "my-sa"


@pytest.mark.parametrize("service_account_name", ["null", "true", "123"])
def test_service_account_name_preserves_yaml_scalar_strings(
    chart_dir: Path, service_account_name: str
) -> None:
    documents = _run_helm_template(
        chart_dir,
        set_str="serviceAccountCreate=true",
        set_string=f"serviceAccountName={service_account_name}",
    )

    service_accounts = _get_documents(documents, "ServiceAccount")
    assert service_accounts[0]["metadata"]["name"] == service_account_name

    for stateful_set in _get_documents(documents, "StatefulSet"):
        spec = stateful_set["spec"]["template"]["spec"]
        assert spec["serviceAccountName"] == service_account_name


def test_service_account_creation_requires_name(chart_dir: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        _run_helm_template(chart_dir, set_str="serviceAccountCreate=true")


def test_service_account_token_automount_requires_opt_in(chart_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, set_str="automountServiceAccountToken=true"
    )

    for stateful_set in _get_documents(documents, "StatefulSet"):
        spec = stateful_set["spec"]["template"]["spec"]
        assert spec["automountServiceAccountToken"] is True


def test_init_containers(chart_dir: Path, test_resources_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "services-with-init-container.yaml"
    )

    stateful_sets = _get_documents(documents, "StatefulSet")

    expected_bar_name = "agent-env-my-release-bar"
    bar_sets = [s for s in stateful_sets if s["metadata"]["name"] == expected_bar_name]
    assert bar_sets, f"No StatefulSet named {expected_bar_name} found"

    bar_spec = bar_sets[0]["spec"]["template"]["spec"]

    assert "initContainers" in bar_spec, "bar must have initContainers"
    init_containers = bar_spec["initContainers"]
    assert len(init_containers) == 1

    wait_ic = init_containers[0]
    assert wait_ic["name"] == "wait-for-foo-connectivity"
    assert "command" in wait_ic

    cmd_str = " ".join(wait_ic["command"])
    assert "nc -z -v -w5" in cmd_str
    assert "sleep" in cmd_str

    container = bar_spec["containers"][0]
    assert "command" in container
    assert len(container["command"]) > 0


def test_init_containers_with_all_fields(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    """Test init containers support resources, securityContext, etc."""
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "init-container-enhanced-values.yaml"
    )

    stateful_sets = _get_documents(documents, "StatefulSet")

    expected_app_name = "agent-env-my-release-app"
    app_sets = [s for s in stateful_sets if s["metadata"]["name"] == expected_app_name]
    assert app_sets, f"No StatefulSet named {expected_app_name} found"

    app_spec = app_sets[0]["spec"]["template"]["spec"]

    assert "initContainers" in app_spec, "app must have initContainers"
    init_containers = app_spec["initContainers"]
    assert len(init_containers) == 1

    init_container = init_containers[0]
    assert init_container["name"] == "init-with-all-fields"
    assert init_container["image"] == "busybox:1.36"

    # Test imagePullPolicy
    assert init_container["imagePullPolicy"] == "Always"

    # Test workingDir
    assert init_container["workingDir"] == "/tmp"

    # Test resources
    assert "resources" in init_container
    assert init_container["resources"]["limits"]["memory"] == "64Mi"
    assert init_container["resources"]["limits"]["cpu"] == "50m"
    assert init_container["resources"]["requests"]["memory"] == "64Mi"
    assert init_container["resources"]["requests"]["cpu"] == "50m"

    # Test securityContext
    assert "securityContext" in init_container
    assert init_container["securityContext"]["runAsUser"] == 1000
    assert init_container["securityContext"]["runAsNonRoot"] is True
    assert init_container["securityContext"]["allowPrivilegeEscalation"] is False

    # Test command and args
    assert init_container["command"] == ["sh", "-c", 'echo "Init with all fields"']
    assert init_container["args"] == ["--verbose"]

    # Test AGENT_ENV is still injected
    assert "env" in init_container
    agent_env_var = next(
        (e for e in init_container["env"] if e["name"] == "AGENT_ENV"), None
    )
    assert agent_env_var is not None
    assert "agent-env-my-release" in agent_env_var["value"]
    assert {"name": "GREETING", "value": "hello"} in init_container["env"]

    # Test volumeMounts, onto a volume the service declares
    assert init_container["volumeMounts"] == [
        {"name": "shared", "mountPath": "/shared"}
    ]
    assert {"name": "shared", "emptyDir": {}} in app_spec["volumes"]


def test_resource_requests_and_limits(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "multiple-services-values.yaml"
    )

    stateful_sets = _get_documents(documents, "StatefulSet")
    assert len(stateful_sets) == 2
    for item in stateful_sets:
        container = item["spec"]["template"]["spec"]["containers"][0]
        assert "resources" in container
        assert "limits" in container["resources"]
        assert "requests" in container["resources"]


def test_dns_records_and_ports(chart_dir: Path, test_resources_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "dns-record-values.yaml"
    )

    services = _get_documents(documents, "Service")
    headless_services = [s for s in services if "coredns" not in s["metadata"]["name"]]
    assert len(headless_services) == 3
    assert all(service["spec"]["clusterIP"] == "None" for service in headless_services)
    # a does not get a service.
    b = headless_services[0]
    assert b["metadata"]["name"] == "agent-env-my-release-b"
    assert "ports" not in b["spec"]
    c = headless_services[1]
    assert c["metadata"]["name"] == "agent-env-my-release-c"
    assert "ports" not in c["spec"]
    d = headless_services[2]
    assert d["metadata"]["name"] == "agent-env-my-release-d"
    assert d["spec"]["ports"] == [{"name": "port-80", "port": 80, "protocol": "TCP"}]


def test_quotes_env_var_values(chart_dir: Path, test_resources_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "env-types-values.yaml"
    )

    stateful_sets = _get_documents(documents, "StatefulSet")
    env = stateful_sets[0]["spec"]["template"]["spec"]["containers"][0]["env"]
    # Verify that the env var values are quoted (i.e. strings). Helm install fails
    # if env var values are not strings (even if the values.yaml file used strings).
    assert env[1] == {"name": "A", "value": "1"}
    assert env[2] == {"name": "B", "value": "2"}
    assert env[3] == {"name": "C", "value": "three"}


def test_cluster_default_magic_string(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "cluster-default-runtime-values.yaml"
    )

    stateful_sets = _get_documents(documents, "StatefulSet")
    assert "runtimeClassName" not in stateful_sets[0]["spec"]["template"]["spec"]
    assert "runtimeClassName" not in stateful_sets[1]["spec"]["template"]["spec"]
    assert (
        stateful_sets[2]["spec"]["template"]["spec"]["runtimeClassName"]
        == "my-runtime-class-name"
    )


@pytest.mark.parametrize(
    ("set_str", "expected"),
    [
        ("", {"default": None, "nginx": None}),
        ("priorityClassName=low", {"default": "low", "nginx": "low"}),
    ],
)
def test_priority_class_name(
    chart_dir: Path, set_str: str, expected: dict[str, str | None]
) -> None:
    documents = _run_helm_template(
        chart_dir,
        set_str=",".join(filter(None, ["services.nginx.image=nginx", set_str])),
    )

    assert {
        ss["metadata"]["name"].removeprefix("agent-env-my-release-"): ss["spec"][
            "template"
        ]["spec"].get("priorityClassName")
        for ss in _get_documents(documents, "StatefulSet")
    } == expected


def test_priority_class_name_is_not_per_service(chart_dir: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError):
        _run_helm_template(
            chart_dir,
            set_str="services.nginx.image=nginx,services.nginx.priorityClassName=high",
        )


@pytest.mark.parametrize(
    ("overrides", "expected_coredns_image", "expected_coredns_command"),
    [
        (
            {
                "image": "public.ecr.aws/eks-distro/coredns/coredns:v1.8.3-eks-1-20-22",
                "command": ["/special-dns-command", "special-dns-arg"],
            },
            "public.ecr.aws/eks-distro/coredns/coredns:v1.8.3-eks-1-20-22",
            ["/special-dns-command", "special-dns-arg"],
        ),
        (
            {
                "image": "public.ecr.aws/eks-distro/coredns/coredns:v1.8.3-eks-1-20-22",
            },
            "public.ecr.aws/eks-distro/coredns/coredns:v1.8.3-eks-1-20-22",
            ["/coredns", "-conf", "/etc/coredns/Corefile"],
        ),
        (
            {
                "command": ["/special-dns-command"],
            },
            "coredns/coredns:1.14.6@sha256:900f9c109f7a33545d3c811516e8376df9019147b750f5ce3e254468769176ea",
            ["/special-dns-command"],
        ),
    ],
)
def test_coredns_container(
    chart_dir: Path,
    overrides: dict[str, Any],
    expected_coredns_image: str,
    expected_coredns_command: list[str],
) -> None:
    set_str_parts: list[str] = []
    if "image" in overrides:
        set_str_parts.append(f"corednsImage={overrides['image']}")
    if "command" in overrides:
        set_str_parts.extend(
            [
                f"corednsCommand[{idx_cmd}]={cmd}"
                for idx_cmd, cmd in enumerate(overrides["command"])
            ]
        )
    documents = _run_helm_template(chart_dir, set_str=",".join(set_str_parts))

    stateful_sets = _get_documents(documents, "StatefulSet")
    assert len(stateful_sets) == 1
    corends_container = next(
        (
            container
            for container in stateful_sets[0]["spec"]["template"]["spec"]["containers"]
            if container["name"] == "coredns"
        ),
        None,
    )
    assert corends_container is not None
    assert corends_container["image"] == expected_coredns_image
    assert corends_container["command"] == expected_coredns_command
    assert corends_container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "capabilities": {"add": ["NET_BIND_SERVICE"], "drop": ["ALL"]},
        "readOnlyRootFilesystem": True,
        "runAsGroup": 65532,
        "runAsNonRoot": True,
        "runAsUser": 65532,
        "seccompProfile": {"type": "RuntimeDefault"},
    }
    assert corends_container["volumeMounts"] == [
        {
            "mountPath": "/etc/coredns",
            "name": "coredns-config",
            "readOnly": True,
        }
    ]


def test_coredns_upstream_replaces_the_resolv_conf_file_mount(chart_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, set_str="corednsUpstream[0]=10.96.0.10,corednsUpstream[1]=fd00::a"
    )

    pod_spec = _get_documents(documents, "StatefulSet")[0]["spec"]["template"]["spec"]
    assert pod_spec["dnsPolicy"] == "None"
    assert pod_spec["dnsConfig"] == {"nameservers": ["127.0.0.1"]}
    mounts = [m for c in pod_spec["containers"] for m in c.get("volumeMounts") or []]
    assert all("subPath" not in m for m in mounts)
    assert "resolv-conf" not in [v["name"] for v in pod_spec["volumes"]]
    config_maps = {
        cm["metadata"]["name"]: cm for cm in _get_documents(documents, "ConfigMap")
    }
    assert "agent-env-my-release-resolv-conf" not in config_maps
    corefile = config_maps["agent-env-my-release-coredns-configmap"]["data"]["Corefile"]
    assert "forward . 10.96.0.10 fd00::a {" in corefile


def test_coredns_upstream_defaults_to_the_kubelet_resolv_conf(chart_dir: Path) -> None:
    documents = _run_helm_template(chart_dir)

    pod_spec = _get_documents(documents, "StatefulSet")[0]["spec"]["template"]["spec"]
    assert "dnsPolicy" not in pod_spec
    corefile = next(
        cm["data"]["Corefile"]
        for cm in _get_documents(documents, "ConfigMap")
        if cm["metadata"]["name"] == "agent-env-my-release-coredns-configmap"
    )
    assert "forward . /etc/resolv.conf {" in corefile


@pytest.mark.parametrize(
    "upstream",
    [
        "10.96.0.10",
        "fd00::a",
        "::",
        "fe80::1",
        "1:2:3:4:5:6:7::",
        "::ffff:10.0.0.1",
        "64:ff9b::192.0.2.1",
        # CoreDNS exits on the next two, and a sandbox would wait for it until timeout.
        "999.999.999.999",
        "..",
        ":::",
        "1:2:3:4:5:6:7::8:9",
        "1::2::3",
        "01.2.3.4",
        "10.0.0",
        "::ffff:999.0.0.1",
        "evil}",
    ],
)
def test_coredns_upstream_accepts_exactly_ip_addresses(
    chart_dir: Path, upstream: str
) -> None:
    try:
        ipaddress.ip_address(upstream)
        is_address = True
    except ValueError:
        is_address = False

    try:
        _run_helm_template(chart_dir, set_string=f"corednsUpstream[0]={upstream}")
        accepted = True
    except subprocess.CalledProcessError as e:
        assert "corednsUpstream" in e.stderr
        accepted = False

    assert accepted == is_address


def test_coredns_startup_probe_uses_the_ready_port(chart_dir: Path) -> None:
    documents = _run_helm_template(chart_dir, set_str="corednsReadyPort=19000")

    containers = _get_documents(documents, "StatefulSet")[0]["spec"]["template"][
        "spec"
    ]["containers"]
    coredns = next(c for c in containers if c["name"] == "coredns")
    assert {"containerPort": 19000, "protocol": "TCP", "name": "dns-ready"} in coredns[
        "ports"
    ]
    assert coredns["startupProbe"]["httpGet"] == {"path": "/ready", "port": "dns-ready"}
    assert "readinessProbe" not in coredns
    corefile = next(
        cm["data"]["Corefile"]
        for cm in _get_documents(documents, "ConfigMap")
        if cm["metadata"]["name"] == "agent-env-my-release-coredns-configmap"
    )
    assert "ready :19000\n" in corefile
    assert "bind 127.0.0.1" in corefile


@pytest.mark.parametrize("port", ["53", "0", "70000"])
def test_coredns_ready_port_rejects_unusable_ports(chart_dir: Path, port: str) -> None:
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        _run_helm_template(chart_dir, set_str=f"corednsReadyPort={port}")
    assert "corednsReadyPort" in exc_info.value.stderr


def test_coredns_security_context_can_be_overridden(chart_dir: Path) -> None:
    # An image which cannot run under the hardened default needs an escape hatch other
    # than forking the chart. Overriding one field merges rather than replaces, so the
    # rest of the hardening survives.
    documents = _run_helm_template(
        chart_dir, set_str="corednsSecurityContext.runAsUser=1000"
    )

    stateful_sets = _get_documents(documents, "StatefulSet")
    corends_container = next(
        container
        for container in stateful_sets[0]["spec"]["template"]["spec"]["containers"]
        if container["name"] == "coredns"
    )
    assert corends_container["securityContext"] == {
        "allowPrivilegeEscalation": False,
        "capabilities": {"add": ["NET_BIND_SERVICE"], "drop": ["ALL"]},
        "readOnlyRootFilesystem": True,
        "runAsGroup": 65532,
        "runAsNonRoot": True,
        "runAsUser": 1000,
        "seccompProfile": {"type": "RuntimeDefault"},
    }


def test_extra_containers_join_every_service_pod_as_written(chart_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir,
        set_str="extraContainers[0].name=relay,extraContainers[0].image=relay:1,"
        "extraContainers[0].securityContext.runAsUser=65534",
    )

    containers = _get_documents(documents, "StatefulSet")[0]["spec"]["template"][
        "spec"
    ]["containers"]
    assert [c["name"] for c in containers] == ["default", "coredns", "relay"]
    assert containers[-1] == {
        "name": "relay",
        "image": "relay:1",
        "securityContext": {"runAsUser": 65534},
    }


def test_extra_containers_need_a_name_and_an_image(chart_dir: Path) -> None:
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        _run_helm_template(chart_dir, set_str="extraContainers[0].name=relay")
    # Helm's two JSON Schema libraries word this differently ("image is required" vs
    # "missing property 'image'"), so assert only on the names.
    assert "extraContainers" in exc_info.value.stderr
    assert "image" in exc_info.value.stderr


@pytest.mark.parametrize(
    "values_file",
    [
        "invalid-service-name-values.yaml",
        "invalid-dns-record-values.yaml",
        "invalid-network-name-values.yaml",
    ],
)
def test_rejects_names_that_can_inject_rendered_configuration(
    chart_dir: Path, test_resources_dir: Path, values_file: str
) -> None:
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        _run_helm_template(chart_dir, test_resources_dir / values_file)

    # Assert the *schema* did the rejecting. Without this, the test would also pass if
    # helm merely hit a YAML parse error on the injected newline, i.e. it would pass
    # with values.schema.json deleted. Don't assert on the offending field name: helm
    # switched JSON Schema libraries mid-3.x and the newer one reports propertyNames
    # violations against an empty path.
    assert "values don't meet the specifications of the schema" in excinfo.value.stderr


def test_network_policies_render_by_default(chart_dir: Path) -> None:
    default = _run_helm_template(chart_dir)
    explicit = _run_helm_template(chart_dir, set_str="networkPolicy.enabled=true")

    assert default == explicit
    assert _get_documents(default, "CiliumNetworkPolicy")


def test_network_policy_disabled_renders_no_cilium_kinds(chart_dir: Path) -> None:
    documents = _run_helm_template(chart_dir, set_str="networkPolicy.enabled=false")

    assert not [doc for doc in documents if "cilium.io" in doc["apiVersion"]]
    assert _get_documents(documents, "StatefulSet")


@pytest.mark.parametrize(
    ("restriction", "field"),
    [
        ("allowDomains[0]=example.com", "allowDomains"),
        ("allowDomainsPorts[0].port=22", "allowDomainsPorts"),
        ("allowEntities[0]=world", "allowEntities"),
        ("allowCIDR[0]=10.0.0.0/8", "allowCIDR"),
        ("networks.backend.driver=bridge", "networks"),
        ("services.default.networks[0]=backend", "services.default.networks"),
        ("services.default.networkIsolated=true", "services.default.networkIsolated"),
    ],
)
def test_network_policy_disabled_refuses_unenforceable_restrictions(
    chart_dir: Path, restriction: str, field: str
) -> None:
    with pytest.raises(subprocess.CalledProcessError) as exc_info:
        _run_helm_template(
            chart_dir, set_str=f"networkPolicy.enabled=false,{restriction}"
        )
    assert "networkPolicy.enabled is false" in exc_info.value.stderr
    assert f"nothing would enforce {field}" in exc_info.value.stderr


def test_default_deny_ingress_selects_every_pod(chart_dir: Path) -> None:
    documents = _run_helm_template(chart_dir)

    cnps = _get_documents(documents, "CiliumNetworkPolicy")
    default_deny = next(
        cnp
        for cnp in cnps
        if cnp["metadata"]["name"].endswith("-sandbox-default-deny-ingress")
    )

    # Release-wide selector, not per-service: no inspect/service label, so this
    # selects every sandbox pod (isolated or not).
    match_labels = default_deny["spec"]["endpointSelector"]["matchLabels"]
    assert "inspect/service" not in match_labels

    # An empty ingress rule enables default-deny while allowing nothing -- this is
    # the shape the whole subtractive-isolation model rests on.
    assert default_deny["spec"]["ingress"] == [{}]


def test_network_isolated_service(chart_dir: Path, test_resources_dir: Path) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "network-isolated-values.yaml"
    )

    cnps = _get_documents(documents, "CiliumNetworkPolicy")

    _assert_isolated(cnps, "isolated-service")

    # Verify normal-service doesn't have isolate policy, and still gets its ingress
    # allow.
    normal_service_policies = [
        cnp for cnp in cnps if "normal-service" in cnp["metadata"]["name"]
    ]
    assert len(normal_service_policies) == 1
    assert "isolate" not in normal_service_policies[0]["metadata"]["name"]
    assert normal_service_policies[0]["metadata"]["name"].endswith(
        "-svc-normal-service-ingress"
    )

    assert normal_service_policies[0]["spec"]["ingress"]


def test_network_isolated_service_joining_a_global_network(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    # A service can be networkIsolated and still list `networks` (nothing in the chart
    # rejects the combination), which renders through the .Values.networks branch
    # rather than the no-networks branch covered by test_network_isolated_service. That
    # branch's per-network ingress allow must also be skipped for an isolated service.
    documents = _run_helm_template(
        chart_dir,
        test_resources_dir / "network-isolated-with-global-network-values.yaml",
    )

    cnps = _get_documents(documents, "CiliumNetworkPolicy")

    _assert_isolated(cnps, "isolated-service")

    normal_ingress_policies = [
        cnp
        for cnp in cnps
        if cnp["metadata"]["name"].endswith("-svc-normal-service-tasknet-ingress")
    ]
    assert len(normal_ingress_policies) == 1
    assert normal_ingress_policies[0]["spec"]["ingress"] != []


def test_allow_domains_egress_enforces_identity_on_pinned_ips(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "allow-domains-values.yaml"
    )

    cnps = _get_documents(documents, "CiliumNetworkPolicy")
    egress_policy = next(
        cnp for cnp in cnps if cnp["metadata"]["name"].endswith("-sandbox-egress")
    )
    fqdn_rules = [rule for rule in egress_policy["spec"]["egress"] if "toFQDNs" in rule]
    assert len(fqdn_rules) == 1
    fqdn_rule = fqdn_rules[0]

    allow_domains = ["pypi.org", "*.debian.org"]
    assert [entry["matchPattern"] for entry in fqdn_rule["toFQDNs"]] == allow_domains

    # Egress to pinned IPs is constrained to 80/443, and the request identity must
    # match an allowed domain, so a shared-CDN IP cannot be reused to reach off-list
    # origins: the TLS SNI on 443, and the HTTP Host header on 80.
    by_port = {tp["ports"][0]["port"]: tp for tp in fqdn_rule["toPorts"]}
    assert set(by_port) == {"443", "80"}

    assert by_port["443"]["ports"] == [{"port": "443", "protocol": "TCP"}]
    assert by_port["443"]["serverNames"] == allow_domains

    # The glob is translated to a case-insensitive, port-tolerant anchored regex
    # for the Host header.
    assert by_port["80"]["ports"] == [{"port": "80", "protocol": "TCP"}]
    hosts = [rule["host"] for rule in by_port["80"]["rules"]["http"]]
    assert hosts == [
        "(?i)^pypi[.]org(:[0-9]+)?$",
        "(?i)^[^.]+[.]debian[.]org(:[0-9]+)?$",
    ]


def test_allow_domains_ports_opens_extra_ports_ip_pinned(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "allow-domains-ports-values.yaml"
    )

    egress_policy = next(
        cnp
        for cnp in _get_documents(documents, "CiliumNetworkPolicy")
        if cnp["metadata"]["name"].endswith("-sandbox-egress")
    )
    fqdn_rule = next(r for r in egress_policy["spec"]["egress"] if "toFQDNs" in r)

    # The extra ports are the toPorts entry with neither serverNames nor http
    # rules (IP-pinned only). protocol defaults to ANY; 443 may be added as UDP.
    extra = next(
        tp
        for tp in fqdn_rule["toPorts"]
        if "serverNames" not in tp and "rules" not in tp
    )
    assert [(p["port"], p["protocol"]) for p in extra["ports"]] == [
        ("22", "ANY"),
        ("443", "UDP"),
    ]


def test_allow_domains_ports_rejects_identity_bypassing_ports(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    # Listing 80/443 with anything but UDP would disable the SNI/Host check, so
    # the chart must refuse to render.
    with pytest.raises(subprocess.CalledProcessError):
        _run_helm_template(
            chart_dir, test_resources_dir / "allow-domains-ports-invalid-values.yaml"
        )


def test_allow_domains_ports_scopes_to_a_single_domain(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "allow-domains-ports-scoped-values.yaml"
    )

    egress = next(
        cnp
        for cnp in _get_documents(documents, "CiliumNetworkPolicy")
        if cnp["metadata"]["name"].endswith("-sandbox-egress")
    )["spec"]["egress"]
    fqdn_rules = [r for r in egress if "toFQDNs" in r]

    # The shared rule (the one carrying the SNI/Host identity checks) takes the
    # unscoped port; the scoped port becomes its own single-domain rule.
    shared = next(
        r for r in fqdn_rules if any("serverNames" in tp for tp in r["toPorts"])
    )
    scoped = [r for r in fqdn_rules if r is not shared]

    shared_extra = next(
        tp for tp in shared["toPorts"] if "serverNames" not in tp and "rules" not in tp
    )
    assert [(p["port"], p["protocol"]) for p in shared_extra["ports"]] == [
        ("8008", "ANY")
    ]

    assert len(scoped) == 1
    assert [m["matchPattern"] for m in scoped[0]["toFQDNs"]] == ["github.com"]
    assert scoped[0]["toPorts"] == [{"ports": [{"port": "22", "protocol": "ANY"}]}]


def test_allow_domains_ports_rejects_unlisted_scope_domain(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    # A scoped domain that is not in allowDomains would never resolve, so the
    # chart must refuse to render rather than emit an inert rule.
    with pytest.raises(subprocess.CalledProcessError):
        _run_helm_template(
            chart_dir, test_resources_dir / "allow-domains-ports-bad-domain-values.yaml"
        )


def test_allow_domains_wildcard_all_skips_identity_enforcement(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "allow-domains-wildcard-all-values.yaml"
    )

    egress = next(
        cnp
        for cnp in _get_documents(documents, "CiliumNetworkPolicy")
        if cnp["metadata"]["name"].endswith("-sandbox-egress")
    )["spec"]["egress"]
    fqdn_rule = next(r for r in egress if "toFQDNs" in r)

    # "*" (allow all) has no valid serverNames form, so no identity-enforcing
    # toPorts is emitted -- egress to all resolved IPs is permitted on all ports.
    assert [m["matchPattern"] for m in fqdn_rule["toFQDNs"]] == ["*"]
    assert "toPorts" not in fqdn_rule


def test_service_args_render_as_a_list(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "service-args-values.yaml"
    )

    pod_spec = _get_documents(documents, "StatefulSet")[0]["spec"]["template"]["spec"]
    container = next(c for c in pod_spec["containers"] if c["name"] == "default")

    # Rendering args without toYaml produces `args: [setarch -R /bin/echo hello]`,
    # which YAML reads back as a one-element sequence because flow sequences are
    # comma-delimited. The container then execs a single argv token instead of the
    # four the caller asked for, so assert on the parsed list, not a substring.
    assert container["args"] == ["setarch", "-R", "/bin/echo", "hello"]
    assert container["command"] == ["/bin/sh", "-c"]


def test_service_command_null_omits_entrypoint(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    # Compose `command:` without `entrypoint:` is converted to `command: null`
    # plus `args`. Helm must delete the chart's default idle loop so the
    # image ENTRYPOINT runs with the user's args as CMD.
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "service-command-null-values.yaml"
    )

    pod_spec = _get_documents(documents, "StatefulSet")[0]["spec"]["template"]["spec"]
    container = next(c for c in pod_spec["containers"] if c["name"] == "default")

    assert "command" not in container
    assert container["args"] == [
        "sh",
        "-c",
        "touch /tmp/i-ran && tail -f /dev/null",
    ]


def test_pods_have_no_subdomain(chart_dir: Path, test_resources_dir: Path) -> None:
    # A subdomain is what makes the kubelet write the pod's
    # <pod>.<subdomain>.<namespace>.svc.cluster.local FQDN into /etc/hosts, handing an
    # agent under evaluation whatever the namespace name gives away.
    documents = _run_helm_template(
        chart_dir, test_resources_dir / "multiple-services-values.yaml"
    )

    services = _get_documents(documents, "StatefulSet")
    assert len(services) == 2
    for service in services:
        assert not service["spec"]["serviceName"]


def _run_helm_template(
    chart_dir: Path,
    values_file: Path | None = None,
    set_str: str | None = None,
    set_string: str | None = None,
) -> list[dict[str, Any]]:
    cmd = [
        "helm",
        "template",
        "my-release",
        str(chart_dir),
    ]

    if values_file:
        cmd += ["-f", str(values_file)]
    if set_str:
        cmd += ["--set", set_str]
    if set_string:
        cmd += ["--set-string", set_string]

    # stderr is captured so that tests asserting rejection can check why helm failed.
    result = subprocess.run(
        cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, check=True
    )
    return list(yaml.safe_load_all(result.stdout))


def _get_documents(documents: list[Any], doc_type_filter: str) -> list[dict[str, Any]]:
    return [doc for doc in documents if doc["kind"] == doc_type_filter]


def _selector_matches_service(match_labels: dict[str, Any], service_name: str) -> bool:
    """Whether an endpointSelector's matchLabels selects `service_name`'s pod.

    It selects the pod if it carries no inspect/service label (release-wide, e.g.
    sandbox-default-deny-ingress) or if that label names this service.
    """
    service_label = match_labels.get("inspect/service")
    return service_label is None or service_label == service_name


def _assert_isolated(cnps: list[dict[str, Any]], service_name: str) -> None:
    """Assert `service_name` is fully network-isolated.

    Its isolate policy denies egress (without an ingressDeny, which would shadow a
    layered-on allow), and -- walking every rendered policy by selector rather than
    by name, so a stray allow under an unexpected name can't hide -- the only
    ingress-bearing policy that selects it is the release-wide
    sandbox-default-deny-ingress.
    """
    isolate_policy = next(
        (
            cnp
            for cnp in cnps
            if cnp["metadata"]["name"].endswith(f"-svc-{service_name}-isolate")
        ),
        None,
    )
    assert isolate_policy is not None
    assert "ingressDeny" not in isolate_policy["spec"]
    assert isolate_policy["spec"]["egressDeny"] == [{"toEntities": ["all"]}]

    selecting_policies = [
        cnp["metadata"]["name"]
        for cnp in cnps
        if "ingress" in cnp["spec"]
        and _selector_matches_service(
            cnp["spec"]["endpointSelector"]["matchLabels"], service_name
        )
    ]
    assert len(selecting_policies) == 1
    assert selecting_policies[0].endswith("-sandbox-default-deny-ingress")


def _chart_version(chart_dir: Path) -> str:
    return str(yaml.safe_load((chart_dir / "Chart.yaml").read_text())["version"])


def test_sample_metadata_values_pass_the_chart_schema(
    chart_dir: Path, test_resources_dir: Path
) -> None:
    # The sandbox passes referenced sample metadata as --set-string
    # sampleMetadata<Key>=..., so the built-in chart's schema must accept those keys
    # (see #293).
    documents = _run_helm_template(
        chart_dir,
        test_resources_dir / "sample-metadata-values.yaml",
        set_string="sampleMetadataDifficulty=hard,sampleMetadataEvalName=my_eval",
    )

    config_maps = _get_documents(documents, "ConfigMap")
    sample_info = next(c for c in config_maps if c["metadata"]["name"] == "sample-info")
    assert sample_info["metadata"]["annotations"] == {
        "difficulty": "hard",
        "eval-name": "my_eval",
    }


@pytest.mark.parametrize(
    "set_string",
    [
        "sampleMetadataDifficulty.nested=hard",
        "samplemetadataDifficulty=hard",
        "sampleMetadata=hard",
        "unknownTopLevelKey=1",
    ],
)
def test_chart_schema_still_rejects_other_unknown_values(
    chart_dir: Path, set_string: str
) -> None:
    with pytest.raises(subprocess.CalledProcessError) as excinfo:
        _run_helm_template(chart_dir, set_string=set_string)

    assert "values don't meet the specifications of the schema" in excinfo.value.stderr

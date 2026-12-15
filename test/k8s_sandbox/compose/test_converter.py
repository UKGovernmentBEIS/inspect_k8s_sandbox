import json
import logging
from pathlib import Path
from typing import Any, Callable

import jsonschema
import pytest
import yaml

import k8s_sandbox
from k8s_sandbox._helm import validate_no_null_values
from k8s_sandbox.compose._converter import (
    ComposeConverterError,
    convert_compose_to_helm_values,
)

TmpComposeFixture = Callable[[str], Path]


@pytest.fixture
def resources() -> Path:
    return Path(__file__).parent / "resources" / "basic"


@pytest.fixture
def tmp_compose(tmp_path: Path) -> Callable[[str], Path]:
    def create(contents: str) -> Path:
        compose_path = tmp_path / "compose.yaml"
        compose_path.write_text(contents)
        return compose_path

    return create


def test_converter_on_real_file(resources: Path) -> None:
    expected = (resources / "helm-values.yaml").read_text()

    result = convert_compose_to_helm_values(resources / "compose.yaml")
    actual = yaml.dump(result, sort_keys=False)

    assert actual == expected


def test_converter_validates_against_compose_schema(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  42""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert (
        "The provided Docker Compose file failed validation against the Compose schema:"
        " 42 is not of type 'object'. Compose file: '/" in str(exc_info.value)
    )


### Top level elements


def test_ignores_version(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
version: "3.8"
services:
  my-service:
    image: my-image
""")

    convert_compose_to_helm_values(compose_path)


def test_ensures_services_key_exists(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
volumes:
  my-volume:
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "The 'services' key is required" in str(exc_info.value)


def test_rejects_unsupported_top_level_elements(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
    my-service:
        image: my-image
secrets: {}
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported top-level key(s)" in str(exc_info.value)


### Service elements


def test_converts_runtime(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    runtime: runc
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["runtimeClassName"] == "runc"


def test_converts_image(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["image"] == "my-image"


def test_converts_entrypoint(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    entrypoint: /bin/sh
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["command"] == ["/bin/sh"]


def test_converts_entrypoint_with_spaces(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    entrypoint: /bin/sh -c
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["command"] == ["/bin/sh", "-c"]


def test_converts_entrypoint_list(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    entrypoint:
      - /bin/sh
      - -c
      - env
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["command"] == ["/bin/sh", "-c", "env"]


def test_converts_command(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    command: foo
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["args"] == ["foo"]
    assert result["services"]["my-service"]["command"] is None


def test_converts_command_with_spaces(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    command: foo bar
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["args"] == ["foo", "bar"]
    assert result["services"]["my-service"]["command"] is None


def test_converts_command_list(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    command:
      - foo
      - bar
      - baz
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["args"] == ["foo", "bar", "baz"]
    assert result["services"]["my-service"]["command"] is None


def test_command_without_entrypoint_unsets_chart_default_command(
    tmp_compose: TmpComposeFixture,
) -> None:
    # Chart values.yaml sets services.default.command to an idle loop.
    # A null deletes that key so the image ENTRYPOINT is used (compose semantics).
    compose_path = tmp_compose("""
services:
  default:
    image: busybox:1.37
    command: ["sh", "-c", "touch /tmp/i-ran && tail -f /dev/null"]
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["default"]["command"] is None
    assert result["services"]["default"]["args"] == [
        "sh",
        "-c",
        "touch /tmp/i-ran && tail -f /dev/null",
    ]


def test_command_with_entrypoint_keeps_explicit_helm_command(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  default:
    image: busybox:1.37
    entrypoint: ["/bin/sh", "-c"]
    command: ["echo hello"]
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["default"]["command"] == ["/bin/sh", "-c"]
    assert result["services"]["default"]["args"] == ["echo hello"]


def test_entrypoint_only_does_not_emit_null_command(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  default:
    image: busybox:1.37
    entrypoint: ["/bin/sh"]
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["default"]["command"] == ["/bin/sh"]
    assert "args" not in result["services"]["default"]


def test_command_null_survives_values_plumbing(
    tmp_compose: TmpComposeFixture,
) -> None:
    # ComposeValuesSource validates converted values before writing the Helm
    # values file. `command: null` must not be rejected, and must dump as YAML null
    # so Helm can delete the chart default.
    compose_path = tmp_compose("""
services:
  default:
    image: busybox:1.37
    command: ["sh", "-c", "touch /tmp/i-ran && tail -f /dev/null"]
""")

    result = convert_compose_to_helm_values(compose_path)
    dumped = yaml.dump(result, sort_keys=False)

    validate_no_null_values(result, f"compose file {compose_path}")
    assert "command: null" in dumped


def test_command_null_output_validates_against_chart_schema(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  default:
    image: busybox:1.37
    command: ["sh", "-c", "touch /tmp/i-ran && tail -f /dev/null"]
""")

    result = convert_compose_to_helm_values(compose_path)

    schema_path = (
        Path(k8s_sandbox.__file__).parent
        / "resources"
        / "helm"
        / "agent-env"
        / "values.schema.json"
    )
    schema = json.loads(schema_path.read_text())
    jsonschema.validate({**result, "global": {}}, schema)


def test_converts_working_dir(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    working_dir: /app
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["workingDir"] == "/app"


def test_sets_dns_record_true_for_every_service(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
    default:
      image: my-image
    victim:
      image: my-image
""")

    result = convert_compose_to_helm_values(compose_path)

    assert all(service["dnsRecord"] is True for service in result["services"].values())


def test_converts_environment_dict(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    environment:
      FOO: bar
      BAZ: 42
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["env"] == [
        {"name": "FOO", "value": "bar"},
        {"name": "BAZ", "value": 42},
    ]


def test_converts_environment_list(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    environment:
      - FOO=bar
      - BAZ=42
      - MY_QUOTED_VAR="quoted value"
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["env"] == [
        {"name": "FOO", "value": "bar"},
        {"name": "BAZ", "value": "42"},
        # Quotes are retained (same as Docker Compose).
        {"name": "MY_QUOTED_VAR", "value": '"quoted value"'},
    ]


def test_rejects_invalid_environment_list(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    environment:
      - FOO
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Invalid environment variable: 'FOO'" in str(exc_info.value)


def test_converts_service_volumes(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    volumes:
      - /my-volume:/mnt/volume
      - /my_other_volume:/mnt/other_volume
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["volumes"] == [
        "/my-volume:/mnt/volume",
        # Verify that the underscores are converted to dashes.
        "/my-other-volume:/mnt/other_volume",
    ]


def test_converts_healthcheck_to_readiness_probe(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    healthcheck:
      test: ["CMD", "curl", "-f", "http://localhost"]
      interval: 30s
      timeout: 10s
      start_period: 40s
      start_interval: 5s
      retries: 3
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["readinessProbe"] == {
        "exec": {"command": ["curl", "-f", "http://localhost"]},
        "initialDelaySeconds": 40,
        "periodSeconds": 30,
        "timeoutSeconds": 10,
        "failureThreshold": 4,
    }


def test_converts_healthcheck_to_readiness_probe_cmd_shell(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    healthcheck:
      test: ["CMD-SHELL", "curl -f http://localhost"]
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["readinessProbe"] == {
        "exec": {"command": ["sh", "-c", "curl -f http://localhost"]},
    }


def test_converts_healthcheck_string_test_as_cmd_shell(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    healthcheck:
      test: curl -f http://localhost || exit 1
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["readinessProbe"] == {
        "exec": {"command": ["sh", "-c", "curl -f http://localhost || exit 1"]},
    }


def test_rejects_unsupported_healthcheck_test(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    healthcheck:
      test: ["INVALID", "curl -f http://localhost"]
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported 'healthcheck.test'" in str(exc_info.value)


def test_rejects_unsupported_healthcheck_key(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    healthcheck:
      test: ["CMD-SHELL", "curl -f http://localhost"]
      disable: true
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported key(s) in 'healthcheck'" in str(exc_info.value)


@pytest.mark.parametrize(
    "value,expected",
    [
        ("42s", 42),
        ("42m", 2520),
        ("42h", 151200),
        ("1h2m3s", 3723),
    ],
)
def test_can_convert_duration_str_to_seconds(
    value: str, expected: int, tmp_compose: TmpComposeFixture
) -> None:
    compose_path = tmp_compose(f"""
services:
  my-service:
    healthcheck:
      interval: {value}
      test: ["CMD", "curl", "-f", "http://localhost"]
""")

    result = convert_compose_to_helm_values(compose_path)

    actual = result["services"]["my-service"]["readinessProbe"]["periodSeconds"]
    assert actual == expected


@pytest.mark.parametrize("value", ["1x", "1d", "1us", "1ns", "1s2m3h"])
def test_rejects_unsupported_durations(
    value: str, tmp_compose: TmpComposeFixture
) -> None:
    compose_path = tmp_compose(f"""
services:
  my-service:
    healthcheck:
      interval: {value}
      test: ["CMD", "curl", "-f", "http://localhost"]
 """)

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported duration format" in str(exc_info.value)


def test_converts_mem_limit(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    mem_limit: 1G
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"]["limits"]["memory"] == "1Gi"


def test_converts_fractional_mem_limit(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    mem_limit: 0.5G
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"]["limits"]["memory"] == "0.5Gi"


def test_converts_mem_limit_and_applies_to_requests(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    mem_limit: 1G
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"] == {
        "limits": {"memory": "1Gi"},
        "requests": {"memory": "1Gi"},
    }


def test_converts_deploy(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    deploy:
      resources:
        limits:
          memory: 1G
          cpus: 0.5
        reservations:
            memory: 512M
            cpus: 0.25
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"] == {
        "limits": {"memory": "1Gi", "cpu": 0.5},
        "requests": {"memory": "512Mi", "cpu": 0.25},
    }


def test_applies_limits_to_requests_if_unset(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    deploy:
      resources:
        limits:
          memory: 1G
          cpus: 0.5
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"] == {
        "limits": {"memory": "1Gi", "cpu": 0.5},
        "requests": {"memory": "1Gi", "cpu": 0.5},
    }


def test_ignores_mem_limit_when_deploy_present(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    mem_limit: 1G
    deploy:
      resources:
        limits:
          memory: 2G
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"]["limits"]["memory"] == "2Gi"


@pytest.mark.parametrize(
    "value,expected",
    [
        ("512b", "512"),
        ("512B", "512"),
        ("1k", "1Ki"),
        ("1kb", "1Ki"),
        ("1K", "1Ki"),
        ("1KB", "1Ki"),
        ("2m", "2Mi"),
        ("2mb", "2Mi"),
        ("2M", "2Mi"),
        ("2MB", "2Mi"),
        ("3g", "3Gi"),
        ("3gb", "3Gi"),
        ("3G", "3Gi"),
        ("3GB", "3Gi"),
    ],
)
def test_can_convert_byte_value(
    value: str, expected: str, tmp_compose: TmpComposeFixture
) -> None:
    compose_path = tmp_compose(f"""
services:
  my-service:
    mem_limit: {value}
""")

    result = convert_compose_to_helm_values(compose_path)

    actual = result["services"]["my-service"]["resources"]["limits"]["memory"]
    assert actual == expected


def test_rejects_unsupported_byte_values(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    mem_limit: 1x
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported byte value (memory quantity)" in str(exc_info.value)


def test_rejects_unsupported_deploy_key(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    deploy:
      endpoint_mode: vip
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported key(s) in 'deploy'" in str(exc_info.value)


def test_converts_gpu_device_reservation(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    deploy:
      resources:
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
""")

    result = convert_compose_to_helm_values(compose_path)

    # k8s requires extended resources on limits too (requests must equal limits).
    assert result["services"]["my-service"]["resources"] == {
        "limits": {"nvidia.com/gpu": 1},
        "requests": {"nvidia.com/gpu": 1},
    }


def test_converts_gpu_device_reservation_alongside_cpu_and_memory(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    deploy:
      resources:
        limits:
          memory: 1G
        reservations:
          memory: 512M
          cpus: 0.25
          devices:
            # No driver: Docker's default GPU driver is nvidia.
            - count: "2"
              capabilities: [gpu]
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"] == {
        "limits": {"memory": "1Gi", "nvidia.com/gpu": 2},
        "requests": {"memory": "512Mi", "cpu": 0.25, "nvidia.com/gpu": 2},
    }


def test_gpu_only_reservation_leaves_requests_mirroring_limits(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    deploy:
      resources:
        limits:
          memory: 1G
          cpus: 2
        reservations:
          devices:
            - driver: nvidia
              count: 1
              capabilities: [gpu]
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"] == {
        "limits": {"memory": "1Gi", "cpu": 2, "nvidia.com/gpu": 1},
        "requests": {"memory": "1Gi", "cpu": 2, "nvidia.com/gpu": 1},
    }


def test_ignores_empty_gpu_device_reservations(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    deploy:
      resources:
        limits:
          memory: 1G
        reservations:
          devices: []
""")

    result = convert_compose_to_helm_values(compose_path)

    # No 'requests: {}'; requests still mirror limits as if reservations were absent.
    assert result["services"]["my-service"]["resources"] == {
        "limits": {"memory": "1Gi"},
        "requests": {"memory": "1Gi"},
    }


@pytest.mark.parametrize(
    "device,expected_error",
    [
        ("{driver: nvidia, count: all, capabilities: [gpu]}", "count: all"),
        ("{driver: nvidia, count: 0, capabilities: [gpu]}", "count: 0"),
        ("{driver: amd, count: 1, capabilities: [gpu]}", "Only NVIDIA"),
        ("{driver: nvidia, count: 1, capabilities: [tpu]}", "Only NVIDIA"),
        (
            "{driver: nvidia, device_ids: ['0'], capabilities: [gpu]}",
            "Only NVIDIA",
        ),
    ],
)
def test_rejects_unsupported_device_reservations(
    device: str, expected_error: str, tmp_compose: TmpComposeFixture
) -> None:
    compose_path = tmp_compose(f"""
services:
  my-service:
    deploy:
      resources:
        reservations:
          devices:
            - {device}
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert expected_error in str(exc_info.value)


def test_rejects_unsupported_resources_key(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    deploy:
      resources:
        x-unsupported: 42
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported key(s) in 'resources'" in str(exc_info.value)


### Service-level x-inspect_k8s_sandbox extension


def test_service_extension_request_only_ephemeral_storage(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    x-inspect_k8s_sandbox:
      resources:
        requests:
          ephemeral-storage: 80Gi
""")

    result = convert_compose_to_helm_values(compose_path)

    # With no mem/cpu shortcuts there is no limits block; request-only is preserved.
    assert result["services"]["my-service"]["resources"] == {
        "requests": {"ephemeral-storage": "80Gi"},
    }


def test_service_extension_merges_into_existing_resources(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    mem_limit: 32g
    cpus: 4.0
    x-inspect_k8s_sandbox:
      resources:
        requests:
          ephemeral-storage: 80Gi
""")

    result = convert_compose_to_helm_values(compose_path)

    # ephemeral-storage is merged into the Guaranteed-QoS requests block; memory/cpu
    # remain in both requests and limits; ephemeral-storage is NOT added to limits.
    assert result["services"]["my-service"]["resources"] == {
        "limits": {"memory": "32Gi", "cpu": 4.0},
        "requests": {"memory": "32Gi", "cpu": 4.0, "ephemeral-storage": "80Gi"},
    }


def test_service_extension_accepts_arbitrary_resource_names(
    tmp_compose: TmpComposeFixture,
) -> None:
    # The extension is a generic Kubernetes-resource escape hatch, not hardcoded to
    # ephemeral-storage.
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    x-inspect_k8s_sandbox:
      resources:
        limits:
          hugepages-2Mi: 128Mi
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"] == {
        "limits": {"hugepages-2Mi": "128Mi"},
    }


def test_rejects_unsupported_service_extension_key(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    x-inspect_k8s_sandbox:
      foo: 1
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported key(s) in service 'x-inspect_k8s_sandbox'" in str(
        exc_info.value
    )


def test_rejects_unsupported_service_extension_resources_key(
    tmp_compose: TmpComposeFixture,
) -> None:
    # Only 'requests' and 'limits' are supported (Docker's 'reservations' is not).
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    x-inspect_k8s_sandbox:
      resources:
        reservations:
          ephemeral-storage: 80Gi
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported key(s) in 'x-inspect_k8s_sandbox.resources'" in str(
        exc_info.value
    )


def test_rejects_service_extension_resource_conflict(
    tmp_compose: TmpComposeFixture,
) -> None:
    # mem_limit populates requests.memory, so the extension may not also set it.
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    mem_limit: 32g
    x-inspect_k8s_sandbox:
      resources:
        requests:
          memory: 16Gi
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Conflicting 'requests.memory'" in str(exc_info.value)


def test_service_extension_output_validates_against_chart_schema(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  default:
    image: my-image
    mem_limit: 32g
    cpus: 4.0
    x-inspect_k8s_sandbox:
      resources:
        requests:
          ephemeral-storage: 80Gi
""")

    result = convert_compose_to_helm_values(compose_path)

    schema_path = (
        Path(k8s_sandbox.__file__).parent
        / "resources"
        / "helm"
        / "agent-env"
        / "values.schema.json"
    )
    schema = json.loads(schema_path.read_text())
    # 'global' is injected by inspect at install time; add it to satisfy the schema.
    jsonschema.validate({**result, "global": {}}, schema)


def test_converts_user_to_security_context(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    user: "1000"
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["securityContext"]["runAsUser"] == 1000


def test_converts_user_with_gid_to_security_context(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    user: 1000:1001
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["securityContext"]["runAsUser"] == 1000
    assert result["services"]["my-service"]["securityContext"]["runAsGroup"] == 1001


def test_rejects_invalid_user(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    user: foo
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Invalid 'user' value" in str(exc_info.value)


def test_rejects_invalid_user_gid(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    user: "1000:foo"
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Invalid 'user' value" in str(exc_info.value)


def test_converts_security_opt_seccomp(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    security_opt:
      - seccomp=./profiles/no-aslr.json
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["securityContext"]["seccompProfile"] == {
        "type": "Localhost",
        "localhostProfile": "./profiles/no-aslr.json",
    }


def test_merges_seccomp_into_user_security_context(
    tmp_compose: TmpComposeFixture,
) -> None:
    # `user` and `security_opt` both populate securityContext; neither clobbers the
    # other.
    compose_path = tmp_compose("""
services:
  my-service:
    user: 1000:1001
    security_opt:
      - seccomp=./profiles/no-aslr.json
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["securityContext"] == {
        "runAsUser": 1000,
        "runAsGroup": 1001,
        "seccompProfile": {
            "type": "Localhost",
            "localhostProfile": "./profiles/no-aslr.json",
        },
    }


def test_seccomp_output_validates_against_chart_schema(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  default:
    image: my-image
    security_opt:
      - seccomp=./profiles/no-aslr.json
""")

    result = convert_compose_to_helm_values(compose_path)

    schema_path = (
        Path(k8s_sandbox.__file__).parent
        / "resources"
        / "helm"
        / "agent-env"
        / "values.schema.json"
    )
    schema = json.loads(schema_path.read_text())
    # 'global' is injected by inspect at install time; add it to satisfy the schema.
    jsonschema.validate({**result, "global": {}}, schema)


def test_converts_security_opt_seccomp_colon_separator(
    tmp_compose: TmpComposeFixture,
) -> None:
    # Compose accepts both `option=value` and `option:value`.
    compose_path = tmp_compose("""
services:
  my-service:
    security_opt:
      - "seccomp:profiles/no-aslr.json"
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["securityContext"]["seccompProfile"] == {
        "type": "Localhost",
        "localhostProfile": "profiles/no-aslr.json",
    }


@pytest.mark.parametrize("sep", ["=", ":"])
def test_converts_security_opt_seccomp_unconfined(
    sep: str, tmp_compose: TmpComposeFixture
) -> None:
    # Docker's `seccomp=unconfined` maps to the k8s Unconfined profile type, not a
    # Localhost profile literally named "unconfined". Both `=` and `:` are accepted.
    compose_path = tmp_compose(f"""
services:
  my-service:
    security_opt:
      - "seccomp{sep}unconfined"
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["securityContext"]["seccompProfile"] == {
        "type": "Unconfined",
    }


@pytest.mark.parametrize("sep", ["=", ":"])
def test_converts_security_opt_seccomp_builtin(
    sep: str, tmp_compose: TmpComposeFixture
) -> None:
    # Docker's built-in default profile maps to the runtime's default on k8s. Both `=`
    # and `:` are accepted.
    compose_path = tmp_compose(f"""
services:
  my-service:
    security_opt:
      - "seccomp{sep}builtin"
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["securityContext"]["seccompProfile"] == {
        "type": "RuntimeDefault",
    }


@pytest.mark.parametrize(
    "value",
    [
        "seccomp=/etc/seccomp/profile.json",  # absolute
        "seccomp=../escape.json",  # path traversal
        "seccomp=profiles/../../escape.json",  # traversal mid-path
        "seccomp=",  # empty
    ],
)
def test_rejects_invalid_seccomp_profile_path(
    value: str, tmp_compose: TmpComposeFixture
) -> None:
    compose_path = tmp_compose(f"""
services:
  my-service:
    security_opt:
      - "{value}"
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Invalid seccomp profile" in str(exc_info.value)


def test_rejects_unsupported_security_opt(
    tmp_compose: TmpComposeFixture,
) -> None:
    # Remaining non-seccomp/non-no-new-privileges security_opt entries have no k8s
    # mapping and must be rejected rather than silently dropped (so a security control
    # isn't believed-applied when it isn't).
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    security_opt:
      - apparmor=unconfined
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported 'security_opt' entries" in str(exc_info.value)
    assert "apparmor=unconfined" in str(exc_info.value)


def test_converts_bare_no_new_privileges(tmp_compose: TmpComposeFixture) -> None:
    # Docker treats a bare flag the same as no-new-privileges:true.
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    security_opt:
      - no-new-privileges
""")

    result = convert_compose_to_helm_values(compose_path)

    assert (
        result["services"]["my-service"]["securityContext"]["allowPrivilegeEscalation"]
        is False
    )


@pytest.mark.parametrize("sep", ["=", ":"])
def test_converts_security_opt_no_new_privileges(
    sep: str, tmp_compose: TmpComposeFixture
) -> None:
    compose_path = tmp_compose(f"""
services:
  my-service:
    image: my-image
    security_opt:
      - "no-new-privileges{sep}true"
""")

    result = convert_compose_to_helm_values(compose_path)

    assert (
        result["services"]["my-service"]["securityContext"]["allowPrivilegeEscalation"]
        is False
    )


@pytest.mark.parametrize("sep", ["=", ":"])
def test_omits_allow_privilege_escalation_when_no_new_privileges_false(
    sep: str, tmp_compose: TmpComposeFixture
) -> None:
    # Emitting allowPrivilegeEscalation: true would override a stricter cluster policy.
    compose_path = tmp_compose(f"""
services:
  my-service:
    image: my-image
    security_opt:
      - "no-new-privileges{sep}false"
""")

    result = convert_compose_to_helm_values(compose_path)

    assert "securityContext" not in result["services"]["my-service"]


def test_no_new_privileges_false_does_not_clear_user_security_context(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    user: "1000"
    security_opt:
      - no-new-privileges:false
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["securityContext"] == {"runAsUser": 1000}


def test_merges_no_new_privileges_into_user_and_seccomp_security_context(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    user: 1000:1001
    security_opt:
      - seccomp=./profiles/no-aslr.json
      - no-new-privileges:true
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["securityContext"] == {
        "runAsUser": 1000,
        "runAsGroup": 1001,
        "seccompProfile": {
            "type": "Localhost",
            "localhostProfile": "./profiles/no-aslr.json",
        },
        "allowPrivilegeEscalation": False,
    }


def test_no_new_privileges_output_validates_against_chart_schema(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  default:
    image: my-image
    security_opt:
      - no-new-privileges:true
""")

    result = convert_compose_to_helm_values(compose_path)

    schema_path = (
        Path(k8s_sandbox.__file__).parent
        / "resources"
        / "helm"
        / "agent-env"
        / "values.schema.json"
    )
    schema = json.loads(schema_path.read_text())
    jsonschema.validate({**result, "global": {}}, schema)


@pytest.mark.parametrize(
    "value",
    [
        "no-new-privileges:",
        "no-new-privileges=",
        "no-new-privileges:TRUE",
        "no-new-privileges=yes",
        "no-new-privileges:1",
    ],
)
def test_rejects_malformed_no_new_privileges(
    value: str, tmp_compose: TmpComposeFixture
) -> None:
    compose_path = tmp_compose(f"""
services:
  my-service:
    image: my-image
    security_opt:
      - "{value}"
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Invalid 'no-new-privileges' value" in str(exc_info.value)


def test_converts_no_new_privileges_with_space_after_separator(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    security_opt:
      - "no-new-privileges: true"
""")

    result = convert_compose_to_helm_values(compose_path)

    assert (
        result["services"]["my-service"]["securityContext"]["allowPrivilegeEscalation"]
        is False
    )


def test_rejects_non_seccomp_security_opt_alongside_seccomp(
    tmp_compose: TmpComposeFixture,
) -> None:
    # A valid seccomp entry does not excuse an unsupported sibling entry.
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    security_opt:
      - seccomp=./profiles/no-aslr.json
      - apparmor=unconfined
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported 'security_opt' entries" in str(exc_info.value)
    assert "apparmor=unconfined" in str(exc_info.value)


def test_rejects_scalar_security_opt(tmp_compose: TmpComposeFixture) -> None:
    # The Compose schema requires `security_opt` to be a list, so a scalar is rejected
    # up front by schema validation (never reaching the seccomp conversion logic).
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    security_opt: seccomp=unconfined
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "failed validation against the Compose schema" in str(exc_info.value)


def test_logs_localhost_seccomp_profile_must_be_prestaged(
    caplog: pytest.LogCaptureFixture, tmp_compose: TmpComposeFixture
) -> None:
    # A Localhost profile file isn't shipped by the converter; log a reminder that it
    # must be pre-staged on every node, since a missing file only fails at pod launch.
    compose_path = tmp_compose("""
services:
  my-service:
    security_opt:
      - seccomp=profiles/no-aslr.json
""")

    with caplog.at_level(logging.INFO):
        convert_compose_to_helm_values(compose_path)

    assert any(
        "/var/lib/kubelet/seccomp/" in record.message
        for record in caplog.records
        if record.levelno == logging.INFO
    )


def test_ignores_memswap_limit(
    caplog: pytest.LogCaptureFixture, tmp_compose: TmpComposeFixture
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    mem_limit: 1G
    memswap_limit: 1G
""")

    with caplog.at_level(logging.INFO):
        result = convert_compose_to_helm_values(compose_path)

    # memswap_limit is dropped (not carried into output) and an info log naming the
    # ignored value is emitted.
    assert "memswap_limit" not in result["services"]["my-service"]
    assert any(
        "Ignoring 'memswap_limit: 1G'" in record.message for record in caplog.records
    )


@pytest.mark.parametrize(
    ("service_name", "command_key", "expected_warning"),
    [
        ("default", None, False),
        ("default", "entrypoint", True),
        ("default", "command", True),
        ("web", None, True),
    ],
)
def test_ignores_init_true(
    tmp_compose: TmpComposeFixture,
    caplog: pytest.LogCaptureFixture,
    service_name: str,
    command_key: str | None,
    expected_warning: bool,
) -> None:
    compose = f"""
services:
  {service_name}:
    image: my-image
    init: true
"""
    if command_key:
        compose += f'    {command_key}: ["tail", "-f", "/dev/null"]\n'
    if service_name != "default":
        compose += "  default:\n    image: my-image\n"
    compose_path = tmp_compose(compose)

    with caplog.at_level(logging.WARNING):
        result = convert_compose_to_helm_values(compose_path)

    assert "init" not in result["services"][service_name]
    assert (
        any("Ignoring 'init: true'" in record.message for record in caplog.records)
        == expected_warning
    )


def test_ignores_expose_key(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    expose:
      - 80
""")

    result = convert_compose_to_helm_values(compose_path)

    assert "my-service" in result["services"]


@pytest.mark.parametrize(
    ("properties", "expected_warning"),
    [
        ({"x-local": "true"}, "`x-local: true`"),
        ({"build": {"context": "."}}, "`build`"),
        ({"x-local": "true", "build": {"context": "."}}, "`x-local: true` and `build`"),
    ],
)
def test_ignores_and_warns_build_keys(
    caplog: pytest.LogCaptureFixture,
    tmp_compose: TmpComposeFixture,
    properties: dict[str, Any],
    expected_warning: str,
) -> None:
    compose_path = tmp_compose(
        yaml.safe_dump(
            {
                "services": {
                    "default": {
                        "image": "my-image",
                        **properties,
                    },
                    "my-service-2": {
                        "image": "my-image",
                        **properties,
                    },
                }
            }
        )
    )

    with caplog.at_level(logging.WARNING):
        result = convert_compose_to_helm_values(compose_path)

    expected_ignored = {*properties}
    for service_name in "default", "my-service-2":
        assert service_name in result["services"]
        bad_keys = expected_ignored.intersection(result["services"][service_name])
        assert len(bad_keys) == 0

    assert len(caplog.records) == len(result["services"])
    for record in caplog.records:
        assert expected_warning in record.message


def test_converts_network_mode_none(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    network_mode: none
""")

    result = convert_compose_to_helm_values(compose_path)

    # network_mode: none should be accepted and set networkIsolated flag
    assert "my-service" in result["services"]
    assert result["services"]["my-service"]["networkIsolated"] is True


def test_converts_network_mode_bridge(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    network_mode: bridge
""")

    result = convert_compose_to_helm_values(compose_path)

    # network_mode: bridge is Docker's default and should be treated as a no-op
    assert "my-service" in result["services"]
    assert "networkIsolated" not in result["services"]["my-service"]


def test_converter_on_network_mode_none_file() -> None:
    resources = Path(__file__).parent / "resources" / "network_mode_none"
    expected = (resources / "helm-values.yaml").read_text()

    result = convert_compose_to_helm_values(resources / "compose.yaml")
    actual = yaml.dump(result, sort_keys=False)

    assert actual == expected


def test_rejects_network_mode_none_with_networks(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    network_mode: none
    networks:
      - my-network
networks:
  my-network:
    driver: bridge
    internal: true
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Cannot specify both 'network_mode: none' and 'networks'" in str(
        exc_info.value
    )


def test_rejects_unsupported_network_mode(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    network_mode: host
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported network_mode: 'host'" in str(exc_info.value)


def test_rejects_unsupported_service_key(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    ports:
      - "8080:80"
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    # Verify that the error message includes the service name, invalid keys and the
    # compose file path.
    assert (
        "Unsupported key(s) in 'service': {'ports'}. Service: 'my-service'; "
        "Compose file: '/" in str(exc_info.value)
    )


def test_converts_hostname_if_identical_to_service_name(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    hostname: my-service
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["dnsRecord"]


def test_rejects_hostname_if_not_identical_to_service_name(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    hostname: other-hostname
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported hostname" in str(exc_info.value)


### Volume elements


def test_converts_top_level_volumes(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
volumes:
  my-volume:
  my_other_volume:
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["volumes"]["my-volume"] is not None
    assert result["volumes"]["my-other-volume"] is not None


def test_rejects_non_empty_top_level_volumes(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
volumes:
  my-volume:
    driver: local
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "non-empty volume values is not supported" in str(exc_info.value)


### Extension elements


def test_converts_allow_domains(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
x-inspect_k8s_sandbox:
  allow_domains:
    - example.com
    - example.org
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["allowDomains"] == ["example.com", "example.org"]


def test_rejects_invalid_allow_domains(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
x-inspect_k8s_sandbox:
  allow_domains: "invalid"
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Invalid 'allow_domains' type" in str(exc_info.value)


def test_converts_allow_entities(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
x-inspect_k8s_sandbox:
  allow_entities:
    - world
    - cluster
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["allowEntities"] == ["world", "cluster"]


def test_rejects_invalid_allow_entities(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
x-inspect_k8s_sandbox:
  allow_entities: "invalid"
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Invalid 'allow_entities' type" in str(exc_info.value)


def test_converts_service_account_options(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
x-k8s:
  automount_service_account_token: true
  service_account_create: false
  service_account_name: my-sa
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["automountServiceAccountToken"] is True
    assert result["serviceAccountCreate"] is False
    assert result["serviceAccountName"] == "my-sa"


@pytest.mark.parametrize(
    ("setting", "value", "expected_type"),
    [
        ("automount_service_account_token", '"true"', "bool"),
        ("service_account_create", '"false"', "bool"),
        ("service_account_name", "42", "str"),
    ],
)
def test_rejects_invalid_service_account_options(
    tmp_compose: TmpComposeFixture,
    setting: str,
    value: str,
    expected_type: str,
) -> None:
    compose_path = tmp_compose(f"""
services:
  my-service:
    image: my-image
x-k8s:
  {setting}: {value}
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert f"Invalid '{setting}' type" in str(exc_info.value)
    assert f"Expected {expected_type}" in str(exc_info.value)


def test_rejects_unsupported_extension_key(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
x-inspect_k8s_sandbox:
  invalid: "invalid"
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported key(s) in 'x-inspect_k8s_sandbox'" in str(exc_info.value)


### x-k8s extension alias


def test_converts_allow_domains_via_x_k8s_alias(
    tmp_compose: TmpComposeFixture,
) -> None:
    # 'x-k8s' is a shorthand alias for the verbose 'x-inspect_k8s_sandbox' key.
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
x-k8s:
  allow_domains:
    - example.com
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["allowDomains"] == ["example.com"]


def test_converts_service_extension_via_x_k8s_alias(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    x-k8s:
      resources:
        requests:
          ephemeral-storage: 80Gi
""")

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["resources"] == {
        "requests": {"ephemeral-storage": "80Gi"},
    }


def test_rejects_both_extension_keys_at_top_level(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
x-inspect_k8s_sandbox:
  allow_domains:
    - example.com
x-k8s:
  allow_entities:
    - world
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Specify only one of" in str(exc_info.value)


def test_rejects_both_extension_keys_on_service(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    x-inspect_k8s_sandbox:
      resources:
        requests:
          ephemeral-storage: 80Gi
    x-k8s:
      resources:
        limits:
          ephemeral-storage: 80Gi
""")

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Specify only one of" in str(exc_info.value)


### Network elements


def test_converts_networks(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    networks:
        - my-network
networks:
    my-network:
        driver: bridge
        internal: true
    """)

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["networks"] == ["my-network"]
    assert result["networks"]["my-network"] is not None
    assert result["networks"]["my-network"] == {}


def test_rejects_unsupported_network_driver(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    networks:
        - my-network
networks:
    my-network:
        driver: host
        internal: true
    """)

    with pytest.raises(ComposeConverterError) as exc_info:
        convert_compose_to_helm_values(compose_path)

    assert "Unsupported network driver" in str(exc_info.value)


def test_converts_network_without_explicit_driver(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    networks:
        - my-network
networks:
    my-network: {}
    """)

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["networks"] == ["my-network"]
    assert result["networks"]["my-network"] == {}


def test_ignores_network_internal_key(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
    networks:
        - my-network
networks:
    my-network:
        internal: false
    """)

    result = convert_compose_to_helm_values(compose_path)

    assert result["services"]["my-service"]["networks"] == ["my-network"]
    assert result["networks"]["my-network"] == {}


### x-default handling


def test_keeps_service_named_default_unchanged(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  default:
    image: my-image
""")

    result = convert_compose_to_helm_values(compose_path)

    assert "default" in result["services"]
    assert result["services"]["default"]["image"] == "my-image"


def test_renames_service_with_x_default_to_default(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  calculator_improvement:
    image: my-image
    x-default: true
""")

    result = convert_compose_to_helm_values(compose_path)

    # Verify that service name changed to "default"
    assert "default" in result["services"]
    assert "calculator_improvement" not in result["services"]
    assert result["services"]["default"]["image"] == "my-image"

    # Ensure x-default is not in the final output
    assert "x-default" not in result["services"]["default"]


def test_service_named_default_takes_precedence_over_x_default(
    tmp_compose: TmpComposeFixture,
) -> None:
    compose_path = tmp_compose("""
services:
  default:
    image: default-image
  other-service:
    image: other-image
    x-default: true
""")

    result = convert_compose_to_helm_values(compose_path)

    # The service named "default" should remain, not be overwritten
    assert result["services"]["default"]["image"] == "default-image"
    assert "other-service" in result["services"]


@pytest.mark.parametrize(
    "first_service,second_service",
    [
        ("aaa-service", "zzz-service"),  # First alphabetically is first in YAML
        ("zzz-service", "aaa-service"),  # Last alphabetically is first in YAML
    ],
)
def test_first_service_renamed_to_default_when_multiple_services(
    tmp_compose: TmpComposeFixture,
    first_service: str,
    second_service: str,
) -> None:
    compose_path = tmp_compose(f"""
services:
  {first_service}:
    image: first-image
  {second_service}:
    image: second-image
""")

    result = convert_compose_to_helm_values(compose_path)

    # First service (in YAML order) should be renamed to "default"
    assert "default" in result["services"]
    assert result["services"]["default"]["image"] == "first-image"
    assert second_service in result["services"]
    assert first_service not in result["services"]


def test_single_service_not_renamed_to_default(tmp_compose: TmpComposeFixture) -> None:
    compose_path = tmp_compose("""
services:
  my-service:
    image: my-image
""")

    result = convert_compose_to_helm_values(compose_path)

    # Single service should keep its original name
    assert "my-service" in result["services"]
    assert "default" not in result["services"]

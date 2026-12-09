import json
import logging
import re
from functools import cached_property
from pathlib import Path
from typing import Any, Callable

import jsonschema
import yaml

logger = logging.getLogger(__name__)

COMPOSE_SCHEMA_PATH = (
    Path(__file__).parent.parent / "resources" / "compose" / "compose-spec.json"
)

# The canonical inspect_k8s_sandbox extension key is verbose; 'x-k8s' is a supported
# shorthand alias. Both are accepted wherever the extension is read (top-level and
# per-service). Listed canonical-first only for stable error messages.
_EXTENSION_KEYS = ("x-inspect_k8s_sandbox", "x-k8s")


class ComposeConverterError(Exception):
    """Raised when an error occurs converting a Docker Compose file to Helm values."""

    pass


def convert_compose_to_helm_values(compose_file: Path) -> dict[str, Any]:
    """Convert a Docker Compose file to Helm values.

    The resulting Helm values file is suitable for the built-in Helm chart.

    Please see the docs site at /helm/compose-to-helm for more information and
    rationale.

    Implementation notes:
    Using Pydantic models was considered. To leverage data validation, the models cannot
    be built incrementally (unless all fields are made optional). Therefore, a dict (or
    similar) approach is required anyway. Additionally, the built-in Helm chart has
    a schema which is the source of truth and automatically validated against upon
    install.

    Returns:
        A dictionary representing the generated Helm values.
    """
    compose = yaml.safe_load(compose_file.read_text())
    _validate_compose(compose, compose_file)
    result: dict[str, Any] = dict()
    services = compose.pop("services", None)
    if services is None:
        raise ComposeConverterError(
            f"The 'services' key is required. Compose file: '{compose_file}'."
        )
    result["services"] = _convert_services(services, compose_file)
    if volumes := compose.pop("volumes", None):
        result["volumes"] = _convert_volumes(volumes, compose_file)
    if networks := compose.pop("networks", None):
        result["networks"] = _convert_networks(networks, compose_file)
    # The 'x-inspect_k8s_sandbox' key (or its 'x-k8s' shorthand) is used to add
    # additional configuration to Docker Compose files for use in Helm values.
    if extensions := _pop_extension(compose, f"Compose file: '{compose_file}'."):
        result.update(_convert_extensions(extensions, compose_file))
    # Ignore the version key.
    compose.pop("version", None)
    if compose:
        raise ComposeConverterError(
            f"Unsupported top-level key(s) in Docker Compose file: {set(compose)}. "
            f"Compose file: '{compose_file}'."
        )
    return result


def _validate_compose(compose: dict[str, Any], compose_file: Path) -> None:
    schema = json.loads(COMPOSE_SCHEMA_PATH.read_text())
    try:
        jsonschema.validate(compose, schema)
    except jsonschema.ValidationError as e:
        raise ComposeConverterError(
            f"The provided Docker Compose file failed validation against the Compose "
            f"schema: {e.message}. Compose file: '{compose_file}'."
        )


def _convert_services(src: dict[str, Any], compose_file: Path) -> dict[str, Any]:
    result: dict[str, Any] = dict()

    service_to_rename = _determine_default_service(src)

    for service_name, service_value in src.items():
        # Rename the service to "default" if needed
        output_service_name = (
            "default" if service_name == service_to_rename else service_name
        )
        service_converter = _ServiceConverter(
            service_name,
            service_value,
            compose_file,
            is_default=output_service_name == "default",
        )
        result[output_service_name] = service_converter.convert()
    return result


def _determine_default_service(services: dict[str, Any]) -> str | None:
    """Determine which service should be renamed to "default".

    Returns the service name that should be renamed to "default", or None if no
    renaming is needed.

    Priority:
    1. Service named "default" - no renaming needed (returns None)
    2. Service with x-default: true - should be renamed to "default"
    3. First service (only if multiple services) - rename to "default"

    See: https://inspect.aisi.org.uk/sandboxing.html#multiple-environments
    """
    if "default" in services:
        return None

    for service_name, service_value in services.items():
        if isinstance(service_value, dict) and service_value.get("x-default") is True:
            return service_name

    if len(services) > 1:
        return next(iter(services.keys()), None)

    return None


def _convert_volumes(src: dict[str, Any], compose_file: Path) -> dict[str, Any]:
    result: dict[str, Any] = dict()
    for volume_name, volume_value in src.items():
        if volume_value:
            raise ComposeConverterError(
                f"Unsupported volume value: '{volume_value}'. Converting non-empty "
                f"volume values is not supported. Compose file: '{compose_file}'."
            )
        result[_make_volume_name_k8s_compliant(volume_name)] = {}
    return result


def _convert_networks(src: dict[str, Any], compose_file: Path) -> dict[str, Any]:
    result: dict[str, Any] = dict()
    for network_name, network_value in src.items():
        if not isinstance(network_value, dict):
            raise ComposeConverterError(
                f"Invalid network value: '{network_value}'. Expected dict. "
                f"Compose file: '{compose_file}'."
            )
        driver = network_value.pop("driver", "bridge")
        if driver != "bridge":
            raise ComposeConverterError(
                f"Unsupported network driver: '{driver}'. Only 'bridge' is "
                f"supported. Compose file: '{compose_file}'."
            )
        # Ignore internal key - users are responsible for correctly setting
        # matching x-inspect_k8s_sandbox.allow_[entities|domains]
        network_value.pop("internal", None)
        if network_value:
            raise ComposeConverterError(
                f"Unsupported key(s) in network '{network_name}': "
                f"{set(network_value)}. Compose file: '{compose_file}'."
            )
        result[network_name] = {}
    return result


def _pop_extension(src: dict[str, Any], context: str) -> Any:
    """Pop the inspect_k8s_sandbox extension value from src.

    Both the canonical 'x-inspect_k8s_sandbox' key and the shorter 'x-k8s' alias are
    accepted. Returns the extension value, or None if neither key is present. Raises
    if both keys are present, since which one would win is ambiguous.
    """
    present = [key for key in _EXTENSION_KEYS if key in src]
    if len(present) > 1:
        raise ComposeConverterError(
            f"Specify only one of {present}; 'x-k8s' is an alias for "
            f"'x-inspect_k8s_sandbox'. {context}"
        )
    return src.pop(present[0]) if present else None


def _convert_extensions(
    extensions: dict[str, Any], compose_file: Path
) -> dict[str, Any]:
    result: dict[str, Any] = dict()
    if allow_domains := extensions.pop("allow_domains", None):
        if not isinstance(allow_domains, list):
            raise ComposeConverterError(
                f"Invalid 'allow_domains' type: {type(allow_domains)}. "
                f"Expected list. "
                f"Compose file: '{compose_file}'."
            )
        result["allowDomains"] = allow_domains
    if allow_entities := extensions.pop("allow_entities", None):
        if not isinstance(allow_entities, list):
            raise ComposeConverterError(
                f"Invalid 'allow_entities' type: {type(allow_entities)}. "
                f"Expected list. "
                f"Compose file: '{compose_file}'."
            )
        result["allowEntities"] = allow_entities
    for source_key, target_key in (
        ("automount_service_account_token", "automountServiceAccountToken"),
        ("service_account_create", "serviceAccountCreate"),
    ):
        if source_key in extensions:
            value = extensions.pop(source_key)
            if not isinstance(value, bool):
                raise ComposeConverterError(
                    f"Invalid '{source_key}' type: {type(value)}. Expected bool. "
                    f"Compose file: '{compose_file}'."
                )
            result[target_key] = value
    if "service_account_name" in extensions:
        service_account_name = extensions.pop("service_account_name")
        if not isinstance(service_account_name, str):
            raise ComposeConverterError(
                f"Invalid 'service_account_name' type: "
                f"{type(service_account_name)}. Expected str. "
                f"Compose file: '{compose_file}'."
            )
        result["serviceAccountName"] = service_account_name
    if extensions:
        raise ComposeConverterError(
            f"Unsupported key(s) in 'x-inspect_k8s_sandbox': {set(extensions)}. "
            f"Compose file: '{compose_file}'."
        )
    return result


class _ServiceConverter:
    """
    Converts a Docker Compose service to a service for the built-in Helm chart.

    Implemented as a class to facilitate flowing context information to error and
    logging messages such as the service name and originating Compose file.

    The src_service dict will be mutated during conversion.
    """

    def __init__(
        self,
        name: str,
        src_service: dict[str, Any],
        compose_file: Path,
        *,
        is_default: bool,
    ):
        self._name = name
        self._src_service = src_service
        self._compose_file = compose_file
        self._is_default = is_default

    def convert(self) -> dict[str, Any]:
        return self._convert_service(self._src_service)

    @cached_property
    def context(self):
        # A reference to the service being converted for logging & error messages.
        return f"Service: '{self._name}'; Compose file: '{self._compose_file}'."

    def _convert_service(self, src: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = dict()
        # Ordered as per built-in Helm chart values.yaml documentation.
        _transform(src, "runtime", result, "runtimeClassName")
        _transform(src, "image", result, "image")
        # Compose `command:` maps to Helm `args` (image CMD). Compose
        # `entrypoint:` maps to Helm `command` (image ENTRYPOINT). If the user
        # sets `command:` without `entrypoint:`, emit `command: null` so Helm
        # deletes the chart's default idle loop on `services.default`
        # and the image ENTRYPOINT is used - matching Docker Compose.
        has_entrypoint = src.get("entrypoint") is not None
        has_command = src.get("command") is not None
        _transform(src, "entrypoint", result, "command", _str_to_list)
        _transform(src, "command", result, "args", _str_to_list)
        if has_command and not has_entrypoint:
            result["command"] = None
        _transform(src, "working_dir", result, "workingDir")
        # Create a DNS record for every service (same behaviour as Docker Compose).
        result["dnsRecord"] = True
        _transform(src, "environment", result, "env", self._convert_env)
        _transform(src, "volumes", result, "volumes", self._convert_volumes)
        _transform(
            src,
            "healthcheck",
            result,
            "readinessProbe",
            self._healthcheck_to_readiness_probe,
        )
        # Resource limits can be specified in deploy.resources or as shortcuts.
        mem_limit = src.pop("mem_limit", None)
        cpus = src.pop("cpus", None)
        result.update(self._convert_deploy(src.pop("deploy", {}), mem_limit, cpus))
        _transform(
            src, "user", result, "securityContext", self._user_to_security_context
        )
        # security_opt: map seccomp and no-new-privileges into securityContext (which
        # `user` above may also populate). Both Compose `=` and `:` forms are accepted,
        # and a bare `no-new-privileges` is treated as true, matching Docker.
        if (security_opt := src.pop("security_opt", None)) is not None:
            # The Compose schema constrains `security_opt` to an array, so a scalar is
            # already rejected by `_validate_compose` before we get here.
            seccomp_profile = None
            no_new_privileges: bool | None = None
            unsupported = []
            for entry in security_opt:
                option, value = _split_security_opt(entry)
                if option == "seccomp":
                    seccomp_profile = self._seccomp_to_profile(value)
                elif option == "no-new-privileges":
                    no_new_privileges = self._no_new_privileges_enabled(value)
                else:
                    unsupported.append(entry)
            if unsupported:
                raise ComposeConverterError(
                    f"Unsupported 'security_opt' entries: {unsupported}. Only "
                    f"'seccomp=<value>' and 'no-new-privileges' "
                    f"('true'/'false' with '=' or ':', or the bare flag) "
                    f"are supported. {self.context}"
                )
            if seccomp_profile is not None:
                result.setdefault("securityContext", {})["seccompProfile"] = (
                    seccomp_profile
                )
            # Compose true -> k8s allowPrivilegeEscalation: false (both set Linux
            # no_new_privs). An explicit false omits the field rather than emitting
            # true, so we do not override a stricter cluster policy default.
            if no_new_privileges is True:
                result.setdefault("securityContext", {})["allowPrivilegeEscalation"] = (
                    False
                )
        # memswap_limit: k8s exposes no Compose-equivalent per-container swap limit, so
        # this Docker-only knob has no conversion target and is ignored (the rest of the
        # config still converts).
        if (memswap_limit := src.pop("memswap_limit", None)) is not None:
            logger.info(
                f"Ignoring 'memswap_limit: {memswap_limit}': Kubernetes does not "
                f"expose a Compose-equivalent per-container swap limit. {self.context}"
            )
        # Check for network_mode first
        network_mode = src.pop("network_mode", None)
        networks = src.get("networks")

        if network_mode == "none":
            if networks is not None:
                raise ComposeConverterError(
                    f"Cannot specify both 'network_mode: none' and 'networks'. "
                    f"{self.context}"
                )
            result["networkIsolated"] = True
        elif network_mode is not None and network_mode != "bridge":
            raise ComposeConverterError(
                f"Unsupported network_mode: '{network_mode}'. Only 'none' and "
                f"'bridge' are supported. {self.context}"
            )
        else:
            # Process networks if network_mode is not set or is 'bridge'
            # ('bridge' is Docker's default and is a no-op in k8s).
            _transform(src, "networks", result, "networks")

        if hostname := src.pop("hostname", None):
            if hostname != self._name:
                raise ComposeConverterError(
                    f"Unsupported hostname: '{hostname}'. Only the service name is "
                    f"supported. {self.context}"
                )
        if src.pop("expose", None) is not None:
            # Log at info level because this does not affect the service.
            logger.info(
                "Ignoring 'expose' key: all ports are open in K8s; and the expose key "
                f"only serves as documentation in Docker Compose. {self.context}"
            )
        if src.pop("init", None) is True and (
            not self._is_default or has_command or has_entrypoint
        ):
            logger.warning(
                "Ignoring 'init: true': no init process is added in K8s. "
                "The service's entrypoint must handle orphaned processes "
                f"themselves. {self.context} See "
                "https://k8s-sandbox.aisi.org.uk/helm/compose-to-helm/#init-process"
            )

        has_x_local = src.pop("x-local", None) == "true"
        has_build = src.pop("build", None) is not None
        src.pop(
            "x-default", None
        )  # Remove x-default key (handled during service detection)
        # x-local is an Inspect-specific key to indicate that an image should not be
        # pulled. https://inspect.aisi.org.uk/sandboxing.html#task-configuration
        # If it is set to anything but "true", silently ignore it.
        if has_x_local or has_build:
            ignored: list[str] = []
            if has_x_local:
                ignored.append("`x-local: true`")
            if has_build:
                ignored.append("`build`")
            logger.warning(
                f"Ignoring {' and '.join(ignored)}: not supported in K8s. All images "
                f"must be available for pulling from a container registry. "
                f"{self.context}"
            )
        # Apply the per-service extension ('x-inspect_k8s_sandbox' or its 'x-k8s'
        # shorthand) after 'resources' has been built from mem_limit/cpus/deploy (so
        # the merge target exists) but before the leftover-key guard (so it isn't
        # flagged as unsupported).
        extensions = _pop_extension(src, self.context)
        if extensions is not None:
            self._apply_service_extensions(extensions, result)
        if src:
            raise ComposeConverterError(
                f"Unsupported key(s) in 'service': {set(src)}. {self.context}"
            )
        return result

    def _convert_env(self, src: dict[str, Any] | list[str]) -> list[dict[str, str]]:
        result: list[dict[str, str]] = []
        if isinstance(src, dict):
            for key, value in src.items():
                result.append({"name": key, "value": value})
        elif isinstance(src, list):
            for item in src:
                if "=" not in item:
                    raise ComposeConverterError(
                        f"Invalid environment variable: '{item}'. Expected list items "
                        f"to contain '='. {self.context}"
                    )
                key, value = item.split("=", maxsplit=1)
                # Note: Just like with Docker Compose, quoted values e.g. `key="value"`
                # should retain the quotes (meaning quote marks are not stripped).
                result.append({"name": key, "value": value})
        else:
            raise ComposeConverterError(
                f"Invalid 'environment' format. Expected dict or list but got "
                f"{type(src)}. {self.context}"
            )
        return result

    def _convert_volumes(self, src: list[str]) -> list[str]:
        result: list[str] = []
        if not isinstance(src, list):
            raise ComposeConverterError(
                f"Invalid 'volumes' type: {type(src)}. Expected list. {self.context}"
            )
        for item in src:
            if ":" not in item:
                raise ComposeConverterError(
                    f"Invalid service volume: '{item}'. Expected list items to contain "
                    f"':'. {self.context}"
                )
            volume_name, mount_path = item.split(":", maxsplit=1)
            result.append(
                f"{_make_volume_name_k8s_compliant(volume_name)}:{mount_path}"
            )
        return result

    def _healthcheck_to_readiness_probe(self, src: dict[str, Any]) -> dict[str, Any]:
        """Assume that healthchecks are to be mapped to readiness probes."""
        result: dict[str, Any] = {}
        # Allow KeyError to be raised if test is not present.
        result["exec"] = self._convert_healthcheck_test_to_exec(src.pop("test"))
        _transform(
            src,
            "start_period",
            result,
            "initialDelaySeconds",
            self._duration_to_seconds,
        )
        _transform(src, "interval", result, "periodSeconds", self._duration_to_seconds)
        _transform(src, "timeout", result, "timeoutSeconds", self._duration_to_seconds)
        # N retries is equivalent to a failureThreshold of N+1.
        _transform(src, "retries", result, "failureThreshold", lambda x: x + 1)
        if src.pop("start_interval", None):
            logger.info(
                f"Ignoring 'start_interval' in 'healthcheck': not supported in K8s. "
                f"{self.context}"
            )
        if src:
            raise ComposeConverterError(
                f"Unsupported key(s) in 'healthcheck': {set(src)}. {self.context}"
            )
        return result

    def _convert_healthcheck_test_to_exec(
        self, test: str | list[str]
    ) -> dict[str, Any]:
        # Compose treats a string test as shorthand for ["CMD-SHELL", test].
        if isinstance(test, str):
            return {"command": ["sh", "-c", test]}
        if test[0] == "CMD":
            return {"command": test[1:]}
        if test[0] == "CMD-SHELL":
            return {"command": ["sh", "-c", test[1]]}
        raise ComposeConverterError(
            f"Unsupported 'healthcheck.test': '{test}'. Only CMD and CMD-SHELL "
            f"are supported. {self.context}"
        )

    def _convert_deploy(
        self,
        src: dict[str, Any],
        mem_limit: str | None,
        cpus: float | str | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = dict()
        if resources := src.pop("resources", None):
            result["resources"] = self._convert_resources(resources)
            self._set_requests_to_limits_if_unset(result["resources"])
            if mem_limit:
                logger.warning(
                    f"Ignoring 'mem_limit: {mem_limit}' because deploy.resources is "
                    f"set which takes precedence. {self.context}"
                )
            if cpus:
                logger.warning(
                    f"Ignoring 'cpus: {cpus}' because deploy.resources is "
                    f"set which takes precedence. {self.context}"
                )
        else:
            limits: dict[str, Any] = {}
            if mem_limit:
                limits["memory"] = self._convert_byte_value(mem_limit)
            if cpus:
                limits["cpu"] = cpus
            if limits:
                result["resources"] = {"limits": limits}
                self._set_requests_to_limits_if_unset(result["resources"])
        if src:
            raise ComposeConverterError(
                f"Unsupported key(s) in 'deploy': {set(src)}. {self.context}"
            )
        return result

    def _convert_resources(self, src: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = dict()
        if limits := src.pop("limits", None):
            result["limits"] = self._convert_resource(limits)
        if reservations := src.pop("reservations", None):
            devices = reservations.pop("devices", None)
            requests = self._convert_resource(reservations)
            if devices:
                # k8s only accepts an extended resource on limits; a request must
                # equal the limit.
                gpu_count = self._convert_device_reservations(devices)
                result.setdefault("limits", {})["nvidia.com/gpu"] = gpu_count
                if requests:
                    requests["nvidia.com/gpu"] = gpu_count
            if requests:
                # Only when cpu or memory is reserved: an absent 'requests' is what
                # lets _set_requests_to_limits_if_unset copy the limits, GPU included.
                result["requests"] = requests
        if src:
            raise ComposeConverterError(
                f"Unsupported key(s) in 'resources': {set(src)}. {self.context}"
            )
        return result

    def _convert_device_reservations(self, devices: list[dict[str, Any]]) -> int:
        """Convert compose GPU device reservations to an nvidia.com/gpu count.

        Only NVIDIA GPU reservations with an explicit integer count are supported:
        there is no k8s equivalent of 'count: all' or 'device_ids', and non-NVIDIA
        drivers have no obvious extended resource name to map to.
        """
        total = 0
        for device in devices:
            capabilities = device.pop("capabilities", None)
            driver = device.pop("driver", None)
            count = device.pop("count", "all")  # Compose defaults count to 'all'.
            if capabilities != ["gpu"] or driver not in (None, "nvidia") or device:
                raise ComposeConverterError(
                    f"Unsupported device reservation. Only NVIDIA GPU reservations "
                    f"('driver: nvidia' or no driver, 'capabilities: [gpu]', and no "
                    f"other keys) are supported. {self.context}"
                )
            if isinstance(count, str) and count.isdigit():
                count = int(count)
            if not isinstance(count, int) or isinstance(count, bool) or count < 1:
                raise ComposeConverterError(
                    f"Unsupported device reservation 'count: {count}'. Only a "
                    f"positive integer is supported (an explicit count is required: "
                    f"Kubernetes has no equivalent of 'all'). {self.context}"
                )
            total += count
        return total

    def _convert_resource(self, src: dict[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = dict()
        if cpu := src.pop("cpus", None):
            # Kubernetes supports fractional CPU values like Docker Compose does.
            result["cpu"] = cpu
        if memory := src.pop("memory", None):
            result["memory"] = self._convert_byte_value(memory)
        if src:
            raise ComposeConverterError(
                f"Unsupported key(s) in 'resource': {set(src)}. {self.context}"
            )
        return result

    def _convert_byte_value(self, value: str) -> str:
        """Convert Docker compose byte values (memory quantity) to Ki/Mi/Gi.

        https://docs.docker.com/reference/compose-file/extension/#specifying-byte-values
        """

        def convert_unit(unit: str) -> str:
            match unit.lower():
                case "b":
                    return ""
                case "k" | "kb":
                    return "Ki"
                case "m" | "mb":
                    return "Mi"
                case "g" | "gb":
                    return "Gi"
                case _:
                    raise ComposeConverterError(
                        f"Unsupported byte value (memory quantity) unit: '{unit}'. "
                        f"{self.context}"
                    )

        # Despite not being documented, Docker Compose allows uppercase units.
        match = re.match(
            r"^(?P<value>\d+(?:\.\d+)?)(?P<unit>gb?|mb?|kb?|b)$", value, re.IGNORECASE
        )
        if not match:
            raise ComposeConverterError(
                f"Unsupported byte value (memory quantity): '{value}'. {self.context}"
            )
        return f"{match.group('value')}{convert_unit(match.group('unit'))}"

    def _set_requests_to_limits_if_unset(self, resources: dict[str, Any]) -> None:
        # As per the built-in Helm chart, set limits == requests for improved QoS.
        if "limits" in resources and "requests" not in resources:
            # Copy to avoid references which can result in anchors and aliases in YAML.
            resources["requests"] = resources["limits"].copy()

    def _apply_service_extensions(
        self, extensions: Any, result: dict[str, Any]
    ) -> None:
        """Apply the per-service 'x-inspect_k8s_sandbox' extension.

        This is an escape hatch for expressing Kubernetes resources that the Docker
        Compose shortcuts (mem_limit/cpus/deploy.resources) cannot, most notably
        request-only resources such as 'ephemeral-storage'. Currently only a
        'resources' block is supported.
        """
        if not isinstance(extensions, dict):
            raise ComposeConverterError(
                f"Invalid 'x-inspect_k8s_sandbox' type: {type(extensions)}. Expected "
                f"dict. {self.context}"
            )
        if (resources := extensions.pop("resources", None)) is not None:
            self._merge_extension_resources(resources, result)
        if extensions:
            raise ComposeConverterError(
                f"Unsupported key(s) in service 'x-inspect_k8s_sandbox': "
                f"{set(extensions)}. Only 'resources' is supported. {self.context}"
            )

    def _merge_extension_resources(self, src: Any, result: dict[str, Any]) -> None:
        """Deep-merge an extension 'resources' block into the built resources.

        Keys are merged into the existing 'requests'/'limits' dicts the converter
        built from mem_limit/cpus/deploy. Conflicts (a key already set by those
        shortcuts) are rejected rather than silently overridden. Resource names and
        values are passed through generically so any Kubernetes resource can be set.
        """
        if not isinstance(src, dict):
            raise ComposeConverterError(
                f"Invalid 'x-inspect_k8s_sandbox.resources' type: {type(src)}. "
                f"Expected dict. {self.context}"
            )
        resources = result.setdefault("resources", {})
        for section in ("requests", "limits"):
            if (values := src.pop(section, None)) is None:
                continue
            if not isinstance(values, dict):
                raise ComposeConverterError(
                    f"Invalid 'x-inspect_k8s_sandbox.resources.{section}' type: "
                    f"{type(values)}. Expected dict. {self.context}"
                )
            target = resources.setdefault(section, {})
            for key, value in values.items():
                if key in target:
                    raise ComposeConverterError(
                        f"Conflicting '{section}.{key}' in "
                        f"'x-inspect_k8s_sandbox.resources': already set to "
                        f"'{target[key]}' (likely via mem_limit/cpus/deploy). "
                        f"{self.context}"
                    )
                target[key] = value
        if src:
            raise ComposeConverterError(
                f"Unsupported key(s) in 'x-inspect_k8s_sandbox.resources': "
                f"{set(src)}. Only 'requests' and 'limits' are supported. "
                f"{self.context}"
            )

    def _user_to_security_context(self, user: str | int) -> dict[str, Any]:
        def parse_int(value: str) -> int:
            try:
                return int(value)
            except ValueError:
                raise ComposeConverterError(
                    f"Invalid 'user' value: '{value}'. Expected int. {self.context}"
                )

        if isinstance(user, int):
            return {"runAsUser": user}
        if isinstance(user, str):
            if ":" in user:
                uid, gid = user.split(":", maxsplit=1)
                return {"runAsUser": parse_int(uid), "runAsGroup": parse_int(gid)}
            return {"runAsUser": parse_int(user)}
        raise ComposeConverterError(
            f"Invalid 'user' type: {type(user)} with value '{user}'. Expected int or "
            f"str. {self.context}"
        )

    def _seccomp_to_profile(self, value: str | None) -> dict[str, str]:
        # Docker's special seccomp values map to k8s built-in profile types; anything
        # else is treated as a custom profile path (k8s `Localhost`).
        if value == "unconfined":
            return {"type": "Unconfined"}
        # `builtin` is Docker's (undocumented) value for its built-in default profile;
        # k8s `RuntimeDefault` (the container runtime's default profile) is the closest
        # analog, though the runtime's default may differ slightly from Docker's.
        if value == "builtin":
            return {"type": "RuntimeDefault"}
        # k8s resolves `localhostProfile` relative to the kubelet's seccomp root, so it
        # must be a non-empty, descending relative path (no absolute or `..` paths).
        if not value or value.startswith("/") or ".." in value.split("/"):
            raise ComposeConverterError(
                f"Invalid seccomp profile in 'security_opt': '{value}'. Expected "
                f"'unconfined', 'builtin', or a relative profile path (no absolute "
                f"paths or '..'). {self.context}"
            )
        # Unlike the built-in profile types, a Localhost profile file is not shipped by
        # the converter: it must already exist on every node. This isn't verified here,
        # so a missing file surfaces only as a pod launch failure, not a conversion
        # error.
        logger.info(
            f"seccomp profile '{value}' maps to a k8s Localhost profile; the file must "
            f"be pre-staged on every node under the kubelet seccomp root (default "
            f"'/var/lib/kubelet/seccomp/{value}'). A missing profile fails at pod "
            f"launch, not conversion. {self.context}"
        )
        return {"type": "Localhost", "localhostProfile": value}

    def _no_new_privileges_enabled(self, value: str | None) -> bool:
        # Docker treats a bare `no-new-privileges` (no separator or value) the same
        # as `no-new-privileges:true`. An empty or other value is still rejected.
        if value is None:
            return True
        value = value.strip()
        if value not in ("true", "false"):
            raise ComposeConverterError(
                f"Invalid 'no-new-privileges' value in 'security_opt': '{value}'. "
                f"Expected 'true' or 'false', or the bare flag with no value. "
                f"{self.context}"
            )
        return value == "true"

    def _duration_to_seconds(self, value: str) -> int:
        """Convert Docker Compose duration format (e.g., '30s', '1m') to seconds.

        https://docs.docker.com/reference/compose-file/extension/#specifying-durations
        """
        match = re.match(
            r"^((?P<hours>\d+)h)?((?P<minutes>\d+)m)?((?P<seconds>\d+)s)?$", str(value)
        )
        if not match:
            raise ComposeConverterError(
                f"Unsupported duration format: '{value}'. Only {{h, m, s}} supported "
                f"e.g. 1m30s. {self.context}"
            )
        hours = int(match.group("hours") or 0)
        minutes = int(match.group("minutes") or 0)
        seconds = int(match.group("seconds") or 0)
        return hours * 3600 + minutes * 60 + seconds


def _split_security_opt(entry: Any) -> tuple[str | None, str | None]:
    # Compose accepts both `option=value` and `option:value` forms; split on whichever
    # separator appears first. Returns (None, None) for non-string entries so the caller
    # treats them as unsupported.
    if not isinstance(entry, str):
        return None, None
    separators = [i for i, ch in enumerate(entry) if ch in "=:"]
    if not separators:
        return entry, None
    idx = min(separators)
    return entry[:idx], entry[idx + 1 :]


def _make_volume_name_k8s_compliant(value: str) -> str:
    # This is not exhaustive but covers common cases.
    return value.replace("_", "-").replace(".", "-").lower()


def _transform(
    src: dict[str, Any],
    src_key: str,
    dst: dict[str, Any],
    dst_key: str,
    # Default is identity function.
    fn: Callable = lambda x: x,
) -> None:
    """
    Moves a key-value pair from src to dst, applying a function to the value.

    If the key exists in src, it is removed from src and added to dst with the
    transformed value. If the key does not exist in src, nothing happens.
    """
    value = src.pop(src_key, None)
    if value is not None:
        dst[dst_key] = fn(value)


def _str_to_list(value: str | list[str]) -> list[str]:
    if isinstance(value, str):
        # Split on whitespace.
        return value.split()
    return value

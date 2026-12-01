from unittest.mock import MagicMock

import pytest
import yaml
from kubernetes.stream.ws_client import WSClient  # type: ignore

from k8s_sandbox._pod.error import ExecutableNotFoundError
from k8s_sandbox._pod.get_returncode import (
    GetReturncodeError,
    get_returncode,
)


@pytest.fixture
def mock_response() -> WSClient:
    mock_client: WSClient = MagicMock()
    mock_client.is_open.return_value = False
    return mock_client


def test_get_returncode_with_none(mock_response: WSClient) -> None:
    mock_response.read_channel.return_value = None

    with pytest.raises(GetReturncodeError) as e:
        get_returncode(mock_response)

    assert "because it was empty" in str(e.value)


def test_get_returncode_with_empty_response(mock_response: WSClient) -> None:
    mock_response.read_channel.return_value = ""

    with pytest.raises(GetReturncodeError) as e:
        get_returncode(mock_response)

    assert "because it was empty" in str(e.value)


def test_get_returncode_with_empty_yaml_response(mock_response: WSClient) -> None:
    mock_response.read_channel.return_value = yaml.dump({})

    with pytest.raises(GetReturncodeError) as e:
        get_returncode(mock_response)

    assert "because it did not contain a `status` key" in str(e.value)


def test_get_returncode_with_no_status(mock_response: WSClient) -> None:
    mock_response.read_channel.return_value = yaml.dump({"metadata": {}, "foo": "bar"})

    with pytest.raises(GetReturncodeError) as e:
        get_returncode(mock_response)

    assert "because it did not contain a `status` key" in str(e.value)


def test_get_returncode_with_real_success_response(mock_response: WSClient) -> None:
    mock_response.read_channel.return_value = yaml.dump(
        {"metadata": {}, "status": "Success"}
    )

    assert get_returncode(mock_response) == 0


def test_get_returncode_failure(mock_response: WSClient) -> None:
    mock_response.read_channel.return_value = yaml.dump(
        {
            "status": "Failure",
            "details": {
                "causes": [
                    {"reason": "Foo", "message": "bar"},
                    {"reason": "ExitCode", "message": "42"},
                ]
            },
        }
    )

    assert get_returncode(mock_response) == 42


def test_get_returncode_real_non_zero_response(mock_response: WSClient) -> None:
    mock_response.read_channel.return_value = yaml.dump(
        {
            "metadata": {},
            "status": "Failure",
            "message": "command terminated with non-zero exit code: error executing command [bash -c timeout 1 sleep 10], exit code 124",  # noqa: E501
            "reason": "NonZeroExitCode",
            "details": {"causes": [{"reason": "ExitCode", "message": "124"}]},
        }
    )

    assert get_returncode(mock_response) == 124


def test_get_returncode_real_no_exit_code_response(mock_response: WSClient) -> None:
    mock_response.read_channel.return_value = yaml.dump(
        {
            "metadata": {},
            "status": "Failure",
            "message": 'Internal error occurred: error executing command in container: failed to exec in container: failed to create exec "d5b4b8c74fd16c6f74b048f8d4349110071dd60c16867a057c77212115c319a7": cannot exec in a stopped state: unknown',  # noqa: E501
            "reason": "InternalError",
            "details": {
                "causes": [
                    {
                        "message": 'error executing command in container: failed to exec in container: failed to create exec "d5b4b8c74fd16c6f74b048f8d4349110071dd60c16867a057c77212115c319a7": cannot exec in a stopped state: unknown'  # noqa: E501
                    }
                ]
            },
            "code": 500,
        }
    )

    with pytest.raises(GetReturncodeError) as e:
        get_returncode(mock_response)

    assert "no entry in `details.causes` with `reason`=='ExitCode'" in str(e.value)


# What an API server sent for an exec that containerd refused before starting it.
REFUSED_EXEC_STATUS = b'{"status":"Failure","message":"Internal error occurred: error executing command in container: failed to exec in container: failed to load task: context deadline exceeded","reason":"InternalError","code":500}'  # noqa: E501


@pytest.mark.parametrize(
    "status",
    [
        pytest.param(REFUSED_EXEC_STATUS, id="no-details"),
        pytest.param(
            yaml.dump({"status": "Failure", "message": "refused", "details": {}}),
            id="no-causes",
        ),
        pytest.param(yaml.dump({"status": "Failure"}), id="no-message"),
    ],
)
def test_get_returncode_failure_without_causes(
    mock_response: WSClient, status: str | bytes
) -> None:
    mock_response.read_channel.return_value = status

    with pytest.raises(GetReturncodeError) as e:
        get_returncode(mock_response)

    assert "no entry in `details.causes` with `reason`=='ExitCode'" in str(e.value)


def test_get_returncode_when_response_is_open(mock_response: WSClient) -> None:
    mock_response.is_open.return_value = True

    with pytest.raises(AssertionError):
        get_returncode(mock_response)


@pytest.mark.parametrize("with_details", [True, False])
def test_get_returncode_raises_executable_not_found(
    mock_response: WSClient, with_details: bool
) -> None:
    msg = 'error executing command in container: failed to exec in container: failed to start exec "bc86b29519acde856dd5802268e326143c0b41d7a833a0a8396a02e9a2f6a13d": OCI runtime exec failed: executing processes for container: executing command "runuser -u foo /bin/sh" in sandbox: error finding executable "runuser" in PATH [/usr/local/sbin /usr/local/bin /usr/sbin /usr/bin /sbin /bin]: no such file or directory: unknown'  # noqa: E501
    status: dict[str, object] = {
        "status": "Failure",
        "message": msg,
        "reason": "InternalError",
    }
    if with_details:
        status["details"] = {"causes": [{"message": msg}]}
    mock_response.read_channel.return_value = yaml.dump(status)

    with pytest.raises(ExecutableNotFoundError) as e:
        get_returncode(mock_response)

    assert 'error finding executable "runuser"' in str(e.value)

"""What `send_command` raises for the Hub: the SDK's device error families, whatever zwave-js-server raised."""

from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from majordom_integration_sdk import (
    CommandRejectedError,
    DeviceNotFoundError,
    DeviceUnreachableError,
    IntegrationUnavailableError,
    InvalidCommandError,
    Platform,
)
from majordom_integration_sdk.schemas import DeviceCommand
from majordom_integration_sdk.testing import build_test_platform
from zwave_js_server.const import CommandClass, NodeStatus, SetValueStatus
from zwave_js_server.exceptions import (
    FailedZWaveCommand,
    InvalidState,
    NotConnected,
    NotFoundError,
    UnwriteableValue,
)
from zwave_js_server.model.node import Node
from zwave_js_server.model.value import SetValueResult

from majordom_zwave import ZwaveController

VALUE_ID = "38-0-targetValue"


def result(status: SetValueStatus) -> SetValueResult:
    return SetValueResult({"status": status})


def setup(
    controller: ZwaveController, set_value: Any = None, writeable: bool = True, status: NodeStatus = NodeStatus.ALIVE
):
    value = SimpleNamespace(
        value_id=VALUE_ID,
        command_class=CommandClass.SWITCH_MULTILEVEL,
        property_="targetValue",
        metadata=SimpleNamespace(writeable=writeable, readable=True, type="number", unit=None, states=None),
    )
    node = SimpleNamespace(
        node_id=5,
        status=status,
        values={VALUE_ID: value},
        async_set_value=AsyncMock(side_effect=set_value, return_value=result(SetValueStatus.SUCCESS)),
    )
    device = SimpleNamespace(id=uuid4(), physical_id=uuid4(), name="Dimmer")
    parameter = SimpleNamespace(id=uuid4(), name="Level", integration_data=SimpleNamespace(value_id=VALUE_ID))
    controller._nodes[device.physical_id] = cast(Node, node)  # noqa: SLF001
    return node, device, parameter


async def send(controller: ZwaveController, device: Any, parameter: Any, value: Any = 40):
    command = DeviceCommand(device_id=device.id, parameter_id=parameter.id, value=value)
    await controller.send_command(command, device, parameter)


@pytest.fixture
def controller(platform: Platform, monkeypatch: pytest.MonkeyPatch) -> ZwaveController:
    controller = ZwaveController(platform)
    monkeypatch.setattr(controller, "_update_device", AsyncMock())
    return controller


@pytest.fixture
def platform() -> Platform:
    return build_test_platform()


async def test_an_unknown_node_is_not_found(controller: ZwaveController):
    _, device, parameter = setup(controller)
    controller._nodes.clear()  # noqa: SLF001

    with pytest.raises(DeviceNotFoundError, match="not connected"):
        await send(controller, device, parameter)


@pytest.mark.parametrize("error", [NotConnected(), InvalidState("down"), IntegrationUnavailableError("lost")])
async def test_a_lost_server_makes_the_integration_unavailable(controller: ZwaveController, error: Exception):
    _, device, parameter = setup(controller, set_value=error)

    with pytest.raises(IntegrationUnavailableError) as raised:
        await send(controller, device, parameter)

    assert raised.value.__cause__ is error


async def test_a_command_without_ack_is_unreachable(controller: ZwaveController):
    error = FailedZWaveCommand("1", 202, "Failed to send the command after 3 attempts")
    _, device, parameter = setup(controller, set_value=error)

    with pytest.raises(DeviceUnreachableError, match="Node 5 didn't answer") as raised:
        await send(controller, device, parameter)

    assert not isinstance(raised.value, IntegrationUnavailableError)
    assert raised.value.__cause__ is error


async def test_a_value_zwave_js_cannot_find_is_not_found(controller: ZwaveController):
    _, device, parameter = setup(controller, set_value=NotFoundError("Value not found"))

    with pytest.raises(DeviceNotFoundError):
        await send(controller, device, parameter)


async def test_a_value_missing_on_the_node_is_invalid(controller: ZwaveController):
    node, device, parameter = setup(controller)
    node.values.clear()

    with pytest.raises(InvalidCommandError, match="not a value of this device"):
        await send(controller, device, parameter)


async def test_a_read_only_value_is_invalid(controller: ZwaveController):
    node, device, parameter = setup(controller, writeable=False)

    with pytest.raises(InvalidCommandError, match="read-only"):
        await send(controller, device, parameter)
    node.async_set_value.assert_not_called()


async def test_a_value_zwave_js_refuses_to_take_is_invalid(controller: ZwaveController):
    _, device, parameter = setup(controller, set_value=UnwriteableValue())

    with pytest.raises(InvalidCommandError):
        await send(controller, device, parameter)


async def test_a_value_that_cannot_be_converted_is_invalid_and_not_sent(controller: ZwaveController):
    node, device, parameter = setup(controller)

    with pytest.raises(InvalidCommandError, match="can't be set to nan") as raised:
        await send(controller, device, parameter, float("nan"))

    assert isinstance(raised.value.__cause__, ValueError)
    node.async_set_value.assert_not_called()


@pytest.mark.parametrize(
    "status",
    [
        SetValueStatus.NO_DEVICE_SUPPORT,
        SetValueStatus.ENDPOINT_NOT_FOUND,
        SetValueStatus.NOT_IMPLEMENTED,
        SetValueStatus.INVALID_VALUE,
    ],
)
async def test_a_status_for_a_command_that_cannot_be_sent_is_invalid(
    controller: ZwaveController, status: SetValueStatus
):
    _, device, parameter = setup(controller, set_value=lambda *_, **__: result(status))

    with pytest.raises(InvalidCommandError, match=status.name):
        await send(controller, device, parameter)


async def test_a_failed_status_is_rejected(controller: ZwaveController):
    _, device, parameter = setup(controller, set_value=lambda *_, **__: result(SetValueStatus.FAIL))

    with pytest.raises(CommandRejectedError, match="FAIL"):
        await send(controller, device, parameter)


async def test_a_command_to_a_sleeping_device_is_queued_without_an_answer(controller: ZwaveController):
    node, device, parameter = setup(controller, set_value=lambda *_, **__: None, status=NodeStatus.ASLEEP)

    await send(controller, device, parameter)

    assert node.async_set_value.call_args.kwargs["wait_for_result"] is False

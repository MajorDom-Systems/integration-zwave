"""The category a node is offered under: by its classes, and by its notifications once interviewed."""

from types import SimpleNamespace
from typing import Any, cast

import pytest
from majordom_integration_sdk.testing import RecordingControllerOutput
from zwave_js_server.const import CommandClass
from zwave_js_server.model.node import Node

from majordom_zwave import ZwaveController, mapper
from tests.helpers import discover, wait_until
from tests.network import MakeNetwork, MockNetwork


def node(generic: int, specific: int = 0, *command_classes: int) -> Node:
    key = lambda number: SimpleNamespace(key=number)  # noqa: E731
    endpoint = SimpleNamespace(command_classes=[SimpleNamespace(id=cc) for cc in command_classes])
    fake: Any = SimpleNamespace(
        device_class=SimpleNamespace(generic=key(generic), specific=key(specific)), endpoints={0: endpoint}, values={}
    )
    return cast(Node, fake)


def reporting(offered: Node, notification: str, variable: str) -> Node:
    value: Any = SimpleNamespace(command_class=CommandClass.NOTIFICATION, property_=notification, property_key=variable)
    offered.values["notification"] = value
    return offered


@pytest.mark.parametrize(
    "offered, category",
    [
        (node(0x40, 0x03), "security"),  # a keypad lock
        (node(0x40, 0x07), "security"),  # a garage door
        (node(0x10, 0x01, CommandClass.SWITCH_BINARY, CommandClass.DOOR_LOCK), "security"),  # by its command class only
        (node(0x40, 0x03, 0x83), "security"),  # with one the library doesn't know: User Credential
        (node(0x18, 0x01), "other"),
        (node(0x10, 0x01), None),  # a plug or a relay: what it drives may be a garage door
        (node(0x13, 0x01), None),
        (node(0x18, 0x01, CommandClass.SWITCH_BINARY), None),  # a wall controller with a relay
        (node(0x10, 0x01, CommandClass.SWITCH_COLOR), "light"),
        (reporting(node(0x10, 0x01), "Heat Alarm", "Heat sensor status"), None),  # its own overheating
        (reporting(node(0x10, 0x01), "Water Alarm", "Sensor status"), "leak_protection"),
        (node(0x10, 0x05), "security"),  # a siren
        (node(0x10, 0x06), "leak_protection"),
        (node(0x11, 0x01), "light"),
        (node(0x11, 0x06), "security"),  # a blind's motor
        (node(0x11, 0x08), "climate"),
        (node(0x08), "climate"),
        (node(0xA1, 0x07), "fire_protection"),
        (node(0x07, 0x01), None),  # a notification sensor: of what, its interview tells
        (node(0x20, 0x01), None),
        (node(0xFF), None),
    ],
)
def test_a_node_s_classes_tell_its_category(offered: Node, category: str | None):
    assert mapper.category(offered) == category


@pytest.mark.parametrize(
    "kind, category",
    [
        ("door_lock", "security"),
        ("barrier_operator", "security"),
        ("notification", "leak_protection"),
        ("switch", None),
    ],
)
async def test_an_interviewed_node_is_offered_under_its_category(
    controller: ZwaveController,
    output: RecordingControllerOutput,
    make_network: MakeNetwork,
    kind: str,
    category: str | None,
):
    await make_network([{"node": 5, "kind": kind}])
    await controller.start()
    await wait_until(lambda: output.received_discoveries, message="the node's discovery")
    assert output.received_discoveries[-1].device_category == category


async def test_a_lock_is_offered_as_one_the_moment_it_joins(
    controller: ZwaveController, output: RecordingControllerOutput, network: MockNetwork
):
    await controller.start()
    assert (await discover(controller, output, network, 5, "door_lock")).device_category == "security"

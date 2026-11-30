"""Lifecycle: start, restart, availability, losing the server, and devices that change behind the Hub's back."""

import asyncio
import contextlib
import sqlite3
from dataclasses import replace
from pathlib import Path
from uuid import UUID

import aiohttp
import pytest
from majordom_integration_sdk import Endpoint, IntegrationError, Platform
from majordom_integration_sdk.runtime import Pinned, Runtime, StatusKind
from majordom_integration_sdk.schemas.device import CredentialsType, ProvidedCredentials
from majordom_integration_sdk.testing import RecordingControllerOutput
from zwave_js_server.client import Client

from majordom_zwave import ZwaveController
from tests.helpers import command, pair, param, stored, wait_for_value, wait_until
from tests.network import MakeNetwork, MockNetwork, free_port

SWITCH = "37-0-targetValue"


async def restart(controller: ZwaveController, platform: Platform) -> ZwaveController:
    """Stop and start the integration again, with the Hub's data kept (a Hub restart)."""
    await controller.stop()
    again = ZwaveController(platform)
    again.peripherals, again.output = controller.peripherals, controller.output
    await again.start()
    return again


async def test_paired_devices_are_reconnected_after_a_restart(
    controller: ZwaveController, platform: Platform, output: RecordingControllerOutput, network: MockNetwork
):
    await controller.start()
    device = await pair(controller, output, network)
    output.connected_devices.clear()

    again = await restart(controller, platform)
    try:
        assert device.physical_id in output.connected_devices
        await network.report(5, "switch", True)
        assert await wait_for_value(output, param(device, SWITCH), lambda v: v is True)
        assert device.physical_id not in again.discoveries  # paired, not offered again
    finally:
        await again.stop()


async def test_a_new_rf_region_leaves_the_controller_running(controller: ZwaveController, platform: Platform):
    """The region is the server's: its container is recreated by the runtime, and the controller reconnects to it."""
    assert await controller.platform_facts_did_change(replace(platform, region="Europe"))


async def test_a_device_that_stops_answering_is_lost_and_found_again(
    controller: ZwaveController, output: RecordingControllerOutput, network: MockNetwork
):
    await controller.start()
    device = await pair(controller, output, network)
    switch = param(device, SWITCH)

    await network.silence(5)
    with contextlib.suppress(ConnectionError):  # it does not answer
        await command(controller, device, switch, True)
    await wait_until(lambda: device.physical_id in output.lost_devices, 10, "the device to be lost")
    lost = await stored(controller, device.physical_id)
    assert lost.available is False
    assert lost.last_error

    output.connected_devices.clear()
    await network.revive(5)
    await wait_until(lambda: device.physical_id in output.connected_devices, 10, "the device to come back")
    back = await stored(controller, device.physical_id)
    assert back.available is True
    assert back.last_error is None


async def test_a_dead_device_is_reported_unavailable_after_a_restart(
    controller: ZwaveController, platform: Platform, output: RecordingControllerOutput, network: MockNetwork
):
    await controller.start()
    device = await pair(controller, output, network)
    await network.silence(5)
    with contextlib.suppress(ConnectionError):
        await command(controller, device, param(device, SWITCH), True)
    await wait_until(lambda: device.physical_id in output.lost_devices, 10, "the device to be lost")
    output.lost_devices.clear()
    output.connected_devices.clear()

    again = await restart(controller, platform)
    try:
        assert device.physical_id in output.lost_devices
        assert device.physical_id not in output.connected_devices
    finally:
        await again.stop()


async def test_losing_the_server_loses_the_devices_and_it_reconnects_when_back(
    controller: ZwaveController, output: RecordingControllerOutput, network: MockNetwork
):
    await controller.start()
    device = await pair(controller, output, network)

    await network.drop_server()
    await wait_until(lambda: device.physical_id in output.lost_devices, 10, "the devices to be lost with the server")

    output.connected_devices.clear()
    await network.serve()
    await wait_until(lambda: device.physical_id in output.connected_devices, 15, "the reconnection")
    await network.report(5, "switch", True)
    assert await wait_for_value(output, param(device, SWITCH), lambda v: v is True)


async def test_it_reconnects_though_reporting_the_lost_server_failed(
    controller: ZwaveController,
    output: RecordingControllerOutput,
    network: MockNetwork,
    monkeypatch: pytest.MonkeyPatch,
):
    await controller.start()
    device = await pair(controller, output, network)
    lose_device = output.controller_did_lose_device
    failures = [sqlite3.OperationalError("database is locked")]  # the Hub's store, busy once

    async def busy_once(controller: ZwaveController, *, physical_id: UUID):
        if failures:
            raise failures.pop()
        await lose_device(controller, physical_id=physical_id)

    monkeypatch.setattr(output, "controller_did_lose_device", busy_once)
    await network.drop_server()
    await wait_until(lambda: not controller.connected, 10, "the server to be lost")

    output.connected_devices.clear()
    await network.serve()
    await wait_until(lambda: device.physical_id in output.connected_devices, 15, "the reconnection")


def reported(output: RecordingControllerOutput) -> list[str]:
    return [e.id for e in output.error_log if isinstance(e, IntegrationError)]


async def test_a_server_that_stays_lost_is_reported_until_it_is_back(
    controller: ZwaveController,
    output: RecordingControllerOutput,
    network: MockNetwork,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(ZwaveController, "REPORT_OUTAGE_AFTER", 1.0)
    await controller.start()
    device = await pair(controller, output, network)

    await network.drop_server()
    await wait_until(lambda: device.physical_id in output.lost_devices, 10, "the devices to be lost with the server")
    assert not output.errors  # one failed reconnect is no outage yet
    await wait_until(lambda: output.errors, 10, "the lost server to be reported")
    await asyncio.sleep(1.5)  # a few more failed reconnects
    assert list(output.errors) == ["server-unreachable"]

    await network.serve()
    await wait_until(lambda: not output.errors, 15, "the reconnection to resolve it")


async def test_a_server_that_keeps_dropping_the_connection_is_reported(
    controller: ZwaveController,
    output: RecordingControllerOutput,
    network: MockNetwork,
    monkeypatch: pytest.MonkeyPatch,
):
    """Each connection holds for a moment only: the drops add up to one outage, until a connection holds."""
    monkeypatch.setattr(ZwaveController, "REPORT_OUTAGE_AFTER", 1.0)
    await controller.start()

    for _ in range(6):
        await network.drop_server()
        await wait_until(lambda: not controller.connected, 10, "the drop")
        await network.serve()
        await wait_until(lambda: controller.connected, 10, "the reconnection")

    assert "server-unreachable" in reported(output)


async def test_a_server_lost_long_after_it_came_back_is_a_new_outage(
    controller: ZwaveController,
    output: RecordingControllerOutput,
    network: MockNetwork,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(ZwaveController, "REPORT_OUTAGE_AFTER", 1.0)
    monkeypatch.setattr(ZwaveController, "STABLE_CONNECTION", 0.5)
    await controller.start()
    await network.drop_server()
    await wait_until(lambda: not controller.connected, 10, "the drop")
    await network.serve()
    await wait_until(lambda: controller.connected, 10, "the reconnection")
    await asyncio.sleep(1.5)  # held: the outage ended (and began longer ago than its report delay)

    await network.drop_server()
    await wait_until(lambda: not controller.connected, 10, "the second drop")
    await asyncio.sleep(0.1)

    assert reported(output) == []  # not yet: this outage only began


async def test_starting_without_the_server_fails_and_a_later_start_connects(
    controller: ZwaveController, output: RecordingControllerOutput, make_network: MakeNetwork
):
    network = await make_network(serve=False)

    with pytest.raises(ConnectionError, match="unreachable"):
        await controller.start()
    assert not output.errors  # the runtime says why it failed, and starts it again later
    await controller.stop()  # as the runtime does after a failed start

    await network.serve()
    await controller.start()
    assert controller.connected


async def test_a_start_the_hub_cut_short_doesnt_blame_the_server(
    controller: ZwaveController,
    output: RecordingControllerOutput,
    network: MockNetwork,
    monkeypatch: pytest.MonkeyPatch,
):
    async def busy(controller: ZwaveController, error_id: str):
        raise sqlite3.OperationalError("database is locked")  # the Hub's store

    monkeypatch.setattr(output, "controller_did_resolve_error", busy)

    with pytest.raises(ConnectionError, match="^Z-Wave failed to start: database is locked$"):
        await controller.start()


async def test_the_runtime_starts_again_a_controller_whose_server_doesnt_answer(
    controller: ZwaveController, tmp_path: Path
):
    server = Endpoint("zwave", "zwave-js-ws", f"ws://127.0.0.1:{free_port()}")  # nothing listens there
    runtime = Runtime(tmp_path, [Pinned(server), controller], platform=controller.platform)
    await runtime.start()
    try:
        await wait_until(lambda: runtime.status(controller).kind == StatusKind.RETRYING, 10, "the retry")
        assert "unreachable" in runtime.status(controller).detail
    finally:
        await runtime.stop()


async def test_stop_is_clean_without_a_connection(controller: ZwaveController, make_network: MakeNetwork):
    await make_network(serve=False)
    with pytest.raises(ConnectionError):
        await controller.start()
    await controller.stop()
    await controller.stop()


async def test_the_same_controller_started_again_keeps_nothing_of_its_last_run(
    controller: ZwaveController, output: RecordingControllerOutput, make_network: MakeNetwork
):
    """The runtime starts the instance it stopped (a retry, a moved need), here on another stick without the device."""
    network = await make_network()
    await controller.start()
    device = await pair(controller, output, network)
    await controller.start_pairing_window(60, ProvidedCredentials(type=CredentialsType.code, value="12345"))
    await controller.stop()

    await make_network()
    await controller.start()

    # zwave-js-server asks every client for the PIN of an inclusion no client started: an old one would answer it
    assert controller._credentials is None
    with pytest.raises(ConnectionError):
        await controller.fetch(device)
    await asyncio.wait_for(controller.unpair(device), 1)  # gone: nothing to exclude


async def test_a_device_excluded_elsewhere_is_lost_with_a_reason(
    controller: ZwaveController, output: RecordingControllerOutput, network: MockNetwork
):
    await controller.start()
    device = await pair(controller, output, network)

    # removed with another tool (e.g. Z-Wave JS UI, another client of the same server) while the integration runs
    async with aiohttp.ClientSession() as session:
        other_tool = Client(network.url, session)
        await other_tool.connect()
        ready = asyncio.Event()
        listening = asyncio.create_task(other_tool.listen(ready))
        await ready.wait()
        assert other_tool.driver is not None
        await other_tool.driver.controller.async_begin_exclusion()
        await network.exclude(5)
        await other_tool.disconnect()
        listening.cancel()

    await wait_until(lambda: device.physical_id in output.lost_devices, 10, "the excluded device to be lost")
    assert (await stored(controller, device.physical_id)).last_error


async def test_a_dead_device_that_then_leaves_says_it_left(
    controller: ZwaveController, output: RecordingControllerOutput, network: MockNetwork
):
    """A factory reset first looks like a device that stopped answering; the reason must then say it left."""
    await controller.start()
    device = await pair(controller, output, network)
    await network.silence(5)
    with contextlib.suppress(ConnectionError):
        await command(controller, device, param(device, SWITCH), True)
    await wait_until(lambda: device.physical_id in output.lost_devices, 10, "the silent device to be lost")

    await network.reset(5)

    for _ in range(100):
        if "removed" in ((await stored(controller, device.physical_id)).last_error or ""):
            break
        await asyncio.sleep(0.1)
    assert "removed" in ((await stored(controller, device.physical_id)).last_error or "")


async def test_another_device_reusing_a_node_id_is_not_taken_for_the_paired_one(
    controller: ZwaveController, platform: Platform, output: RecordingControllerOutput, make_network: MakeNetwork
):
    network = await make_network()
    await controller.start()
    device = await pair(controller, output, network)
    await controller.stop()
    await network.stop()

    # while the Hub was off, the device was replaced: another product now has node id 5
    await make_network([{"node": 5, "kind": "switch", "productId": 2}])
    output.connected_devices.clear()
    again = ZwaveController(platform)
    again.peripherals, again.output = controller.peripherals, controller.output
    await again.start()
    try:
        assert device.physical_id not in output.connected_devices
        assert device.physical_id in output.lost_devices
        assert (await stored(again, device.physical_id)).last_error
    finally:
        await again.stop()


async def test_after_a_factory_reset_the_controller_forgets_its_nodes_once(
    controller: ZwaveController, platform: Platform, output: RecordingControllerOutput, network: MockNetwork
):
    # the stick keeps its node table and home ID: the Hub before the reset held the keys of its nodes
    await controller.start()
    await pair(controller, output, network)
    await controller.stop()

    reset = replace(platform, factory_reset=True)
    again = ZwaveController(reset)
    again.peripherals, again.output = controller.peripherals, controller.output
    await again.start()
    try:
        assert await network.node_ids() == []  # on a new home ID
        await pair(again, output, network, node=6)
        again = await restart(again, reset)
        assert await network.node_ids() == [6]  # restarts keep the network it started
    finally:
        await again.stop()

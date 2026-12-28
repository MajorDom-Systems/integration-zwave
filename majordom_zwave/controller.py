import asyncio
import logging
import re
import time
from collections.abc import Callable, Coroutine
from typing import Any, ClassVar, override
from uuid import UUID

from aiohttp import ClientSession
from majordom_integration_sdk import (
    STABLE_RUN,
    AbstractController,
    CommandRejectedError,
    DeviceNotFoundError,
    DeviceUnreachableError,
    IntegrationError,
    IntegrationUnavailableError,
    InvalidCommandError,
    Need,
    NoSettings,
    Platform,
)
from majordom_integration_sdk.schemas import DeviceCommand, Discovery, ProvidedCredentials
from majordom_integration_sdk.schemas.device import CredentialsType, NonEmptyStr, ProductIdentity
from majordom_integration_sdk.schemas.event import DeviceParameterChange
from majordom_integration_sdk.schemas.parameter import ParameterRole, ParameterState
from zwave_js_server.client import Client as ZwaveClient
from zwave_js_server.const import (
    CommandClass,
    InclusionStrategy,
    NodeStatus,
    RemoveNodeReason,
    SecurityClass,
    SetValueStatus,
)
from zwave_js_server.exceptions import (
    FailedZWaveCommand,
    InvalidNewValue,
    InvalidServerVersion,
    InvalidState,
    NotConnected,
    NotFoundError,
    TransportError,
    UnwriteableValue,
    ValueTypeError,
)
from zwave_js_server.model.controller import Controller
from zwave_js_server.model.controller.inclusion_and_provisioning import InclusionGrant
from zwave_js_server.model.node import Node
from zwave_js_server.model.value import Value

from . import mapper
from .model import (
    ZwaveDevice,
    ZwaveDeviceIntegrationData,
    ZwaveDeviceState,
    ZwaveParameter,
    ZwaveParameterIntegrationData,
)
from .pictures import Pictures

log = logging.getLogger(__name__)

PIN = re.compile(r"\d{5}")  # the S2 PIN: the first 5 digits of the DSK, printed on the device
DSK = re.compile(r"\d{5}(-\d{5}){7}")  # the full DSK
SMART_START_QR = re.compile(r"9001\d+")  # a QR code's version digits: 00 is S2, 01 is SmartStart
APPLIED = {SetValueStatus.SUCCESS, SetValueStatus.SUCCESS_UNSUPERVISED, SetValueStatus.WORKING}
# The statuses of a set that never reached the device: the value or its place on the device doesn't exist
UNSENDABLE = {
    SetValueStatus.NO_DEVICE_SUPPORT,
    SetValueStatus.ENDPOINT_NOT_FOUND,
    SetValueStatus.NOT_IMPLEMENTED,
    SetValueStatus.INVALID_VALUE,
}
# Security classes that need the device's PIN; granted only when the PIN (or DSK) was given
AUTHENTICATED = {SecurityClass.S2_AUTHENTICATED, SecurityClass.S2_ACCESS_CONTROL}
S2 = {SecurityClass.S2_UNAUTHENTICATED, *AUTHENTICATED}


class _Client(ZwaveClient):
    """zwave-js-server's client cancels every call still waiting when its connection drops. In the caller (the Hub's
    task, which nobody cancelled) that cancel would pass by every error handler, the Hub's too: it raises a
    IntegrationUnavailableError instead. A cancel of the caller itself stays one."""

    @override
    async def async_send_command(self, message: dict[str, Any], require_schema: int | None = None) -> dict:
        try:
            return await super().async_send_command(message, require_schema)
        except asyncio.CancelledError:
            if (task := asyncio.current_task()) is not None and task.cancelling():
                raise
            raise IntegrationUnavailableError("the connection to zwave-js-server was lost") from None


class ZwaveController(AbstractController[ZwaveDevice, ZwaveParameter, Any, ZwaveDeviceState]):
    """Bridges the Hub to Z-Wave devices through zwave-js-server."""

    needs = [Need("zwave", ["zwave-js-ws"])]

    name = "ZWave"

    RECONNECT_DELAYS: ClassVar[tuple[float, ...]] = (1, 2, 5, 10, 30)  # then 30 s between attempts
    # An outage lasts from the lost connection until a new one held as long as the runtime's stable run, so drops in
    # a row add up (a connection dropped before the driver was ready is a failed attempt); it is reported once it
    # lasted this long, on each failure from then on
    REPORT_OUTAGE_AFTER: ClassVar[float] = 15
    STABLE_CONNECTION: ClassVar[float] = STABLE_RUN
    READY_TIMEOUT: ClassVar[float] = 120  # a device's interview; a sleeping device finishes it when it wakes up
    HARD_RESET_TIMEOUT: ClassVar[float] = 60  # the controller forgetting its network, and zwave-js starting on it again
    EXCLUSION_TIMEOUT: ClassVar[float] = 60  # for the user to put the device into exclusion mode
    IDENTIFY_PERIOD: ClassVar[float] = 0.6  # half a blink
    # After an unsupervised set (delivered, not confirmed), zwave-js re-reads some values ~5 s later; past this delay
    # the value is read back here when it has not changed, so the Hub learns what the device actually did
    VERIFY_DELAY: ClassVar[float] = 6

    def __init__(self, platform: Platform, *, settings: NoSettings | None = None):
        super().__init__(platform, settings=settings)
        self._session: ClientSession | None = None
        self._zwave_client: ZwaveClient | None = None
        self._supervisor: asyncio.Task | None = None
        self._first_connection = asyncio.Event()
        self._tasks: set[asyncio.Task] = set()
        self._discoveries: dict[UUID, Discovery] = {}
        self._joined: dict[UUID, Node] = {}  # nodes behind the discoveries
        self._nodes: dict[UUID, Node] = {}  # nodes of paired devices
        self._routes: dict[UUID, dict[str, str | None]] = {}  # value id → value id of the parameter it reports
        self._events: dict[UUID, dict[str, Any]] = {}  # event parameters' value ids → their enum labels (or None)
        self._unsubscribe: dict[UUID, list[Callable[[], None]]] = {}  # per paired device
        self._listeners: list[Callable[[], None]] = []  # on the driver's controller, gone with the connection
        self._available: dict[UUID, bool] = {}
        self._credentials: ProvidedCredentials | None = None  # of the open pairing window
        self._closing_window: asyncio.Task | None = None
        self._is_including = False  # an inclusion this run began may still run on the server
        self._removal: asyncio.Future[int] | None = None  # the node id the running exclusion removed
        self._interviews: set[asyncio.Future[None]] = set()  # the ones pairings wait for

    # -------------------------------------------------------------------------
    # AbstractController interface
    # -------------------------------------------------------------------------

    @property
    def discoveries(self) -> dict[UUID, Discovery]:
        return self._discoveries

    @property
    @override
    def device_type(self) -> type[ZwaveDevice]:
        return ZwaveDevice

    @property
    @override
    def device_state_type(self) -> type[ZwaveDeviceState]:
        return ZwaveDeviceState

    @property
    @override
    def parameter_type(self) -> type[ZwaveParameter]:
        return ZwaveParameter

    @property
    def connected(self) -> bool:
        return self._zwave_client is not None and self._zwave_client.connected

    # -------------------------------------------------------------------------
    # Lifecycle
    # -------------------------------------------------------------------------

    async def start(self):
        """Connects to zwave-js-server, and raises when it can't; a connection lost later is reconnected."""
        self._session = ClientSession()
        self._pictures = Pictures(self.platform.documents_folder(self) / "pictures.json")
        self._first_connection.clear()
        url = self.peripherals.endpoint("zwave").url
        supervisor = self._supervisor = asyncio.create_task(self._run(url, self._session))
        connected = asyncio.create_task(self._first_connection.wait())
        try:
            await asyncio.wait({supervisor, connected}, return_when=asyncio.FIRST_COMPLETED)
        finally:
            connected.cancel()
        if supervisor.done():
            supervisor.result()  # raises why it couldn't connect

    async def stop(self):
        await self._end_inclusion_and_exclusion()
        for task in [self._supervisor, *self._tasks]:
            if task is not None:
                task.cancel()
        await asyncio.gather(*[t for t in [self._supervisor, *self._tasks] if t is not None], return_exceptions=True)
        self._supervisor = None
        self._tasks.clear()
        self._credentials = None
        self._is_including = False
        await self._release()
        if self._session is not None:
            await self._session.close()
            self._session = None
        self._discoveries.clear()
        self._available.clear()
        # last, so a pairing or an unpairing waiting on the network resumes with nothing left to take
        for waiting in [self._removal, *self._interviews]:
            if waiting is not None and not waiting.done():
                waiting.set_exception(ConnectionError("Z-Wave stopped"))

    async def _end_inclusion_and_exclusion(self):
        """Ends the inclusion or exclusion this run began, while still connected: zwave-js-server outlives the
        controller, and would go on including (the next device to join is paired by nobody, the next window doesn't
        open) or excluding (the next button pressed removes a device)."""
        if not self.connected:
            return
        controller = self._controller()
        try:
            async with asyncio.timeout(5):  # well within the runtime's time for a stop
                if self._is_including:
                    await controller.async_stop_inclusion()
                if self._removal is not None:
                    await controller.async_stop_exclusion()
        except Exception:  # noqa: BLE001  the stop goes on: a server that doesn't answer can't be told
            log.warning("[STOP] ending the inclusion or exclusion failed", exc_info=True)

    async def _run(self, url: str, session: ClientSession):
        attempt = 0
        outage_since: float | None = None
        unreachable = f"zwave-js-server at {url} is unreachable"
        while True:
            listening: asyncio.Task | None = None
            connected_at: float | None = None
            failing = unreachable
            try:
                client = _Client(url, session)
                await client.connect()
                ready = asyncio.Event()
                listening = asyncio.create_task(client.listen(ready))
                waiting = asyncio.create_task(ready.wait())
                await asyncio.wait({listening, waiting}, return_when=asyncio.FIRST_COMPLETED)
                waiting.cancel()
                if listening.done():
                    listening.result()  # raises what made it stop
                    raise ConnectionError("the connection closed before the driver was ready")
                if self.platform.forgets_network(self):
                    await self._forget_network(client)
                    continue
                self._zwave_client = client
                failing = "Z-Wave failed to start"  # the server answered: what fails now is the Hub's side
                await self._attach()
                log.info(f"[READY] connected to {url}")
                await self.output.controller_did_resolve_error(self, "server-unreachable")
                self._first_connection.set()
                failing = unreachable
                connected_at = time.monotonic()
                await listening
                raise ConnectionError("the connection to zwave-js-server closed")
            except Exception as exc:  # noqa: BLE001  any failure means: reconnect
                reason = f"{failing}: {exc or type(exc).__name__}"
                if not self._first_connection.is_set():
                    raise ConnectionError(reason) from exc  # start() raises it: the runtime starts it again later
                log.warning(f"[CONNECT] {reason}")
                now = time.monotonic()
                if outage_since is None or (connected_at is not None and now - connected_at >= self.STABLE_CONNECTION):
                    outage_since, attempt = now, 0  # a new outage
                # the devices show unavailable meanwhile
                try:
                    await self._detach(reason)
                    if now - outage_since >= self.REPORT_OUTAGE_AFTER:
                        error = IntegrationError("server-unreachable", reason)
                        await self.output.controller_did_encounter_error(self, error)
                except Exception:  # noqa: BLE001  the Hub's side failed: reconnect all the same
                    log.exception("[CONNECT] reporting the lost server failed")
            finally:
                if listening is not None:
                    listening.cancel()
            await asyncio.sleep(self.RECONNECT_DELAYS[min(attempt, len(self.RECONNECT_DELAYS) - 1)])
            attempt += 1

    async def _forget_network(self, client: "_Client"):
        """Hard reset the controller after a factory reset: it forgets its nodes and home ID, whose keys went with the
        Hub's data. zwave-js restarts the driver on it: connected again, the network is the new one."""
        log.info("[START] the Hub was factory reset: hard resetting the controller")
        assert client.driver is not None, "connected: the server sent the driver"
        ready = asyncio.Event()
        unsubscribe = client.driver.on("driver ready", lambda _: ready.set())
        try:
            await client.driver.async_hard_reset()  # answered at once: the reset runs behind it
            async with asyncio.timeout(self.HARD_RESET_TIMEOUT):
                await ready.wait()
        finally:
            unsubscribe()
        self.platform.network_forgotten(self)
        await client.disconnect()

    async def _disconnect(self):
        client, self._zwave_client = self._zwave_client, None
        if client is not None and client.connected:
            try:
                await client.disconnect()
            except Exception:  # noqa: BLE001
                log.debug("[CONNECT] disconnect failed", exc_info=True)

    async def _attach(self):
        """Binds the paired devices to the (new) driver's nodes and offers the other nodes as discoveries."""
        controller = self._controller()
        self._available.clear()  # report every device's availability afresh
        self._track(controller.on("node added", lambda data: self._spawn(self._node_added(data["node"], data))))
        self._track(
            controller.on("node removed", lambda data: self._spawn(self._node_removed(data["node"], data["reason"])))
        )
        self._track(
            controller.on("grant security classes", lambda data: self._spawn(self._grant(data["requested_grant"])))
        )
        self._track(controller.on("validate dsk and enter pin", lambda data: self._spawn(self._enter_pin())))

        async with self.platform.device_repository(self) as repo:
            devices = [d for d in await repo.get_all(as_=ZwaveDevice) if d.integration_data is not None]
        claimed: set[int] = set()
        for device in devices:
            data = device.integration_data
            assert data is not None
            node = controller.nodes.get(data.node_id) if data.home_id == controller.home_id else None
            if data.home_id == controller.home_id:
                claimed.add(data.node_id)  # its id is taken even when another device now has the node
            if node is None:
                await self._set_available(device.physical_id, False, "The device is no longer on this Z-Wave network")
            elif data.fingerprint and (found := self._fingerprint(node)) and found != data.fingerprint:
                reason = f"Node {data.node_id} is now another device ({found}): pair that one anew"
                await self._set_available(device.physical_id, False, reason)
            else:
                events = {
                    p.integration_data.value_id: p.valid_values
                    for p in device.parameters
                    if p.integration_data.value_id not in node.values  # an event parameter (of a notification)
                }
                self._bind(device.physical_id, node, events)
                await self._update_availability(device.physical_id, node)
                if node.status != NodeStatus.DEAD:
                    await self._report_snapshot(device.physical_id, node)
        for node in controller.nodes.values():  # on the network, not paired (yet): offered for pairing
            if node.node_id != controller.own_node_id and node.node_id not in claimed:
                await self._offer(node)

    async def _detach(self, reason: str):
        devices = list(self._nodes)
        await self._release()
        lost = "The connection to zwave-js-server was lost: pair the device again"
        for waiting in self._interviews:  # on the lost connection's nodes, which never hear the interview end
            if not waiting.done():
                waiting.set_exception(ConnectionError(lost))
        for physical_id in devices:
            await self._set_available(physical_id, False, reason)

    async def _release(self):
        """Lets go of the connection and everything bound to it, silently."""
        for physical_id in list(self._nodes):
            self._unbind(physical_id)
        for unsubscribe in self._listeners:
            unsubscribe()
        self._listeners.clear()
        self._joined.clear()
        await self._disconnect()

    # -------------------------------------------------------------------------
    # Hub -> device operations
    # -------------------------------------------------------------------------

    async def start_pairing_window(self, duration_sec: int, credentials: ProvidedCredentials | None = None):
        controller = self._controller()
        connection = self._zwave_client  # the run token: a window opened across a stop gets no closing task
        kind = credentials.type if credentials else CredentialsType.none
        value = (credentials.value if credentials else None) or ""
        if kind == CredentialsType.secret:
            raise ValueError("Z-Wave devices are paired with their PIN, DSK or QR code, not a secret")
        if kind == CredentialsType.code and not DSK.fullmatch(value) and not PIN.fullmatch(value):
            raise ValueError("The PIN is the first 5 digits of the device's DSK (or give the whole DSK)")
        if kind == CredentialsType.qr and SMART_START_QR.fullmatch(value):
            # SmartStart: no window to open. zwave-js keeps the device on its provisioning list and includes it,
            # securely, whenever it is powered on — hours later, after installation; it then joins as a discovery
            await controller.async_provision_smart_start_node(value)
            log.debug("[PAIRING] SmartStart device provisioned: it joins when powered on")
            return
        self._credentials = credentials  # before inclusion starts: a device can ask for its grant right away
        self._is_including = True  # before too: a stop() meanwhile ends it
        try:
            if kind == CredentialsType.qr:
                # a malformed code is rejected here (ValueError); the server parses the rest
                await controller.async_begin_inclusion(InclusionStrategy.SECURITY_S2, provisioning=value)
            elif kind == CredentialsType.code and DSK.fullmatch(value):
                await controller.async_begin_inclusion(InclusionStrategy.SECURITY_S2, dsk=value)
            elif kind == CredentialsType.code:
                await controller.async_begin_inclusion(InclusionStrategy.SECURITY_S2)  # the PIN is entered when asked
            else:
                await controller.async_begin_inclusion(InclusionStrategy.DEFAULT)
        except Exception:
            self._credentials = None
            raise
        if self._zwave_client is not connection:  # stop() ended the inclusion meanwhile
            raise ConnectionError("Z-Wave stopped while opening the pairing window")
        log.debug(f"[PAIRING] inclusion window opened for {duration_sec}s ({kind})")
        if self._closing_window is not None:
            self._closing_window.cancel()
        self._closing_window = self._spawn(self._close_pairing_window(duration_sec))

    async def stop_pairing_window(self):
        if not self._is_including:
            return  # none open, or a SmartStart one: its device stays provisioned and joins when powered on
        if not await self._controller().async_stop_inclusion():
            # zwave-js finishes a device it found: its S2 bootstrapping still needs the window's credentials, kept
            # until the window's time ends
            return
        if self._closing_window is not None:
            self._closing_window.cancel()
        await self._pairing_window_closed()

    async def pair_device(
        self, discovery: Discovery, draft: ZwaveDeviceState, credentials: ProvidedCredentials | None
    ) -> ZwaveDeviceState:
        known = self._discoveries.get(discovery.id)
        node = self._joined.get(discovery.id)
        if known is None or node is None:
            raise ValueError("Unknown device: it is no longer discovered")
        draft.physical_id = self._physical_id(node)
        await self.check_device_id(draft.physical_id, draft)
        connection = self._zwave_client  # the run token: the node is this connection's
        try:
            if credentials is not None and credentials.type != CredentialsType.none:
                raise ValueError("Z-Wave credentials are given when opening the pairing window")
            await self._wait_until_ready(node)

            if self._zwave_client is not connection:
                # Stopped, restarted or reconnected meanwhile: refused, and the next connection offers the node again
                raise ConnectionError("Z-Wave stopped or lost zwave-js-server while pairing: pair the device again")
        except Exception as exc:
            log.warning(f"[PAIR] pairing {discovery.id} failed: {exc}")
            if discovery.id in self._discoveries:  # not lost meanwhile, nor gone with a stop
                failed = known.model_copy(update={"last_error": str(exc)})
                self._discoveries[discovery.id] = failed
                await self.output.controller_did_update_discovery(self, failed)
            raise

        # The node is bound, and the discovery given up, by fetch: the Hub has saved the device by then, so no value
        # reaches it before the device exists
        return draft.model_copy(
            update={
                "available": True,
                "last_error": None,
                "product": self._pictured_product(node),
                "integration_data": ZwaveDeviceIntegrationData(
                    home_id=self._controller().home_id or 0,
                    node_id=node.node_id,
                    fingerprint=self._fingerprint(node),
                    dsk=node.dsk,
                ),
            }
        )

    async def unpair(self, device: ZwaveDevice | ZwaveDeviceState):
        """The user's unpair only. A failed or unsaved pairing needs no undo: pairing here changes nothing on the
        network (the device joined before it), and its discovery stays offered until fetch, so it is retried as is."""
        controller = self._controller()
        if device.integration_data is None:
            log.debug(f"[UNPAIR] {device.physical_id} was never paired: nothing to remove")
            self._unbind(device.physical_id)
            return
        node = self._nodes.get(device.physical_id)
        if node is None:  # not on the network anymore: only a SmartStart entry may be left, it would join again
            data = device.integration_data
            if data.dsk and await controller.async_get_provisioning_entry(data.dsk):
                await controller.async_unprovision_smart_start_node(data.dsk)
            self._unbind(device.physical_id)
            return
        # A SmartStart device stays provisioned unless removed from the list: it would join again when powered on
        provisioning = await controller.async_get_provisioning_entry(node.node_id)
        if failed := await controller.async_is_failed_node(node):
            await controller.async_remove_failed_node(node)
        else:
            # A live node leaves only when the device itself confirms (its button, per the manufacturer)
            await self._update_device(device.physical_id, last_error="Put the device into exclusion mode to remove it")
            self._removal = asyncio.get_running_loop().create_future()
            try:
                await controller.async_begin_exclusion()
                removed = await asyncio.wait_for(self._removal, self.EXCLUSION_TIMEOUT)
            except TimeoutError:
                reason = "The device was not put into exclusion mode in time: it is still on the network"
                await self._update_device(device.physical_id, last_error=reason)
                raise TimeoutError(reason) from None
            except Exception:
                await self._update_device(device.physical_id, last_error=None)  # no longer waiting for the device
                raise
            finally:
                self._removal = None
                try:
                    await controller.async_stop_exclusion()
                except Exception:  # noqa: BLE001  already stopped by the removal
                    log.debug("[UNPAIR] stop exclusion failed", exc_info=True)
            if removed != node.node_id:
                reason = f"another device (node {removed}) was excluded instead: it left the network"
                await self._update_device(device.physical_id, last_error=f"Not removed: {reason}")
                raise LookupError(reason)
        if provisioning is not None:
            await controller.async_unprovision_smart_start_node(provisioning.dsk)
        self._unbind(device.physical_id)
        self._available.pop(device.physical_id, None)
        if failed:  # it still believes it is included: it must be excluded or reset before it joins again
            raise DeviceUnreachableError(f"Node {node.node_id} is unreachable to exclude")

    async def identify(self, device: ZwaveDevice, seconds: int = 5):
        """A device with its own identify pattern plays that, however long it takes; a light blinks for `seconds`."""
        node = self._require_node(device)
        indicator = next(  # Indicator CC v3 "identify": the device's own identify pattern, cross-vendor
            (
                v
                for v in node.values.values()
                if v.command_class == CommandClass.INDICATOR and v.property_ == "identify"
            ),
            None,
        )
        if indicator is not None:
            await node.async_set_value(indicator, True)
            log.debug(f"[IDENTIFY] node_id={node.node_id} via Indicator CC")
            return
        is_light = any(v.command_class == CommandClass.SWITCH_COLOR for v in node.values.values())
        if is_light and await self._blink(node, seconds):  # blinking it is harmless, unlike toggling a relay's load
            return
        raise InvalidCommandError(f"{device.name or 'This device'} can't identify itself")

    async def _blink(self, node: Node, seconds: int) -> bool:
        """False for a light without a level to blink with."""
        level = next(
            (
                v
                for v in node.values.values()
                if v.command_class == CommandClass.SWITCH_MULTILEVEL and v.property_ == "targetValue"
            ),
            None,
        )
        if level is None:
            return False
        current = node.values.get(level.value_id.replace("targetValue", "currentValue"))
        restore = current.value if current is not None and isinstance(current.value, int) else 0
        for _ in range(max(1, round(seconds / (2 * self.IDENTIFY_PERIOD)))):
            await node.async_set_value(level, 99 if restore == 0 else 0)
            await asyncio.sleep(self.IDENTIFY_PERIOD)
            await node.async_set_value(level, restore)
            await asyncio.sleep(self.IDENTIFY_PERIOD)
        log.debug(f"[IDENTIFY] node_id={node.node_id} blinked")
        return True

    async def fetch(self, device: ZwaveDevice) -> ZwaveDeviceState | None:
        node = self._nodes.get(device.physical_id) or self._adoptable(device)
        if node is None:
            raise ConnectionError(f"Device {device.name} is not connected")
        connection = self._zwave_client  # the run token: the node is this connection's
        events = mapper.event_parameters(node, await self._supported_notification_events(node))
        parameters = self._build_parameters(device.physical_id, node, events)
        if self._zwave_client is not connection:  # stopped, restarted or reconnected while the node was read
            raise ConnectionError("Z-Wave stopped or lost zwave-js-server while reading the device: fetch it again")
        if device.physical_id not in self._unsubscribe:  # just paired or its subscription is gone: never twice
            self._available.setdefault(device.physical_id, device.available)  # the Hub's own record of it
            self._joined.pop(device.physical_id, None)
            self._discoveries.pop(device.physical_id, None)
            self._bind(
                device.physical_id,
                node,
                {p.integration_data.value_id: p.valid_values for p in parameters if p.role == ParameterRole.event},
            )
        await self._update_availability(device.physical_id, node)
        if node.status == NodeStatus.DEAD:
            return None
        main = mapper.main_value(node)
        main_id = self._parameter_id(device.physical_id, main[0].value_id) if main else None
        for parameter in parameters:
            if main and parameter.id == main_id:
                parameter.default_value = main[1]
        return ZwaveDeviceState.model_validate(
            device.model_dump(exclude={"parameters"})
            | {
                "parameters": parameters,
                "main_parameter": main_id
                if any(p.id == main_id and p.can_be_main_parameter for p in parameters)
                else None,
                "available": True,
                "product": self._pictured_product(node),  # devices paired before it was known get it too
            }
        )

    async def send_command(self, command: DeviceCommand, device: ZwaveDevice, parameter: ZwaveParameter):
        node = self._nodes.get(device.physical_id)
        if node is None:
            reason = f"{parameter.name} could not be set: the device is not connected"
            await self._update_device(device.physical_id, last_error=reason)
            raise DeviceNotFoundError(reason)
        value = node.values.get(parameter.integration_data.value_id)
        if value is None:
            raise InvalidCommandError(f"{parameter.name} is not a value of this device")
        if not value.metadata.writeable:
            raise InvalidCommandError(f"{parameter.name} is read-only")
        try:
            sent = mapper.to_device(value, command.value)
        except (ValueError, OverflowError) as exc:
            raise InvalidCommandError(f"{parameter.name} can't be set to {command.value!r}") from exc

        awake = node.status != NodeStatus.ASLEEP  # a sleeping device gets the command when it wakes up
        try:
            result = await node.async_set_value(value, sent, wait_for_result=awake)
        except (IntegrationUnavailableError, NotConnected, InvalidState, TransportError) as exc:
            reason = f"{parameter.name} could not be set: Z-Wave is not connected to zwave-js-server"
            await self._update_device(device.physical_id, last_error=reason)
            raise IntegrationUnavailableError(reason) from exc
        except FailedZWaveCommand as exc:  # the driver's other failures are our bugs: left to propagate
            reason = f"{parameter.name} could not be set: Node {node.node_id} didn't answer ({exc})"
            await self._update_device(device.physical_id, last_error=reason)
            raise DeviceUnreachableError(reason) from exc
        except NotFoundError as exc:
            reason = f"{parameter.name} could not be set: {exc or 'it is not on the device'}"
            await self._update_device(device.physical_id, last_error=reason)
            raise DeviceNotFoundError(reason) from exc
        except (UnwriteableValue, InvalidNewValue, ValueTypeError) as exc:
            raise InvalidCommandError(f"{parameter.name} can't be set to {command.value!r}") from exc
        if awake and (result is None or result.status not in APPLIED):
            status = result.status.name if result is not None else "NO_RESULT"
            reason = f"{parameter.name} could not be set: the device refused it ({status})"
            await self._update_device(device.physical_id, last_error=reason)
            if result is not None and result.status in UNSENDABLE:
                raise InvalidCommandError(reason)
            raise CommandRejectedError(reason)
        # no echo: the device's report (or zwave-js's verification of it) comes back as "value updated"
        await self._update_device(device.physical_id, last_error=None)
        if awake and result is not None and result.status == SetValueStatus.SUCCESS_UNSUPERVISED:
            state = node.values.get(parameter.integration_data.state_value_id or value.value_id, value)
            self._spawn(self._verify(node, value, state, sent))

    async def _verify(self, node: Node, value: Value, state: Value, sent: Any):
        """After an unconfirmed set: sends it again over a renewed S2 session when the old one is dead, or reads the
        value back unless zwave-js already did (its value then is the sent one)."""
        await asyncio.sleep(self.VERIFY_DELAY)
        if node.status == NodeStatus.DEAD:
            return
        if node.highest_security_class in S2 and not await self._answers_securely(node):
            # A device that lost power can keep a dead S2 session and never ask for a new one (seen on a Shelly
            # Wave): it takes commands without acting on them, and zwave-js reports them applied. A nonce from the
            # controller starts a new session
            log.info(f"[S2] node_id={node.node_id} doesn't answer securely: renewing its session")
            await node.async_invoke_cc_api(CommandClass.SECURITY_2, "sendNonce")
            await node.async_set_value(value, sent)
        elif state.metadata.readable and state.value != sent:
            await node.async_poll_value(state)

    @staticmethod
    async def _answers_securely(node: Node) -> bool:
        try:
            supported = await node.async_invoke_cc_api(
                CommandClass.SECURITY_2, "getSupportedCommands", node.highest_security_class
            )
        except Exception:  # noqa: BLE001  no answer, however zwave-js puts it
            return False
        return supported is not None

    # =========================================================================
    # Private helpers
    # =========================================================================

    def _controller(self) -> Controller:
        if self._zwave_client is None or self._zwave_client.driver is None:
            raise ConnectionError("Not connected to zwave-js-server")
        return self._zwave_client.driver.controller

    def _spawn(self, coro: Coroutine[Any, Any, Any]) -> asyncio.Task:
        """Runs a handler in the background; its failure is logged, never lost or raised into the library."""
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._done)
        return task

    def _done(self, task: asyncio.Task):
        self._tasks.discard(task)
        if not task.cancelled() and (exc := task.exception()) is not None:
            log.error(f"[TASK] {task.get_coro()} failed", exc_info=exc)

    def _track(self, unsubscribe: Callable[[], None]):
        self._listeners.append(unsubscribe)

    def _require_node(self, device: ZwaveDevice) -> Node:
        node = self._nodes.get(device.physical_id)
        if node is None:
            raise ConnectionError(f"Device {device.name} is not connected")
        return node

    def _adoptable(self, device: ZwaveDevice) -> Node | None:
        """The node a just paired device (not bound yet) is on: the one it was offered as."""
        node = self._joined.get(device.physical_id)
        data = device.integration_data
        if node is None and data is not None and data.home_id == self._controller().home_id:
            node = self._controller().nodes.get(data.node_id)
        return node

    def _parameter_id(self, physical_id: UUID, value_id: str) -> UUID:
        return self.parameter_uuid(physical_id, value_id, strip="")  # '-' separates the parts of a value id

    @staticmethod
    def _fingerprint(node: Node) -> str | None:
        ids = (node.manufacturer_id, node.product_type, node.product_id)
        return ":".join(f"{i:04x}" for i in ids) if all(i is not None for i in ids) else None

    @staticmethod
    def _product(node: Node) -> ProductIdentity | None:
        """The ids the Z-Wave Alliance catalogue knows a product by: manufacturer, then product type and id."""
        if node.manufacturer_id is None:  # not interviewed yet
            return None
        return ProductIdentity(
            namespace="zwave",
            vendor_id=f"0x{node.manufacturer_id:04x}",
            product_id=f"0x{node.product_type or 0:04x}:0x{node.product_id or 0:04x}",
            model=node.device_config.label or None,
            manufacturer=node.device_config.manufacturer or None,
        )

    def _pictured_product(self, node: Node) -> ProductIdentity | None:
        """As far as its picture is known by now: nothing waits for a lookup, what it finds is told once it is there."""
        if (product := self._product(node)) is None:
            return None
        if self._pictures.is_due(product):
            self._spawn(self._look_up_picture(product))
        return self._pictures.add_to(product)

    async def _look_up_picture(self, product: ProductIdentity):
        await self._pictures.look_up(product)
        for physical_id in list(self._discoveries):
            await self._update_discovery(physical_id, self._joined[physical_id])
        async with self.platform.device_repository(self) as repo:
            for device in await repo.get_all(as_=ZwaveDevice):
                if device.product and (pictured := self._pictures.add_to(device.product)) != device.product:
                    await repo.save(device.model_copy(update={"product": pictured}))

    async def _update_device(self, physical_id: UUID, **changes: Any):
        async with self.platform.device_repository(self) as repo:
            device = await repo.get(physical_id=physical_id, as_=ZwaveDevice)
            if device is not None and any(getattr(device, k) != v for k, v in changes.items()):
                await repo.save(device.model_copy(update=changes))

    # -------------------------------------------------------------------------
    # Pairing
    # -------------------------------------------------------------------------

    def _physical_id(self, node: Node) -> UUID:
        return self.device_uuid(f"{self._controller().home_id or 0:08x}-{node.node_id}")

    async def _offer(self, node: Node, low_security: bool = False):
        physical_id = self._physical_id(node)
        self._joined[physical_id] = node
        if physical_id in self._discoveries:
            return
        discovery = Discovery(
            id=physical_id,
            integration=NonEmptyStr(self.key),
            expected_credentials_options=[CredentialsType.none],
            expiration=None,
            transport=NonEmptyStr("ZWAVE"),
            **self._identity(node),
            device_icon=None,
            last_error=(
                "Joined without S2 authentication: open the pairing window with the device's PIN to include it securely"
                if low_security
                else None
            ),
        )
        self._discoveries[physical_id] = discovery
        log.debug(f"[DISCOVERY] node_id={node.node_id} discovery_id={physical_id}")
        if discovery.product is None:  # just joined: its interview tells what it is
            self._track(node.on("ready", lambda _: self._spawn(self._update_discovery(physical_id, node))))
        await self.output.controller_did_receive_discovery(self, discovery)

    def _identity(self, node: Node) -> dict[str, Any]:
        return {
            "device_manufacturer": node.device_config.manufacturer or None,
            "device_name": NonEmptyStr(node.name or node.device_config.description or f"Z-Wave node {node.node_id}"),
            "device_category": mapper.category(node),
            "product": self._pictured_product(node),
        }

    async def _update_discovery(self, physical_id: UUID, node: Node):
        if (known := self._discoveries.get(physical_id)) is None:
            return  # paired or gone meanwhile
        if (updated := known.model_copy(update=self._identity(node))) != known:
            self._discoveries[physical_id] = updated
            await self.output.controller_did_update_discovery(self, updated)

    async def _close_pairing_window(self, duration_sec: int):
        await asyncio.sleep(duration_sec)
        await self._controller().async_stop_inclusion()
        await self._pairing_window_closed()

    async def _pairing_window_closed(self):
        self._credentials = None
        self._is_including = False
        log.debug("[PAIRING] inclusion window closed")
        controller = self._controller()

        # Joined but never paired: a node that failed is removed (it can't be paired anymore); a live one stays a
        # discovery: it is a real Z-Wave node, and the user must still be able to pair or remove it
        for node in list(self._joined.values()):
            if await controller.async_is_failed_node(node):
                await controller.async_remove_failed_node(node)
                log.debug(f"[PAIRING] node_id={node.node_id} removed after failing before it was paired")

    async def _wait_until_ready(self, node: Node):
        """Waits for the interview that fills node.values."""
        if not node.ready:
            await self._wait_for(node, "ready")
        if node.manufacturer_id is None and CommandClass.MANUFACTURER_SPECIFIC in {
            cc.id for cc in node.command_classes
        }:
            # It didn't answer in time (seen right after S2 bootstrapping). Without its identity zwave-js loads no
            # device file for it (parameter definitions, fixes), and a reused node id can't be told apart
            log.debug(f"[PAIR] node_id={node.node_id} interviewed again: its identity is missing")
            await node.async_refresh_info()
            await self._wait_for(node, "ready")  # carries the node's state; "interview completed" doesn't

    async def _wait_for(self, node: Node, event: str):
        happened: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        unsubscribe = node.on(event, lambda _: happened.done() or happened.set_result(None))
        self._interviews.add(happened)
        try:
            await asyncio.wait_for(happened, self.READY_TIMEOUT)
        except TimeoutError:
            raise TimeoutError(
                "The device did not finish its interview: wake it up (or move it closer) and pair it again"
            ) from None
        finally:
            self._interviews.discard(happened)
            unsubscribe()

    async def _supported_notification_events(self, node: Node) -> list[dict[str, Any]]:
        """The keypad and Notification CC events the node supports, as zwave-js knows them from its interview."""
        client = self._controller().client  # raises when the connection is gone
        try:
            result = await client.async_send_command(
                {"command": "node.get_supported_notification_events", "nodeId": node.node_id}, require_schema=43
            )
        except InvalidServerVersion:  # an older server: no keypad or Notification CC event parameters
            log.warning(f"[PAIR] node_id={node.node_id}: supported notification events unknown", exc_info=True)
            return []
        return result.get("events", [])

    def _build_parameters(
        self, physical_id: UUID, node: Node, events: list[mapper.EventParameter]
    ) -> list[ParameterState[ZwaveParameterIntegrationData]]:
        """The device's parameters with their current values."""
        parameters: list[ParameterState[ZwaveParameterIntegrationData]] = []
        pairs = mapper.parameter_values(node)
        for (value, state), name in zip(pairs, mapper.names(pairs), strict=True):
            low, high, step = mapper.limits(value)
            readable = mapper.role(value) != ParameterRole.event and (value.metadata.readable or state is not None)
            parameters.append(
                ParameterState[ZwaveParameterIntegrationData](
                    id=self._parameter_id(physical_id, value.value_id),
                    name=name,
                    data_type=mapper.data_type(value),
                    role=mapper.role(value),
                    visibility=mapper.visibility(value, node),
                    min_value=low,
                    max_value=high,
                    min_step=step,
                    unit=mapper.unit(value),
                    valid_values=mapper.valid_values(value),
                    value=mapper.to_hub(state or value, (state or value).value) if readable else None,
                    integration_data=ZwaveParameterIntegrationData(
                        value_id=value.value_id, state_value_id=state.value_id if state else None
                    ),
                )
            )
        parameters += [
            ParameterState[ZwaveParameterIntegrationData](
                id=self._parameter_id(physical_id, event.value_id),
                name=event.name,
                data_type=event.data_type,
                role=ParameterRole.event,
                visibility=event.visibility,
                unit=event.unit,
                valid_values=event.valid_values,
                integration_data=ZwaveParameterIntegrationData(value_id=event.value_id),
            )
            for event in events
        ]
        return parameters

    async def _grant(self, requested: InclusionGrant):
        """Grants what the joining device requested, except what needs a PIN nobody gave: then it joins with less
        security, and says so, instead of waiting for a PIN that never comes."""
        classes = requested.security_classes
        if self._credentials is None:
            classes = [c for c in classes if c not in AUTHENTICATED]
        grant = InclusionGrant(security_classes=classes, client_side_auth=requested.client_side_auth)
        await self._controller().async_grant_security_classes(grant)
        log.debug(f"[S2] granted {classes} of {requested.security_classes}")

    async def _enter_pin(self):
        credentials = self._credentials
        if credentials is None or credentials.type != CredentialsType.code or not credentials.value:
            log.warning("[S2] the device asks for its PIN, but none was given")
            return
        await self._controller().async_validate_dsk_and_enter_pin(credentials.value[:5])

    # -------------------------------------------------------------------------
    # Device <-> Hub: Z-Wave network events & availability
    # -------------------------------------------------------------------------

    async def _node_added(self, node: Node, data: dict):
        log.debug(f"[JOIN] node_id={node.node_id}")
        result = data.get("result") or {}
        await self._offer(node, low_security=bool(result.get("lowSecurity")))

    async def _node_removed(self, node: Node, reason: RemoveNodeReason):
        log.debug(f"[REMOVED] node_id={node.node_id} ({reason})")
        controller = self._controller()
        if reason == RemoveNodeReason.RESET and node.dsk and await controller.async_get_provisioning_entry(node.dsk):
            # a factory reset means leaving: on the SmartStart list, it would join again the moment it starts
            await controller.async_unprovision_smart_start_node(node.dsk)
        if self._removal is not None and not self._removal.done():
            self._removal.set_result(node.node_id)
        for physical_id, joined in list(self._joined.items()):
            if joined.node_id == node.node_id:
                self._joined.pop(physical_id)
                if self._discoveries.pop(physical_id, None) is not None:
                    await self.output.controller_did_lose_discovery(self, physical_id)
        for physical_id, bound in list(self._nodes.items()):
            if bound.node_id == node.node_id:
                self._unbind(physical_id)
                await self._set_available(physical_id, False, "The device was removed from the Z-Wave network")

    def _bind(self, physical_id: UUID, node: Node, events: dict[str, Any]):
        self._unbind(physical_id)
        self._nodes[physical_id] = node
        self._routes[physical_id] = mapper.reported_parameters(node)
        self._events[physical_id] = events
        self._unsubscribe[physical_id] = [
            node.on("notification", lambda data: self._spawn(self._notified(physical_id, data["notification"]))),
            node.on("value updated", lambda data: self._spawn(self._value_updated(physical_id, data["value"]))),
            node.on(
                "value notification",
                lambda data: self._spawn(self._value_updated(physical_id, data["value_notification"])),
            ),
            node.on("dead", lambda _: self._spawn(self._update_availability(physical_id, node))),
            node.on("alive", lambda _: self._spawn(self._update_availability(physical_id, node))),
        ]

    def _unbind(self, physical_id: UUID):
        self._nodes.pop(physical_id, None)
        self._routes.pop(physical_id, None)
        self._events.pop(physical_id, None)
        for unsubscribe in self._unsubscribe.pop(physical_id, []):
            unsubscribe()

    async def _update_availability(self, physical_id: UUID, node: Node):
        dead = node.status == NodeStatus.DEAD
        await self._set_available(physical_id, not dead, "The device does not respond" if dead else None)

    async def _set_available(self, physical_id: UUID, available: bool, reason: str | None = None):
        """Reports a change of availability (with its reason as the device's last error)."""
        if self._available.get(physical_id) == available:
            if not available and reason:  # a better reason for the same state (not answering, then removed)
                await self._update_device(physical_id, last_error=reason)
            return
        self._available[physical_id] = available
        await self._update_device(physical_id, available=available, last_error=None if available else reason)
        if available:
            await self.output.controller_did_connect_device(self, physical_id=physical_id)
        else:
            await self.output.controller_did_lose_device(self, physical_id=physical_id)

    async def _value_updated(self, physical_id: UUID, value: Value):
        routes = self._routes.get(physical_id, {})
        parameter_value_id = routes.get(value.value_id, value.value_id)
        if parameter_value_id is None:  # a target: the state is its current value
            return
        if value.value_id not in routes:  # appeared after pairing: no parameter for it
            log.debug(f"[VALUE] {value.value_id} has no parameter")
            return
        event = DeviceParameterChange(
            physical_id=physical_id,
            parameter_id=self._parameter_id(physical_id, parameter_value_id),
            value=mapper.to_hub(value, value.value),
        )
        await self.output.controller_did_receive_events(self, [event])

    async def _notified(self, physical_id: UUID, notification: Any):
        known = self._events.get(physical_id, {})
        changes = []
        for value_id, value in mapper.notification_events(notification):
            if value_id not in known or (known[value_id] and value not in known[value_id]):
                log.debug(f"[EVENT] {value_id}={value!r}: not an event the device announced")
                continue
            parameter_id = self._parameter_id(physical_id, value_id)
            changes.append(DeviceParameterChange(physical_id=physical_id, parameter_id=parameter_id, value=value))
        if changes:
            await self.output.controller_did_receive_events(self, changes)

    async def _report_snapshot(self, physical_id: UUID, node: Node):
        events = [
            DeviceParameterChange(
                physical_id=physical_id,
                parameter_id=self._parameter_id(physical_id, value.value_id),
                value=mapper.to_hub(state or value, (state or value).value),
            )
            for value, state in mapper.parameter_values(node)
            if mapper.role(value) != ParameterRole.event and (value.metadata.readable or state is not None)
        ]
        if events:
            await self.output.controller_did_receive_events(self, events)

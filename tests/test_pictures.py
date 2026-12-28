"""The picture lookup over answers recorded from the OpenSmartHouse database, cut to what is read of them."""

from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import ClientError, web
from aiohttp.test_utils import TestServer
from majordom_integration_sdk.schemas.device import ProductIdentity
from majordom_integration_sdk.testing import RecordingControllerOutput

from majordom_zwave import ZwaveController, pictures
from majordom_zwave.pictures import Pictures, find_picture
from tests.helpers import discover, hub_pairs, stored, wait_until
from tests.network import MockNetwork

MULTISENSOR = ProductIdentity(namespace="zwave", vendor_id="0x0086", product_id="0x0002:0x0064", model="ZW100")
FOUND = {
    "image_url": "https://www.opensmarthouse.org/zwavedatabase/778/reference/zw100.jpg",
    "product_url": "https://www.opensmarthouse.org/zwavedatabase/778",
}


class Site:
    """The database; what it was asked."""

    def __init__(self):
        refs = "0002:0064,0102:0064,0202:0064"
        manual = {"id": 285, "file": "9-Multisensor-6-V1-07.pdf", "label": "Engineering Manual"}
        front = {"id": 426, "file": "zw100-front.png", "label": "Product Image"}
        photo = {"id": 1359, "file": "zw100.jpg", "label": "Product Image"}
        maker = {"id": 14, "label": "AEON Labs", "reference": 134}
        self.devices: dict[int, dict[str, Any]] = {
            73: {"device_ref": refs, "manufacturer": maker, "documents": [front]},
            355: {"device_ref": refs + ",1A02:0064", "manufacturer": maker, "documents": [manual]},
            778: {"device_ref": refs + ",1A02:0064", "manufacturer": maker, "documents": [manual, photo]},
        }
        self.status = 200
        self.asked: list[tuple[str, dict[str, str]]] = []

    async def answer(self, request: web.Request) -> web.Response:
        what, query = request.match_info["what"], dict(request.query)
        self.asked.append((what, query))
        found = {"devices": [{"id": id} for id in self.devices]}
        return web.json_response(found if what == "list" else self.devices[int(query["device_id"])], status=self.status)


@pytest.fixture
async def site(monkeypatch: pytest.MonkeyPatch):
    site = Site()
    app = web.Application()
    app.add_routes([web.get("/dmxConnect/api/zwavedatabase/device/{what}.php", site.answer)])
    async with TestServer(app) as server:
        monkeypatch.setattr(pictures, "_SITE", str(server.make_url("")).rstrip("/"))
        monkeypatch.setattr(pictures, "_PAUSE", 0)
        yield site


async def _picture() -> str | None:
    found = await find_picture(MULTISENSOR)
    return found["image_url"].split("/", 3)[3] if found else None


async def test_a_product_gets_the_picture_of_its_newest_entry(site: Site):
    found = await find_picture(MULTISENSOR)
    assert found == {key: url.replace("https://www.opensmarthouse.org", pictures._SITE) for key, url in FOUND.items()}
    assert site.asked == [("list", {"manufacturer": "134", "filter": "0002:0064"}), ("read", {"device_id": "778"})]


async def test_an_entry_without_a_picture_leaves_it_to_the_one_before(site: Site):
    del site.devices[778]
    assert await _picture() == "zwavedatabase/73/reference/zw100-front.png"


@pytest.mark.parametrize(
    ("documents", "picture"),
    [
        ([{"file": "wiring.png", "label": "Wiring"}, {"file": "a b.png", "label": "Product Image"}], "a%20b.png"),
        ([{"file": "ZEN17.png", "label": "ZEN17"}], "ZEN17.png"),
        ([{"file": "no-image.png", "label": "No Image Available"}], None),
        ([], None),
    ],
)
async def test_the_product_image_comes_first_and_the_placeholder_never(
    site: Site, documents: list[dict[str, Any]], picture: str | None
):
    site.devices = {778: site.devices[778] | {"documents": documents}}
    assert await _picture() == (picture and f"zwavedatabase/778/reference/{picture}")


@pytest.mark.parametrize("other", [{"device_ref": "0002:0065"}, {"manufacturer": {"reference": 135}}])
async def test_an_entry_with_other_ids_is_not_taken(site: Site, other: dict[str, Any]):
    site.devices = {778: site.devices[778] | other}
    assert await _picture() is None


async def test_a_refusal_ends_the_lookup(site: Site):
    site.status = 403
    with pytest.raises(ClientError):
        await find_picture(MULTISENSOR)
    assert len(site.asked) == 1


async def test_what_was_found_and_missed_is_remembered(tmp_path, monkeypatch: pytest.MonkeyPatch):
    find = AsyncMock(return_value=FOUND)
    monkeypatch.setattr(pictures, "find_picture", find)
    await Pictures(tmp_path / "pictures.json").look_up(MULTISENSOR)

    known = Pictures(tmp_path / "pictures.json")  # after a restart
    assert known.add_to(MULTISENSOR) == MULTISENSOR.model_copy(update=FOUND)
    assert not known.is_due(MULTISENSOR)

    missed = MULTISENSOR.model_copy(update={"product_id": "0x0002:0x0065"})
    refused = MULTISENSOR.model_copy(update={"product_id": "0x0002:0x0066"})
    find.return_value = None
    await known.look_up(missed)
    find.side_effect = ClientError()
    await known.look_up(refused)
    assert known.add_to(missed) == missed and known.add_to(refused) == refused
    assert not known.is_due(missed) and not known.is_due(refused)
    monkeypatch.setattr(pictures.time, "time", lambda: float("inf"))
    assert known.is_due(missed) and known.is_due(refused) and not known.is_due(MULTISENSOR)


async def test_a_picture_reaches_the_discovery_and_the_paired_device(
    controller: ZwaveController,
    output: RecordingControllerOutput,
    network: MockNetwork,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr(pictures, "find_picture", AsyncMock(return_value=FOUND))
    await controller.start()
    discovery = await discover(controller, output, network, 5, "switch")

    def shown() -> str | None:
        product = controller.discoveries[discovery.id].product
        return product.image_url if product else None

    await wait_until(lambda: shown() == FOUND["image_url"], 20, "the picture")
    assert output.updated_discoveries[-1] == controller.discoveries[discovery.id]

    device = await hub_pairs(controller, controller.discoveries[discovery.id])
    assert device.product is not None and device.product.image_url == FOUND["image_url"]


async def test_a_picture_found_after_the_pairing_is_saved(
    controller: ZwaveController,
    output: RecordingControllerOutput,
    network: MockNetwork,
    monkeypatch: pytest.MonkeyPatch,
):
    await controller.start()
    device = await hub_pairs(controller, await discover(controller, output, network, 5, "switch"))
    assert device.product is not None and device.product.image_url is None

    controller._pictures._entries.clear()
    monkeypatch.setattr(pictures, "find_picture", AsyncMock(return_value=FOUND))
    await controller._look_up_picture(device.product)

    product = (await stored(controller, device.physical_id)).product
    assert product is not None and product.image_url == FOUND["image_url"]

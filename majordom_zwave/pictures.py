"""Pictures of products, which Z-Wave itself has none of: the OpenSmartHouse database, openHAB's, has one of many."""

import asyncio
import json
import logging
import time
from pathlib import Path
from typing import Any
from urllib.parse import quote

from aiohttp import ClientError, ClientSession, ClientTimeout
from majordom_integration_sdk.schemas.device import ProductIdentity

log = logging.getLogger(__name__)

_SITE = "https://www.opensmarthouse.org"
_CANDIDATES = 2  # a product has an entry for each range of its firmware versions
_PAUSE = 10  # seconds after each request: a small community site
_MISS_TTL = 7 * 24 * 3600  # seconds until a product without a picture is looked up again
_ERROR_TTL = 3600


class Pictures:
    """What was found by a product's ids, misses too, kept in ``file``: a device that joins again costs no request."""

    def __init__(self, file: Path):
        self._file = file
        self._one_at_a_time = asyncio.Lock()
        self._looking_up: set[str] = set()
        try:
            self._entries: dict[str, dict[str, Any]] = json.loads(file.read_text())
        except (OSError, ValueError):
            self._entries = {}

    def add_to(self, product: ProductIdentity) -> ProductIdentity:
        """The product with the picture found and its page."""
        found = self._entries.get(_key(product), {})
        return product.model_copy(update=found) if "image_url" in found else product

    def is_due(self, product: ProductIdentity) -> bool:
        if _key(product) in self._looking_up:
            return False
        entry = self._entries.get(_key(product))
        return entry is None or ("retry_at" in entry and entry["retry_at"] <= time.time())

    async def look_up(self, product: ProductIdentity):
        if not self.is_due(product):
            return
        self._looking_up.add(key := _key(product))
        try:
            async with self._one_at_a_time:
                entry = await find_picture(product) or {"retry_at": time.time() + _MISS_TTL}
        except (ClientError, TimeoutError, LookupError, TypeError, ValueError) as error:
            log.info(f"No picture for Z-Wave product {key} for now: {error!r}")
            entry = {"retry_at": time.time() + _ERROR_TTL}
        finally:
            self._looking_up.discard(key)
        self._entries[key] = entry
        self._file.write_text(json.dumps(self._entries))


async def find_picture(product: ProductIdentity) -> dict[str, str] | None:
    """Only the ids are sent. None when the database has no picture of that very product; a site that refuses or can't
    be read raises."""
    manufacturer_id = int(product.vendor_id or "", 16)
    ids = (product.product_id or "").replace("0x", "").upper()  # "0002:0064": type and id
    async with ClientSession(timeout=ClientTimeout(total=10), raise_for_status=True) as session:
        found = await _ask(session, "list", manufacturer=manufacturer_id, filter=ids)
        newest = sorted((device["id"] for device in found["devices"]), reverse=True)
        for id in newest[:_CANDIDATES]:
            device = await _ask(session, "read", device_id=id)
            if device["manufacturer"]["reference"] != manufacturer_id:
                continue
            if ids in device["device_ref"].upper().split(",") and (picture := _picture(device["documents"])):
                page = f"{_SITE}/zwavedatabase/{id}"
                return {"image_url": f"{page}/reference/{quote(picture)}", "product_url": page}
    return None


def _picture(documents: list[dict[str, Any]]) -> str | None:
    pictures = [
        document
        for document in documents
        if document["file"].lower().endswith((".png", ".jpg", ".jpeg", ".webp"))
        and "noimage" not in "".join(filter(str.isalpha, f"{document['file']}{document['label']}".lower()))
    ]
    pictures.sort(key=lambda document: document["label"] != "Product Image")  # the ones called that first
    return pictures[0]["file"] if pictures else None


def _key(product: ProductIdentity) -> str:
    return f"{product.vendor_id}/{product.product_id}"


async def _ask(session: ClientSession, what: str, **query: str | int) -> dict[str, Any]:
    async with session.get(f"{_SITE}/dmxConnect/api/zwavedatabase/device/{what}.php", params=query) as response:
        answer = await response.json()
    await asyncio.sleep(_PAUSE)
    return answer

"""Private storage of the VM prices taken from price sheets, one file per billing source."""
from __future__ import annotations

from .published_index_store import PublishedIndexStore

PREFIX = "price-sheet-projection/"


class VmPriceStore(PublishedIndexStore):
    INDEX, VERSION, ENTRIES = PREFIX + "current.json", 1, "sources"

"""Committed Cost Details evidence contract, independent of physical layout."""
from __future__ import annotations

from dataclasses import dataclass

from storage.cost_details_config_store import CostDetailsConfigStore
from storage.cost_details_store import CostDetailsStore


@dataclass(frozen=True)
class CostDetailsInputs:
    snapshots: dict
    source_settings: dict


class CostDetailsReader:
    def __init__(self, store: CostDetailsStore | None = None, *, configuration=None) -> None:
        self.store = store or CostDetailsStore()
        self.configuration = configuration or CostDetailsConfigStore()

    def capture(self) -> CostDetailsInputs:
        """Return the complete committed set and settings; failures are not empty sets.

        Snapshot descriptors are opaque identities/provenance: retain and compare
        them intact, and pass them back to the reader without interpreting them.
        """
        snapshots = self.store.committed_snapshots()
        settings = self.configuration.read()
        return CostDetailsInputs(snapshots, {"revision": settings["revision"], "sources": settings["sources"]})

    def open(self):
        """Activity-local reads with opaque cursors and <=8192-row record batches.

        Each step exposes schema, batches, cursor, progress and completion. A
        metadata-only step has no schema. Fully consume a data step before
        persisting its cursor; close the context before an activity returns.
        """
        return self.store.open_reader()

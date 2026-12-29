"""Small strict Blob double for cross-layer generation and lease tests."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from azure.core import MatchConditions
from azure.core.exceptions import HttpResponseError, ResourceExistsError, ResourceNotFoundError


class FakeContainer:
    def __init__(self):
        self.data = {}
        self.etags = {}
        self.leases = {}
        self.reads = 0
        self.downloaded = 0
        self.writes = []
        self.blocks = {}
        self.modified = {}

    def get_blob_client(self, name):
        return FakeBlob(self, name)

    def delete_blobs(self, *names):
        for name in names:
            self.get_blob_client(name).delete_blob()

    def list_blobs(self, *, name_starts_with, **kwargs):
        return FakePages([
            SimpleNamespace(name=name, last_modified=self.modified[name])
            for name in sorted(self.data) if name.startswith(name_starts_with)
        ])


class FakePages:
    def __init__(self, values):
        self.values = values
        self.continuation_token = None

    def __iter__(self):
        return iter(self.values)

    def by_page(self, continuation_token=None):
        start = int(continuation_token or 0)
        self.continuation_token = str(start + 100) if start + 100 < len(self.values) else None
        self.page = self.values[start:start + 100]
        self.consumed = False
        return self

    def __next__(self):
        if self.consumed:
            raise StopIteration
        self.consumed = True
        return self.page


class FakeLease:
    def __init__(self, blob):
        self.blob = blob
        self.active = True

    def renew(self):
        if not self.active:
            raise RuntimeError("Reader lease lost.")

    def release(self):
        self.active = False
        self.blob.container.leases.pop(self.blob.name, None)


class FakeBlob:
    def __init__(self, container, name):
        self.container, self.name = container, name

    def exists(self):
        return self.name in self.container.data

    def get_blob_properties(self):
        if not self.exists():
            raise ResourceNotFoundError("Blob missing.")
        return SimpleNamespace(size=len(self.container.data[self.name]), etag=self.container.etags[self.name])

    def download_blob(self, *, offset=0, length=None, **options):
        properties = self.get_blob_properties()
        if options.get("etag") not in (None, properties.etag):
            raise HttpResponseError("ETag mismatch.")
        data = self.container.data[self.name][offset:offset + length if length is not None else None]
        self.container.reads += 1
        self.container.downloaded += len(data)
        return SimpleNamespace(readall=lambda: data, properties=properties)

    def upload_blob(self, data, *, overwrite=False, **options):
        if self.exists() and not overwrite:
            raise ResourceExistsError("Blob exists.")
        if options.get("etag") not in (None, self.container.etags.get(self.name)):
            raise HttpResponseError("ETag mismatch.")
        if options.get("match_condition") is MatchConditions.IfPresent and not self.exists():
            error = HttpResponseError("Blob missing.")
            error.status_code = 412
            raise error
        self.container.data[self.name] = data if isinstance(data, bytes) else data.read()
        self.container.etags[self.name] = str(int(self.container.etags.get(self.name, "0")) + 1)
        self.container.modified[self.name] = datetime.now(timezone.utc).replace(microsecond=0)
        self.container.writes.append(self.name)

    def stage_block(self, block_id, data, *, length):
        assert len(data) == length
        self.container.blocks.setdefault(self.name, {})[block_id] = data

    def commit_block_list(self, blocks, **options):
        staged = self.container.blocks[self.name]
        self.upload_blob(b"".join(staged[block] for block in blocks), overwrite=True, **options)

    def acquire_lease(self, lease_duration):
        self.get_blob_properties()
        if self.name in self.container.leases:
            error = HttpResponseError("Reader busy.")
            error.error_code = "LeaseAlreadyPresent"
            raise error
        lease = FakeLease(self)
        self.container.leases[self.name] = lease
        return lease

    def delete_blob(self, lease=None):
        if self.name in self.container.leases and self.container.leases[self.name] is not lease:
            raise HttpResponseError("Blob leased.")
        if not self.exists():
            raise ResourceNotFoundError("Blob missing.")
        del self.container.data[self.name]
        self.container.leases.pop(self.name, None)

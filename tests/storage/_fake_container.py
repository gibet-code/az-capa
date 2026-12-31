"""In-memory Blob container with the calls used by the billing stores."""
from __future__ import annotations

from types import SimpleNamespace

from azure.core.exceptions import ResourceExistsError, ResourceModifiedError, ResourceNotFoundError


class FakeContainer:
    def __init__(self):
        self.blobs: dict[str, bytes] = {}
        self._blocks: dict[str, dict[str, bytes]] = {}
        self._versions: dict[str, int] = {}

    def get_blob_client(self, name):
        return _FakeBlob(self, name)

    def list_blobs(self, *, name_starts_with, results_per_page=100, include=None):
        names = sorted(name for name in {*self.blobs, *self._blocks} if name.startswith(name_starts_with))
        return SimpleNamespace(by_page=lambda continuation_token=None: _Pages(names, results_per_page, continuation_token))

    def delete_blobs(self, *names):
        for name in names:
            self.blobs.pop(name, None)
            self._blocks.pop(name, None)


class _Pages:
    def __init__(self, names, size, token):
        start = next((index for index, name in enumerate(names) if token is not None and name > token), 0 if token is None else len(names))
        self._page = names[start:start + size]
        self.continuation_token = self._page[-1] if len(names) > start + size else None

    def __iter__(self):
        return self

    def __next__(self):
        if self._page is None:
            raise StopIteration
        page, self._page = self._page, None
        return [SimpleNamespace(name=name) for name in page]


class _FakeBlob:
    def __init__(self, container, name):
        self._container, self._name = container, name

    def _data(self):
        if self._name not in self._container.blobs:
            raise ResourceNotFoundError()
        return self._container.blobs[self._name]

    def _etag(self):
        return f"etag-{self._container._versions.get(self._name, 0)}"

    def get_blob_properties(self):
        return SimpleNamespace(size=len(self._data()), etag=self._etag())

    def download_blob(self, *, offset=0, length=None, **_options):
        data = self._data()[offset:None if length is None else offset + length]
        return SimpleNamespace(readall=lambda: data, properties=SimpleNamespace(etag=self._etag()))

    def upload_blob(self, data, *, overwrite=False, etag=None, **_options):
        if not overwrite and self._name in self._container.blobs:
            raise ResourceExistsError()
        if etag is not None and etag != self._etag():
            raise ResourceModifiedError()
        self._container._versions[self._name] = self._container._versions.get(self._name, 0) + 1
        self._container.blobs[self._name] = data

    def stage_block(self, block_id, data, length=None):
        self._container._blocks.setdefault(self._name, {})[block_id] = data

    def commit_block_list(self, blocks, **_options):
        staged = self._container._blocks.pop(self._name)
        self._container.blobs[self._name] = b"".join(staged[block] for block in blocks)

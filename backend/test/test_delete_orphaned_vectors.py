"""delete_space also removes vectors that the knowledge base does not list.

A failed refresh writes vectors before it commits the knowledge base, and the
refresh tolerates partial vector-delete failures, so a space can own vectors
that ``knowledge_base.json`` never names. Deleting the space must sweep those.
"""

import pytest

from src.core.logging_utils import StorageError
from src.service.codekb_service import CodeKBService, ServiceError
from src.vector.s3_vectors_client import S3VectorsClient

from .test_service_spaces import _seed_ready_space


def _vec(key: str, space_id: str) -> dict:
    return {
        "key": key,
        "data": {"float32": [0.1] * 1024},
        "metadata": {"space_id": space_id, "description": "seeded"},
    }


class _FakeS3Vectors:
    """Minimal s3vectors client: filtered query_vectors plus delete_vectors."""

    def __init__(self, space_id: str, keys: list[str], returned_extra: list[str] | None = None):
        self.space_id = space_id
        self.keys = list(keys)
        self.returned_extra = list(returned_extra or [])
        self.query_calls = 0
        self.deleted: list[str] = []

    def query_vectors(self, **kwargs):
        self.query_calls += 1
        assert kwargs["filter"] == {"space_id": {"$eq": self.space_id}}
        assert kwargs["topK"] <= 100
        assert len(kwargs["queryVector"]["float32"]) == 1024
        found = (self.keys + self.returned_extra)[: kwargs["topK"]]
        return {"vectors": [{"key": k} for k in found]}

    def delete_vectors(self, vectorBucketName, indexName, keys):
        self.deleted.extend(keys)
        self.keys = [k for k in self.keys if k not in keys]
        self.returned_extra = [k for k in self.returned_extra if k not in keys]


def _client(fake: _FakeS3Vectors) -> S3VectorsClient:
    client = S3VectorsClient.__new__(S3VectorsClient)
    client.s3vectors = fake
    client.bucket_name = "b"
    client.index_name = "i"
    client._dimension = 1024
    return client


class TestSweepClient:
    def test_sweep_deletes_all_orphans_over_several_rounds(self):
        fake = _FakeS3Vectors("s", [f"s::o{i}" for i in range(7)])
        client = _client(fake)

        assert client.delete_vectors_for_space("s", top_k=3) == 7
        assert sorted(fake.deleted) == sorted(f"s::o{i}" for i in range(7))
        assert fake.query_calls == 4  # 3 + 3 + 1, then an empty round

        fake.query_calls = 0
        assert client.delete_vectors_for_space("s", top_k=3) == 0
        assert fake.query_calls == 1

    def test_sweep_never_deletes_keys_outside_the_space_prefix(self):
        fake = _FakeS3Vectors("s", ["s::a"], returned_extra=["t::x"])
        client = _client(fake)

        assert client.delete_vectors_for_space("s") == 1
        assert fake.deleted == ["s::a"]
        assert "t::x" in fake.returned_extra

    def test_sweep_stops_when_deleted_keys_keep_coming_back(self):
        fake = _FakeS3Vectors("s", ["s::a"])
        fake.delete_vectors = lambda **kw: None  # deletes are silently ineffective
        client = _client(fake)

        with pytest.raises(StorageError):
            client.delete_vectors_for_space("s")
        assert fake.query_calls == 2


class TestDeleteSpaceSweep:
    @pytest.mark.anyio
    async def test_delete_space_removes_vectors_missing_from_the_kb(self, mock_s3vectors):
        service = CodeKBService.instance()
        store = mock_s3vectors._vectors_store
        _seed_ready_space(service, "orphan-sweep")  # KB lists only orphan-sweep::mod.fn
        store["orphan-sweep::mod.fn"] = _vec("orphan-sweep::mod.fn", "orphan-sweep")
        store["orphan-sweep::left-by-failed-refresh"] = _vec(
            "orphan-sweep::left-by-failed-refresh", "orphan-sweep"
        )
        store["other-space::x"] = _vec("other-space::x", "other-space")

        await service.delete_space("orphan-sweep")

        assert set(store) == {"other-space::x"}
        store.clear()

    @pytest.mark.anyio
    async def test_sweep_failure_aborts_and_leaves_metadata(self, mock_s3vectors, monkeypatch):
        service = CodeKBService.instance()
        store = mock_s3vectors._vectors_store
        _seed_ready_space(service, "sweep-fails")
        store["sweep-fails::mod.fn"] = _vec("sweep-fails::mod.fn", "sweep-fails")
        monkeypatch.setattr(
            mock_s3vectors.query_vectors, "side_effect", RuntimeError("query unavailable")
        )

        with pytest.raises(ServiceError):
            await service.delete_space("sweep-fails")

        assert service._read_status("sweep-fails").get("status") == "FAILED"
        assert any(s["space_id"] == "sweep-fails" for s in service.list_spaces())
        store.clear()

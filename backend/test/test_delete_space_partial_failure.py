"""delete_space must not report success when S3 refuses to delete some objects.

``DeleteObjects`` answers HTTP 200 even when individual keys fail; the failures are
listed under ``Errors`` in the response body. These tests make the mocked bucket
refuse one key that way and check that the delete is reported as failed and can be
retried.
"""

import json

import pytest

from src.service.codekb_service import CodeKBService, ServiceError
from test.test_service_spaces import _seed_ready_space

REFUSED_SUFFIX = "knowledge_base.json"


def _refuse_one_key(client, monkeypatch):
    """Make delete_objects keep keys ending in REFUSED_SUFFIX and report them as errors."""
    real = client.delete_objects
    state = {"refuse": True}

    def delete_objects(**kwargs):
        if not state["refuse"]:
            return real(**kwargs)
        objects = kwargs["Delete"]["Objects"]
        refused = [o["Key"] for o in objects if o["Key"].endswith(REFUSED_SUFFIX)]
        allowed = [o for o in objects if not o["Key"].endswith(REFUSED_SUFFIX)]
        response = real(Bucket=kwargs["Bucket"], Delete={"Objects": allowed})
        response["Errors"] = [
            {"Key": k, "Code": "AccessDenied", "Message": "Access Denied"} for k in refused
        ]
        return response

    monkeypatch.setattr(client, "delete_objects", delete_objects)
    return state


def _keys(service: CodeKBService, space_id: str) -> list[str]:
    client = service.kb_manager.s3_client
    bucket = service.kb_manager._get_s3_bucket()
    listed = client.list_objects_v2(Bucket=bucket, Prefix=f"spaces/{space_id}/")
    return sorted(o["Key"] for o in listed.get("Contents", []))


class TestDeleteSpacePartialFailure:
    @pytest.mark.anyio
    async def test_refused_key_fails_the_delete(self, mock_s3vectors, monkeypatch):
        service = CodeKBService.instance()
        _seed_ready_space(service, "partial-space")
        _refuse_one_key(service.kb_manager.s3_client, monkeypatch)

        with pytest.raises(ServiceError):
            await service.delete_space("partial-space")

    @pytest.mark.anyio
    async def test_failed_delete_keeps_the_space_retryable(self, mock_s3vectors, monkeypatch):
        service = CodeKBService.instance()
        _seed_ready_space(service, "retry-space")
        state = _refuse_one_key(service.kb_manager.s3_client, monkeypatch)

        with pytest.raises(ServiceError):
            await service.delete_space("retry-space")

        # The status record is the tombstone: it must still exist, say FAILED, and
        # the space must still be listed so the user can retry.
        assert any(s["space_id"] == "retry-space" for s in service.list_spaces())
        bucket = service.kb_manager._get_s3_bucket()
        body = service.kb_manager.s3_client.get_object(
            Bucket=bucket, Key="spaces/retry-space/status.json"
        )["Body"].read()
        assert json.loads(body)["status"] == "FAILED"

        # Once S3 stops refusing, the retry finishes and nothing is left behind.
        state["refuse"] = False
        result = await service.delete_space("retry-space")
        assert result["deleted"] is True
        assert _keys(service, "retry-space") == []

    @pytest.mark.anyio
    async def test_clean_delete_still_succeeds(self, mock_s3vectors):
        service = CodeKBService.instance()
        _seed_ready_space(service, "clean-space")

        result = await service.delete_space("clean-space")

        assert result["deleted"] is True
        assert _keys(service, "clean-space") == []

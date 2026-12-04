"""The readiness check must look for the git-credentials KMS key in the key's own region."""

from unittest.mock import MagicMock, patch

import pytest

from src.api.routes import config as routes_config

BUCKET_REGION = "us-west-2"


def _kms_regions(key_arn: str) -> list:
    values = {
        "storage": {
            "s3": {"region": BUCKET_REGION, "bucket_name": "kb"},
            "s3_vectors": {"bucket_name": "vec", "index_name": "idx"},
        },
        "gitcreds.kms_key_arn": key_arn,
    }
    calls = []

    def fake_client(service, region_name=None):
        calls.append((service, region_name))
        return MagicMock()

    with (
        patch("boto3.client", fake_client),
        patch.object(routes_config, "get_config", lambda k, d=None: values.get(k, d)),
    ):
        status = routes_config._infrastructure_status()
    assert status["kms_key"] == {"exists": True}
    return [region for service, region in calls if service == "kms"]


def test_key_in_another_region_uses_the_key_region():
    arn = "arn:aws:kms:eu-west-1:111122223333:key/1234abcd-12ab-34cd-56ef-1234567890ab"
    assert _kms_regions(arn) == ["eu-west-1"]


def test_alias_arn_uses_the_alias_region():
    assert _kms_regions("arn:aws:kms:ap-southeast-2:111122223333:alias/codekb") == [
        "ap-southeast-2"
    ]


def test_other_partition_arn_uses_the_key_region():
    arn = "arn:aws-us-gov:kms:us-gov-west-1:111122223333:key/abc"
    assert _kms_regions(arn) == ["us-gov-west-1"]


def test_key_in_the_bucket_region_is_unchanged():
    assert _kms_regions("arn:aws:kms:us-west-2:111122223333:key/abc") == [BUCKET_REGION]


@pytest.mark.parametrize(
    "value",
    [
        "alias/codekb",
        "1234abcd-12ab-34cd-56ef-1234567890ab",
        "not-an-arn",
        "arn:aws:kms",
        "arn:aws:kms::111122223333:key/abc",
        "arn:aws:s3:eu-west-1:111122223333:key/abc",
    ],
)
def test_value_without_a_kms_region_falls_back_to_the_bucket_region(value):
    assert _kms_regions(value) == [BUCKET_REGION]

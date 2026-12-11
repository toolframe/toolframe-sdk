import pytest

from toolframe_sdk.plugin_env import (
    PLUGIN_ENV_PREFIX,
    PRIVATE_AWS_KEYS,
    environment_name,
)


def test_plugin_environment_prefix_and_private_aws_keys():
    assert PLUGIN_ENV_PREFIX == "TOOLFRAME_PLUGIN__"
    assert isinstance(PRIVATE_AWS_KEYS, tuple)
    assert PRIVATE_AWS_KEYS == (
        "AWS_PROFILE",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    )


@pytest.mark.parametrize(
    ("plugin_id", "key", "expected"),
    [
        (
            "object-store-s3",
            "max_object_bytes",
            "TOOLFRAME_PLUGIN__OBJECT_STORE_S3__MAX_OBJECT_BYTES",
        ),
        ("media--sync-", "Aws_Profile", "TOOLFRAME_PLUGIN__MEDIA__SYNC___AWS_PROFILE"),
    ],
)
def test_environment_name(plugin_id, key, expected):
    assert environment_name(plugin_id, key) == expected

"""Environment variable names shared by Toolframe hosts and plugins."""

from typing import NamedTuple

PLUGIN_ENV_PREFIX = "TOOLFRAME_PLUGIN__"


class _PrivateAwsKeys(NamedTuple):
    profile: str = "AWS_PROFILE"
    access_key_id: str = "AWS_ACCESS_KEY_ID"
    secret_access_key: str = "AWS_SECRET_ACCESS_KEY"
    session_token: str = "AWS_SESSION_TOKEN"


PRIVATE_AWS_KEYS = _PrivateAwsKeys()


def environment_name(plugin_id: str, key: str) -> str:
    """Return the deployment variable name for a registered plugin and setting."""
    owner = plugin_id.upper().replace("-", "_")
    return f"{PLUGIN_ENV_PREFIX}{owner}__{key.upper()}"

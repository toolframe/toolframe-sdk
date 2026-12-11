"""Plugin-scoped AWS sessions. Install the SDK's ``aws`` extra to create one."""

from __future__ import annotations

import os
import re
from typing import TYPE_CHECKING

from .contracts import _PLUGIN_ID_PATTERN

if TYPE_CHECKING:
    from boto3 import Session


class PluginAwsIdentityError(ValueError):
    """An explicit AWS identity setting error safe to display to an operator."""


def session_for_plugin(plugin_id: str) -> Session:
    """Create a Boto3 session using the registered plugin's private AWS settings.

    With all four settings absent, Boto3 resolves credentials normally.
    Invalid explicit settings raise PluginAwsIdentityError.
    """
    if not isinstance(plugin_id, str) or not re.fullmatch(
        _PLUGIN_ID_PATTERN, plugin_id
    ):
        raise ValueError("Expected a registered Toolframe plugin ID")
    prefix = f"TOOLFRAME_PLUGIN__{plugin_id.upper().replace('-', '_')}__"
    settings = {}
    for name in (
        "AWS_PROFILE",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
    ):
        value = os.environ.get(prefix + name)
        if value is not None:
            if not value.strip():
                raise PluginAwsIdentityError(f"{prefix}{name} must be nonempty")
            settings[name] = value

    if "AWS_PROFILE" in settings:
        if len(settings) > 1:
            names = ", ".join(prefix + name for name in settings)
            raise PluginAwsIdentityError(f"Cannot combine {names}")
        return _profile_session(settings["AWS_PROFILE"], prefix + "AWS_PROFILE")

    if settings and not {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY"}.issubset(
        settings
    ):
        raise PluginAwsIdentityError(
            f"Explicit AWS credentials require {prefix}AWS_ACCESS_KEY_ID "
            f"and {prefix}AWS_SECRET_ACCESS_KEY"
        )

    import boto3

    return boto3.Session(**{name.lower(): value for name, value in settings.items()})


def _profile_session(profile: str, source: str) -> Session:
    import boto3
    from botocore.credentials import (
        CredentialResolver,
        ProfileProviderBuilder,
        RefreshableCredentials,
    )
    from botocore.exceptions import BotoCoreError
    from botocore.session import Session as BotocoreSession

    try:
        core = BotocoreSession(profile=profile)
        # Keep the role provider's explicit source_profile / credential_source
        # support. Limit the rest of this session's chain to profile providers.
        role = core.get_component("credential_provider").get_provider("assume-role")
        providers = ProfileProviderBuilder(core, cache=role.cache).providers(
            profile_name=profile, disable_env_vars=True
        )
        core.register_component(
            "credential_provider", CredentialResolver([role, *providers])
        )
        session = boto3.Session(botocore_session=core)
        credentials = session.get_credentials()
    except BotoCoreError, OSError, ValueError:
        # Provider errors can contain profile names or credential_process output.
        raise PluginAwsIdentityError(
            f"Cannot load AWS credentials from {source}"
        ) from None
    # Reading keys from a refreshable provider can make a signed request.
    if credentials is None or (
        not isinstance(credentials, RefreshableCredentials)
        and not (credentials.access_key and credentials.secret_key)
    ):
        raise PluginAwsIdentityError(
            f"The profile selected by {source} has no usable credentials"
        )
    return session

import io
import logging
import os
import sys
import traceback
from contextlib import closing
from datetime import UTC, datetime, timedelta

import boto3
import pytest
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError
from botocore.httpsession import URLLib3Session
from urllib3.response import HTTPResponse

from toolframe_sdk.aws import PluginAwsIdentityError, session_for_plugin

PLUGIN_ID = "media--sync"
PREFIX = "TOOLFRAME_PLUGIN__MEDIA__SYNC__"
PROFILE = "AWS_PROFILE"
ACCESS = "AWS_ACCESS_KEY_ID"
SECRET = "AWS_SECRET_ACCESS_KEY"
TOKEN = "AWS_SESSION_TOKEN"


@pytest.fixture(autouse=True)
def aws_environment(monkeypatch, tmp_path):
    for name in tuple(os.environ):
        if name.startswith(("AWS_", "TOOLFRAME_PLUGIN__")):
            monkeypatch.delenv(name)
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "config"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "credentials"))
    monkeypatch.setenv("BOTO_CONFIG", str(tmp_path / "boto"))
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "true")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")

    def unexpected_request(self, request):
        pytest.fail("Unexpected external request")

    monkeypatch.setattr(URLLib3Session, "send", unexpected_request)


def test_omitted_owner_settings_use_new_native_session(monkeypatch):
    monkeypatch.setenv(ACCESS, "deployment-id")
    monkeypatch.setenv(SECRET, "deployment-secret")
    monkeypatch.setenv("TOOLFRAME_PLUGIN__MEDIA_SYNC__AWS_ACCESS_KEY_ID", "other-id")
    monkeypatch.setenv("TOOLFRAME_PLUGIN__MEDIA__AWS_PROFILE", "")
    default = boto3.DEFAULT_SESSION

    first = session_for_plugin(PLUGIN_ID)
    second = session_for_plugin(PLUGIN_ID)

    assert first is not second
    assert first.get_credentials().method == "env"
    assert second.get_credentials().access_key == "deployment-id"
    assert boto3.DEFAULT_SESSION is default


@pytest.mark.parametrize("with_token", [False, True])
def test_owner_key_pair_overrides_only_its_session(monkeypatch, caplog, with_token):
    monkeypatch.setenv(ACCESS, "deployment-id")
    monkeypatch.setenv(SECRET, "deployment-secret")
    monkeypatch.setenv(TOKEN, "deployment-token")
    monkeypatch.setenv(PREFIX + ACCESS, "owner-id")
    monkeypatch.setenv(PREFIX + SECRET, "owner-secret")
    if with_token:
        monkeypatch.setenv(PREFIX + TOKEN, "owner-token")
    caplog.set_level(logging.DEBUG)
    default = boto3.DEFAULT_SESSION

    session = session_for_plugin(PLUGIN_ID)
    credentials = session.get_credentials().get_frozen_credentials()

    assert credentials.access_key == "owner-id"
    assert credentials.secret_key == "owner-secret"
    assert credentials.token == ("owner-token" if with_token else None)
    assert (
        session_for_plugin("media-sync").get_credentials().access_key == "deployment-id"
    )
    assert os.environ[TOKEN] == "deployment-token"
    assert boto3.DEFAULT_SESSION is default
    for value in ("owner-id", "owner-secret", "owner-token"):
        assert value not in caplog.text


@pytest.mark.parametrize("key", [PROFILE, ACCESS, SECRET, TOKEN])
@pytest.mark.parametrize("empty", ["", "  "])
def test_explicit_blank_is_invalid_even_with_ambient_credentials(
    monkeypatch, key, empty
):
    monkeypatch.setenv(ACCESS, "deployment-id")
    monkeypatch.setenv(SECRET, "deployment-secret")
    monkeypatch.setenv(PREFIX + key, empty)
    with pytest.raises(PluginAwsIdentityError, match=PREFIX + key):
        session_for_plugin(PLUGIN_ID)


@pytest.mark.parametrize(
    "keys",
    [
        (ACCESS,),
        (SECRET,),
        (TOKEN,),
        (ACCESS, TOKEN),
        (SECRET, TOKEN),
        (PROFILE, ACCESS),
        (PROFILE, SECRET),
        (PROFILE, TOKEN),
        (PROFILE, ACCESS, SECRET, TOKEN),
    ],
)
def test_invalid_combinations_report_source_names(monkeypatch, keys):
    for key in keys:
        monkeypatch.setenv(PREFIX + key, "private-setting")
    with pytest.raises(ValueError) as error:
        session_for_plugin(PLUGIN_ID)
    assert isinstance(error.value, PluginAwsIdentityError)
    assert PREFIX in str(error.value)
    assert "private-setting" not in str(error.value)


def test_invalid_id_cannot_alias_a_registered_owner(monkeypatch):
    monkeypatch.setenv(PREFIX + ACCESS, "owner-id")
    monkeypatch.setenv(PREFIX + SECRET, "owner-secret")
    with pytest.raises(ValueError) as error:
        session_for_plugin("media__sync")
    assert not isinstance(error.value, PluginAwsIdentityError)


@pytest.mark.parametrize("explicit_keys", [False, True])
@pytest.mark.parametrize("error_type", [ValueError, OSError])
def test_native_session_errors_keep_their_original_type(
    monkeypatch, explicit_keys, error_type
):
    if explicit_keys:
        monkeypatch.setenv(PREFIX + ACCESS, "owner-id")
        monkeypatch.setenv(PREFIX + SECRET, "owner-secret")
    native_error = error_type("private native detail")

    def fail(**kwargs):
        raise native_error

    monkeypatch.setattr(boto3, "Session", fail)
    with pytest.raises(error_type) as error:
        session_for_plugin(PLUGIN_ID)
    assert error.value is native_error


def test_named_profile_uses_only_its_credentials_and_settings(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv(PREFIX + PROFILE, "private-profile")
    monkeypatch.setenv(ACCESS, "deployment-id")
    monkeypatch.setenv(SECRET, "deployment-secret")
    monkeypatch.delenv("AWS_DEFAULT_REGION")
    (tmp_path / "config").write_text("[profile private-profile]\nregion = eu-west-1\n")
    (tmp_path / "credentials").write_text(
        "[default]\naws_access_key_id = default-id\naws_secret_access_key = default-secret\n"
        "[private-profile]\naws_access_key_id = owner-id\naws_secret_access_key = owner-secret\n"
    )
    caplog.set_level(logging.DEBUG)

    session = session_for_plugin(PLUGIN_ID)

    assert session.profile_name == "private-profile"
    assert session.region_name == "eu-west-1"
    credentials = session.get_credentials()
    assert credentials.access_key == "owner-id"
    assert credentials.secret_key == "owner-secret"
    for value in ("private-profile", "owner-id", "owner-secret"):
        assert value not in caplog.text


@pytest.mark.parametrize(
    "config",
    [
        "",
        "[profile private-profile]\nregion = eu-west-1\n",
        "[profile private-profile]\naws_access_key_id = profile-id\n",
        "[profile private-profile]\naws_access_key_id =\naws_secret_access_key = profile-secret\n",
        "[profile private-profile]\nrole_arn = arn:aws:iam::111122223333:role/test\nsource_profile = absent\n",
    ],
    ids=["missing", "region-only", "partial-keys", "blank-key", "missing-role-source"],
)
def test_unusable_profile_rejects_all_implicit_sources(
    monkeypatch, tmp_path, caplog, config
):
    monkeypatch.setenv(PREFIX + PROFILE, "private-profile")
    monkeypatch.setenv(ACCESS, "deployment-id")
    monkeypatch.setenv(SECRET, "deployment-secret")
    monkeypatch.setenv("AWS_PROFILE", "default")
    monkeypatch.setenv("AWS_WEB_IDENTITY_TOKEN_FILE", str(tmp_path / "ambient-token"))
    monkeypatch.setenv("AWS_ROLE_ARN", "arn:aws:iam::111122223333:role/deployment")
    monkeypatch.setenv("AWS_CONTAINER_CREDENTIALS_RELATIVE_URI", "/deployment")
    monkeypatch.setenv("AWS_EC2_METADATA_DISABLED", "false")
    (tmp_path / "config").write_text(config)
    (tmp_path / "credentials").write_text(
        "[default]\naws_access_key_id = default-id\naws_secret_access_key = default-secret\n"
    )
    (tmp_path / "boto").write_text(
        "[Credentials]\naws_access_key_id = legacy-id\naws_secret_access_key = legacy-secret\n"
    )
    caplog.set_level(logging.DEBUG)

    with pytest.raises(PluginAwsIdentityError, match=PREFIX + PROFILE) as error:
        session_for_plugin(PLUGIN_ID)

    assert "private-profile" not in str(error.value)
    assert "private-profile" not in caplog.text


def xml_response(request, status, xml):
    raw = HTTPResponse(body=io.BytesIO(xml.encode()), preload_content=False)
    return AWSResponse(request.url, status, {"Content-Type": "text/xml"}, raw)


@pytest.mark.parametrize(
    ("config", "method"),
    [
        (
            "role_arn = arn:aws:iam::111122223333:role/test\nweb_identity_token_file = token\n",
            "assume-role-with-web-identity",
        ),
        (
            (
                "sso_session = login\nsso_account_id = 111122223333\nsso_role_name = test\n"
                "[sso-session login]\nsso_start_url = https://login.example/start\nsso_region = us-east-1\n"
            ),
            "sso",
        ),
    ],
)
def test_profile_managed_providers_stay_deferred(monkeypatch, tmp_path, config, method):
    monkeypatch.setenv(PREFIX + PROFILE, "owner-profile")
    (tmp_path / "config").write_text("[profile owner-profile]\n" + config)
    assert session_for_plugin(PLUGIN_ID).get_credentials().method == method


def test_profile_process_errors_keep_provider_output_private(
    monkeypatch, tmp_path, caplog
):
    monkeypatch.setenv(PREFIX + PROFILE, "private-profile")
    process = tmp_path / "provider.py"
    process.write_text("import sys\nsys.exit('provider-secret')\n")
    (tmp_path / "config").write_text(
        f'[profile private-profile]\ncredential_process = "{sys.executable}" "{process}"\n'
    )
    caplog.set_level(logging.DEBUG)
    with pytest.raises(PluginAwsIdentityError, match=PREFIX + PROFILE) as error:
        session_for_plugin(PLUGIN_ID)
    assert "provider-secret" not in "".join(traceback.format_exception(error.value))
    assert "provider-secret" not in caplog.text


@pytest.mark.parametrize(
    ("source", "signing_key"),
    [
        ("source_profile = default", "profile-id"),
        ("credential_source = Environment", "deployment-id"),
    ],
)
def test_role_credentials_refresh_from_declared_source(
    monkeypatch, tmp_path, source, signing_key
):
    monkeypatch.setenv(PREFIX + PROFILE, "owner-role")
    monkeypatch.setenv(ACCESS, "deployment-id")
    monkeypatch.setenv(SECRET, "deployment-secret")
    (tmp_path / "credentials").write_text(
        "[default]\naws_access_key_id = profile-id\naws_secret_access_key = profile-secret\n"
    )
    (tmp_path / "config").write_text(
        f"[profile owner-role]\nrole_arn = arn:aws:iam::111122223333:role/test\n{source}\n"
    )
    requests = []

    def assume_role(self, request):
        assert f"Credential={signing_key}/".encode() in request.headers["Authorization"]
        requests.append(request)
        # The first role credential is inside the refresh window.
        expires = datetime.now(UTC) + timedelta(minutes=1 if len(requests) == 1 else 60)
        return xml_response(
            request,
            200,
            f"""
            <AssumeRoleResponse><AssumeRoleResult><Credentials>
            <AccessKeyId>role-id-{len(requests)}</AccessKeyId>
            <SecretAccessKey>role-secret</SecretAccessKey><SessionToken>role-token</SessionToken>
            <Expiration>{expires.isoformat()}</Expiration>
            </Credentials></AssumeRoleResult></AssumeRoleResponse>""",
        )

    monkeypatch.setattr(URLLib3Session, "send", assume_role)
    credentials = session_for_plugin(PLUGIN_ID).get_credentials()
    assert not requests
    assert credentials.get_frozen_credentials().access_key == "role-id-1"
    assert credentials.get_frozen_credentials().access_key == "role-id-2"
    assert len(requests) == 2


def test_invalid_key_error_comes_from_first_signed_call(monkeypatch):
    monkeypatch.setenv(PREFIX + ACCESS, "invalid-owner-id")
    monkeypatch.setenv(PREFIX + SECRET, "invalid-owner-secret")
    requests = []

    def reject(self, request):
        requests.append(request)
        assert b"Credential=invalid-owner-id/" in request.headers["Authorization"]
        return xml_response(
            request,
            403,
            """
            <ErrorResponse><Error><Code>InvalidClientTokenId</Code>
            <Message>Invalid credentials</Message></Error></ErrorResponse>""",
        )

    monkeypatch.setattr(URLLib3Session, "send", reject)
    with closing(session_for_plugin(PLUGIN_ID).client("sts")) as sts:
        assert not requests
        with pytest.raises(ClientError) as error:
            sts.get_caller_identity()
    assert error.value.response["Error"]["Code"] == "InvalidClientTokenId"
    assert len(requests) == 1

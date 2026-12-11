# Plugin-scoped AWS sessions

Use `toolframe_sdk.aws.session_for_plugin(plugin_id)` to create a Boto3 session
for a plugin. Declare the optional AWS dependency in the plugin's package.

```toml
[project]
dependencies = ["toolframe-sdk[aws]>=0.4.3,<1"]
```

Pass the registered ID from the worker context. Create clients from the returned
session so they use the selected identity.

```python
from toolframe_sdk import RuntimeContext
from toolframe_sdk.aws import session_for_plugin


def s3_client(context: RuntimeContext):
    return session_for_plugin(context.plugin_id).client("s3")
```

The helper reads four private environment variables for that ID. It uppercases
the ID and replaces each hyphen with one underscore. For `object-store-s3`, the
full profile variable is `TOOLFRAME_PLUGIN__OBJECT_STORE_S3__AWS_PROFILE`.
Apply the same prefix to each suffix in the table.

| Suffixes set for this plugin | Credential source |
| --- | --- |
| None | A new `boto3.Session()` using Boto3's normal credential chain |
| `AWS_PROFILE` | The named profile's own credential providers |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` | An explicit key pair |
| `AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY`, `AWS_SESSION_TOKEN` | An explicit temporary key pair and its token |

A named role profile can use its declared `source_profile` or
`credential_source`. Boto3 manages refresh for role, web identity, IAM Identity
Center and process credentials that support it. A profile containing only
settings such as a region fails even if the deployment has working default,
environment, ECS or EC2 credentials. [Boto3 credential providers](https://docs.aws.amazon.com/boto3/latest/guide/credentials.html)

Blank settings, other combinations and locally unresolvable profiles raise
`toolframe_sdk.aws.PluginAwsIdentityError` during session creation. This
`ValueError` subclass identifies settings by name and its message is safe to
show to operators. Use a plugin-defined message for other AWS or OS errors
because those exceptions can contain private values.

AWS checks the validity and permissions of an explicit key pair on the first
signed request. Handle that service error in the operation that uses the client.

Keep all four values out of plugin configuration, descriptors, logs and service
responses. Each call creates an independent session and leaves the process
environment and Boto3's default session intact.

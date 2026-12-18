"""The platform's keyless Google credentials for tests: a credential
configuration as Google's ``gcloud iam workload-identity-pools
create-cred-config`` writes it for a projected token in plain text
(``google_ads_dm.client``)."""

from __future__ import annotations

import json
from pathlib import Path

#: The pod's projected Kubernetes service account token, exchanged at STS.
SUBJECT_TOKEN = "eyJhbGciOiJSUzI1NiJ9.not-a-real-projected-token"
SERVICE_ACCOUNT_EMAIL = "platform-ads@platform-project.iam.gserviceaccount.com"
PROVIDER = (
    "//iam.googleapis.com/projects/1/locations/global/"
    "workloadIdentityPools/cluster/providers/k3s-cluster"
)
STS_URL = "https://sts.googleapis.com/v1/token"
IMPERSONATION_URL = (
    "https://iamcredentials.googleapis.com/v1/projects/-/serviceAccounts/"
    f"{SERVICE_ACCOUNT_EMAIL}:generateAccessToken"
)


def credential_configuration(token_path: str, **overrides) -> dict:
    """The configuration whose projected token is the file at
    *token_path*, with *overrides* on its top level."""
    return {
        "universe_domain": "googleapis.com",
        "type": "external_account",
        "audience": PROVIDER,
        "subject_token_type": "urn:ietf:params:oauth:token-type:jwt",
        "token_url": STS_URL,
        "credential_source": {
            "file": token_path,
            "format": {"type": "text"},
        },
        "service_account_impersonation_url": IMPERSONATION_URL,
        **overrides,
    }


def write_credential_configuration(directory: Path) -> str:
    """Write the projected token and the configuration that names it into
    *directory*, as the pod mounts them; return the configuration's path."""
    token = directory / "token"
    token.write_text(SUBJECT_TOKEN, encoding="utf-8")
    path = directory / "credential-configuration.json"
    path.write_text(
        json.dumps(credential_configuration(str(token))), encoding="utf-8"
    )
    return str(path)

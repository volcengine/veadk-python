# Copyright (c) 2025 Beijing Volcano Engine Technology Co., Ltd. and/or its affiliates.
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""AgentCard JWS signing (A2A specification section 6.6).

The signer produces a detached JWS over the JCS-canonicalised AgentCard and
appends an ``AgentCardSignature``.  Verification is intentionally left to the
standard ``a2a.utils.signing.create_signature_verifier`` so clients can use any
JWKS-compatible key source.
"""

from __future__ import annotations

import base64
import json
from typing import Any

from a2a.types import AgentCard, AgentCardSignature
from a2a.utils.signing import create_agent_card_signer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from jwt import PyJWK

from veadk.a2a.config import A2ASigningConfig
from veadk.utils.logger import get_logger

logger = get_logger(__name__)


def _b64url_uint(value: int) -> str:
    """Encode an unsigned integer as unpadded base64url."""
    raw = value.to_bytes((value.bit_length() + 7) // 8, "big")
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def generate_es256_jwk(kid: str = "veadk-a2a-1") -> tuple[dict, dict]:
    """Generate an ES256 key pair as (private JWK, public JWK)."""
    private_key = ec.generate_private_key(ec.SECP256R1())
    public_numbers = private_key.public_key().public_numbers()
    private_numbers = private_key.private_numbers()
    public_jwk = {
        "kty": "EC",
        "crv": "P-256",
        "x": _b64url_uint(public_numbers.x),
        "y": _b64url_uint(public_numbers.y),
        "kid": kid,
        "alg": "ES256",
        "use": "sig",
    }
    private_jwk = {
        **public_jwk,
        "d": _b64url_uint(private_numbers.private_value),
    }
    return private_jwk, public_jwk


def public_jwk_from_der(der: bytes, kid: str, alg: str = "ES256") -> dict[str, Any]:
    """Convert a DER SubjectPublicKeyInfo blob to a public JWK.

    Volcano Engine KMS ``GetPublicKey`` returns DER SPKI.  EC and RSA keys are
    the two families KMS exposes for ``SIGN_VERIFY``.
    """
    key = serialization.load_der_public_key(der)
    if isinstance(key, ec.EllipticCurvePublicKey):
        numbers = key.public_numbers()
        curve = numbers.curve.name
        crv = {"secp256r1": "P-256", "secp384r1": "P-384"}.get(curve)
        if crv is None:
            raise ValueError(f"Unsupported EC curve: {curve}")
        return {
            "kty": "EC",
            "crv": crv,
            "x": _b64url_uint(numbers.x),
            "y": _b64url_uint(numbers.y),
            "kid": kid,
            "alg": alg,
            "use": "sig",
        }
    numbers = key.public_numbers()
    return {
        "kty": "RSA",
        "n": _b64url_uint(numbers.n),
        "e": _b64url_uint(numbers.e),
        "kid": kid,
        "alg": alg,
        "use": "sig",
    }


class LocalAgentCardSigner:
    """Signs an AgentCard with a local JWK or PEM key."""

    def __init__(self, config: A2ASigningConfig) -> None:
        if not config.private_key:
            raise ValueError("local signing requires A2ASigningConfig.private_key")
        material = config.private_key.strip()
        key: PyJWK | str
        if material.startswith("{"):
            key = PyJWK.from_dict(json.loads(material))
        else:
            key = material
        self._signer = create_agent_card_signer(
            signing_key=key,
            protected_header={
                "alg": config.alg,
                "kid": config.kid,
                **({"jku": config.jku} if config.jku else {}),
            },
        )

    def __call__(self, card: AgentCard) -> AgentCard:
        return self._signer(card)


class KmsAgentCardSigner:
    """Signs an AgentCard with a Volcano Engine KMS asymmetric key.

    The private key never leaves KMS: only the JWS signing input is sent to
    ``AsymmetricSign``.  Requires the KMS service to be activated for the
    account and a key with ``KeyUsage=SIGN_VERIFY``.
    """

    def __init__(self, config: A2ASigningConfig) -> None:
        if not config.kms_key_id:
            raise ValueError("kms signing requires A2ASigningConfig.kms_key_id")
        self._config = config
        self._api = self._build_api()

    def _build_api(self):
        import volcenginesdkcore
        import volcenginesdkkms

        cfg = volcenginesdkcore.Configuration()
        cfg.ak = self._config.access_key or ""
        cfg.sk = self._config.secret_key or ""
        cfg.session_token = self._config.session_token
        cfg.region = self._config.region
        cfg.host = "open.volcengineapi.com"
        return volcenginesdkkms.KMSApi(
            api_client=volcenginesdkcore.ApiClient(configuration=cfg)
        )

    def _sign(self, signing_input: bytes) -> str:
        import base64 as b64

        from volcenginesdkkms.models.asymmetric_sign_request import (
            AsymmetricSignRequest,
        )

        response = self._api.asymmetric_sign(
            AsymmetricSignRequest(
                key_id=self._config.kms_key_id,
                algorithm=self._config.kms_algorithm,
                message=b64.b64encode(signing_input).decode("ascii"),
                message_type="RAW",
            )
        )
        signature = base64.b64decode(response.signature or "")
        if self._config.kms_algorithm.upper().startswith("ECDSA"):
            # KMS returns an ASN.1 DER ``SEQUENCE(r, s)``.  JWS ES256 expects
            # the fixed-width ``r || s`` concatenation, so convert it.
            from cryptography.hazmat.primitives.asymmetric.utils import (
                decode_dss_signature,
            )

            r, s = decode_dss_signature(signature)
            signature = r.to_bytes(32, "big") + s.to_bytes(32, "big")
        return base64.urlsafe_b64encode(signature).rstrip(b"=").decode("ascii")

    def __call__(self, card: AgentCard) -> AgentCard:
        from a2a.utils.signing import _canonicalize_agent_card

        payload = _canonicalize_agent_card(card).encode("utf-8")
        protected_header = {
            "alg": self._config.alg,
            "kid": self._config.kid,
            **({"jku": self._config.jku} if self._config.jku else {}),
        }
        protected = (
            base64.urlsafe_b64encode(
                json.dumps(protected_header, separators=(",", ":")).encode()
            )
            .rstrip(b"=")
            .decode("ascii")
        )
        encoded_payload = base64.urlsafe_b64encode(payload).rstrip(b"=").decode("ascii")
        signature = self._sign(f"{protected}.{encoded_payload}".encode())
        card.signatures.append(
            AgentCardSignature(
                protected=protected,
                signature=signature,
            )
        )
        return card


def build_agent_card_signer(config: A2ASigningConfig | None):
    """Build a signer from config, or ``None`` when signing is disabled."""
    if config is None:
        return None
    if config.provider == "kms":
        return KmsAgentCardSigner(config)
    return LocalAgentCardSigner(config)


def jwks_document(keys: list[dict[str, Any]]) -> dict[str, Any]:
    """Build a JWKS document from public JWKs."""
    return {"keys": keys}


def publish_jwks_to_tos(
    jwks: dict[str, Any],
    bucket: str,
    object_key: str,
    *,
    region: str = "cn-beijing",
) -> str:
    """Publish a JWKS document to TOS and return its public URL.

    The bucket must already exist and allow public reads.  This helper is
    intentionally blocking; call it from a startup hook, not a request path.
    """
    from veadk.integrations.ve_tos.ve_tos import VeTOS

    client = VeTOS(region=region, bucket_name=bucket)
    try:
        client.create_bucket(bucket)
        client.upload_bytes(
            data=json.dumps(jwks, separators=(",", ":")).encode("utf-8"),
            bucket_name=bucket,
            object_key=object_key,
        )
        # JWKS must be readable without credentials so verifiers can fetch it.
        # ``VeTOS`` does not expose object ACLs, so call the underlying client.
        import tos

        client._client.put_object_acl(  # noqa: SLF001
            bucket=bucket,
            key=object_key,
            acl=tos.ACLType.ACL_Public_Read,
        )
    finally:
        client.close()
    return f"https://{bucket}.tos-{region}.volces.com/{object_key.lstrip('/')}"

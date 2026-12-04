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

"""Declarative configuration for the VeADK A2A server.

Every knob is opt-in and has a backward-compatible default, so existing
``VeA2AServer`` / ``init_app`` callers keep their current behaviour.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from a2a.types import (
    APIKeySecurityScheme,
    AuthorizationCodeOAuthFlow,
    HTTPAuthSecurityScheme,
    MutualTlsSecurityScheme,
    OAuth2SecurityScheme,
    OAuthFlows,
    OpenIdConnectSecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
)

_API_KEY = "apiKey"
_HTTP = "http"
_OAUTH2 = "oauth2"
_OIDC = "openIdConnect"
_MTLS = "mutualTLS"


@dataclass(frozen=True)
class A2ASecurityScheme:
    """One AgentCard ``securitySchemes`` entry.

    ``type`` selects the A2A security-scheme flavour and the remaining fields
    are only meaningful for that flavour:

    * ``apiKey``: ``name``, ``location`` (``header``/``query``/``cookie``)
    * ``http``: ``scheme``, ``bearer_format``
    * ``oauth2``: ``authorization_url``, ``token_url``, ``refresh_url``,
      ``scopes``, ``pkce_required``, ``oauth2_metadata_url``
    * ``openIdConnect``: ``open_id_connect_url``
    * ``mutualTLS``: description only
    """

    scheme_id: str
    type: str
    description: str = ""
    name: str = ""
    location: str = ""
    scheme: str = ""
    bearer_format: str = ""
    authorization_url: str = ""
    token_url: str = ""
    refresh_url: str = ""
    open_id_connect_url: str = ""
    oauth2_metadata_url: str = ""
    scopes: dict[str, str] = field(default_factory=dict)
    pkce_required: bool = True

    def __post_init__(self) -> None:
        if self.type not in {_API_KEY, _HTTP, _OAUTH2, _OIDC, _MTLS}:
            raise ValueError(f"Unsupported A2A security scheme type: {self.type!r}")

    def to_proto(self) -> SecurityScheme:
        """Convert the declarative scheme to the AgentCard protobuf type."""
        if self.type == _API_KEY:
            return SecurityScheme(
                api_key_security_scheme=APIKeySecurityScheme(
                    description=self.description,
                    location=self.location,
                    name=self.name,
                )
            )
        if self.type == _HTTP:
            return SecurityScheme(
                http_auth_security_scheme=HTTPAuthSecurityScheme(
                    description=self.description,
                    scheme=self.scheme,
                    bearer_format=self.bearer_format,
                )
            )
        if self.type == _OAUTH2:
            return SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    description=self.description,
                    oauth2_metadata_url=self.oauth2_metadata_url,
                    flows=OAuthFlows(
                        authorization_code=AuthorizationCodeOAuthFlow(
                            authorization_url=self.authorization_url,
                            token_url=self.token_url,
                            refresh_url=self.refresh_url,
                            scopes=self.scopes,
                            pkce_required=self.pkce_required,
                        )
                    ),
                )
            )
        if self.type == _OIDC:
            return SecurityScheme(
                open_id_connect_security_scheme=OpenIdConnectSecurityScheme(
                    description=self.description,
                    open_id_connect_url=self.open_id_connect_url,
                )
            )
        return SecurityScheme(
            mtls_security_scheme=MutualTlsSecurityScheme(description=self.description)
        )


@dataclass(frozen=True)
class A2ASigningConfig:
    """AgentCard JWS signing configuration.

    ``provider="local"`` signs with a local key (PEM/JWK). ``provider="kms"``
    signs with Volcano Engine KMS asymmetric keys; the private key never
    leaves KMS. ``jku`` is published in the protected header so verifiers can
    fetch the JWKS.
    """

    provider: str = "local"
    kid: str = "veadk-a2a-1"
    alg: str = "ES256"
    jku: str = ""
    private_key: str = ""
    # KMS
    kms_key_id: str = ""
    kms_keyring_name: str = ""
    kms_algorithm: str = "ECDSA_SHA_256"
    region: str = "cn-beijing"
    access_key: str = ""
    secret_key: str = ""
    session_token: str = ""
    # JWKS publishing
    jwks_bucket: str = ""
    jwks_object_key: str = ".well-known/jwks.json"

    def __post_init__(self) -> None:
        if self.provider not in {"local", "kms"}:
            raise ValueError(f"Unsupported A2A signing provider: {self.provider!r}")


@dataclass
class A2AServerConfig:
    """Configuration for the veadk A2A server.

    ``compat_v0_3`` keeps the legacy JSON-RPC methods and the historical
    ``/.well-known/agent.json`` card path enabled.  ``docs_enabled`` registers
    the A2A routes through ``add_a2a_routes_to_fastapi`` so they appear in the
    generated OpenAPI schema.

    The remaining fields are opt-in capabilities from A2A 1.0/1.4:

    * ``rest_enabled`` / ``rest_path_prefix`` mount the HTTP+JSON transport.
    * ``otel_enabled`` registers the SDK OpenTelemetry plugin.
    * ``validate_input_modes`` / ``validate_required_extensions`` turn on the
      server-side policy checks.
    * ``extensions`` declares (and, with validation on, requires) extensions.
    * ``extended_card_skills`` builds the authenticated extended card.
    * ``card_version`` overrides the AgentCard version; use a valid semver
      (for example ``1.0.0``) when the package version is a local/dev build,
      because AgentKit A2A Center rejects non-semver card versions.
    * ``signing`` signs the AgentCard (local key or KMS).
    * ``security_schemes`` / ``security_requirements`` declare auth metadata.
    * ``oidc_*`` / ``require_auth`` enforce bearer-token authentication.
    * ``database_url`` enables multi-replica cluster mode.
    * ``push_*`` enables push notifications.
    * ``tenant_header`` is the fallback tenant carrier for transports that do
      not set ``ServerCallContext.tenant``.
    """

    compat_v0_3: bool = True
    docs_enabled: bool = False
    # AgentCard version override (must be a valid semantic version)
    card_version: str | None = None
    # HTTP+JSON transport
    rest_enabled: bool = False
    rest_path_prefix: str = "/v1"
    # observability
    otel_enabled: bool = False
    # request validation
    validate_input_modes: bool = False
    validate_required_extensions: bool = False
    extensions: tuple[str, ...] = ()
    # extended card
    extended_card_skills: tuple[Any, ...] = ()
    # card signing
    signing: A2ASigningConfig | None = None
    # security metadata
    security_schemes: tuple[A2ASecurityScheme, ...] = ()
    security_requirements: tuple[dict[str, tuple[str, ...]], ...] = ()
    # authentication
    oidc_issuer: str | None = None
    oidc_jwks_uri: str | None = None
    oidc_audience: str | None = None
    require_auth: bool = False
    # cluster mode
    database_url: str | None = None
    # push notifications
    push_webhook_url: str | None = None
    push_encryption_key: str | None = None
    push_allow_private_url: bool = False
    # tenant routing
    tenant_header: str = "x-a2a-tenant"

    @property
    def push_enabled(self) -> bool:
        return bool(self.push_webhook_url)


def security_requirements_to_proto(
    requirements: tuple[dict[str, tuple[str, ...]], ...],
) -> list[SecurityRequirement]:
    """Convert declarative security requirements to protobuf."""
    return [
        SecurityRequirement(
            schemes={
                scheme_id: StringList(list=list(scopes))
                for scheme_id, scopes in requirement.items()
            }
        )
        for requirement in requirements
    ]

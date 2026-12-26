"""Typed configuration via pydantic-settings for the ABConnect SDK."""

from __future__ import annotations

import os
from typing import ClassVar, Literal, Optional

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from ab.exceptions import ConfigurationError


class ABConnectSettings(BaseSettings):
    """SDK configuration loaded from environment variables or .env files.

    Environment variable prefix: ``ABCONNECT_``

    Example ``.env.staging``::

        ABCONNECT_USERNAME=user@example.com
        ABCONNECT_PASSWORD=secret
        ABCONNECT_CLIENT_ID=my-client-id
        ABCONNECT_CLIENT_SECRET=my-client-secret
        ABCONNECT_ENVIRONMENT=staging
    """

    model_config = SettingsConfigDict(
        env_prefix="ABCONNECT_",
        env_file=None,  # set dynamically
        env_file_encoding="utf-8",
        extra="ignore",
    )

    username: str = Field(default="", description="ABConnect username")
    password: str = Field(default="", description="ABConnect password")
    client_id: str = Field(default="", description="OAuth2 client ID")
    client_secret: str = Field(default="", description="OAuth2 client secret")
    require_credentials: bool = Field(
        default=True,
        exclude=True,
        description="Require username/password at settings load time",
    )
    environment: Literal["staging", "production"] = Field(
        default="production", description="Target environment"
    )
    access_key: Optional[str] = Field(default=None, description="ABC API access key")
    partner_id: Optional[int] = Field(
        default=None,
        description=(
            "Partner this client acts for on Catalog API calls that need one. Required for a "
            "corporate login, whose token carries no partner; optional for a partner login, "
            "whose token names it (see ABConnectAPI.resolve_partner_id)."
        ),
    )
    scopes: Optional[str] = Field(
        default=None,
        description=(
            "Space-separated OAuth scopes to request. When unset, defaults to "
            "the environment's scope set (see the `oauth_scopes` property). "
            "Override when your client is provisioned differently."
        ),
    )
    timeout: int = Field(default=30, description="HTTP request timeout in seconds")
    max_attempts: int = Field(default=3, ge=1, description="Max total attempts per request (1 initial + retries)")
    pool_connections: int = Field(default=16, ge=1, description="Cached origin pools per HTTP adapter")
    pool_maxsize: int = Field(default=32, ge=1, description="Reusable connections per origin")
    retry_non_idempotent: bool = Field(default=False, description="Allow retries of potentially unsafe requests")

    @model_validator(mode="after")
    def _validate_required(self) -> "ABConnectSettings":
        missing = []
        if self.require_credentials:
            if not self.username:
                missing.append("ABCONNECT_USERNAME")
            if not self.password:
                missing.append("ABCONNECT_PASSWORD")
        if not self.client_id:
            missing.append("ABCONNECT_CLIENT_ID")
        if not self.client_secret:
            missing.append("ABCONNECT_CLIENT_SECRET")
        if missing:
            raise ConfigurationError(
                f"Missing required configuration: {', '.join(missing)}. "
                "Set them as environment variables or in your .env file."
            )
        return self

    #: Scopes requested when :attr:`scopes` is not set. ``catalog`` exists on the
    #: staging IdentityServer only -- production answers ``invalid_scope`` for it,
    #: and one bad scope fails the whole grant, so the default is per-environment
    #: rather than a single list. Verified against both servers on 2026-08-23.
    #: Move ``catalog`` into the production tuple once that server offers it.
    _DEFAULT_SCOPES: ClassVar[dict[str, tuple[str, ...]]] = {
        "staging": ("roles", "portalApi", "customerPortalApi", "catalog", "offline_access"),
        "production": ("roles", "portalApi", "customerPortalApi", "offline_access"),
    }

    @property
    def oauth_scopes(self) -> str:
        """Space-separated scopes to request from the token endpoint.

        ``offline_access`` is what makes the server issue a refresh token, which
        the SDK relies on to avoid a password grant per session; it stays in
        every default. A custom :attr:`scopes` value is passed through verbatim,
        so an override that drops it also drops refresh-token support.
        """
        if self.scopes is not None:
            return self.scopes
        return " ".join(self._DEFAULT_SCOPES[self.environment])

    @property
    def identity_url(self) -> str:
        if self.environment == "staging":
            return "https://login.staging.abconnect.co/connect/token"
        return "https://login.abconnect.co/connect/token"

    @property
    def acportal_base_url(self) -> str:
        if self.environment == "staging":
            return "https://portal.staging.abconnect.co/api/api"
        return "https://portal.abconnect.co/api/api"

    @property
    def catalog_base_url(self) -> str:
        if self.environment == "staging":
            return "https://catalog-api.staging.abconnect.co/api"
        return "https://catalog-api.abconnect.co/api"

    @property
    def abc_base_url(self) -> str:
        if self.environment == "staging":
            return "https://api.staging.abconnect.co/api"
        return "https://api.abconnect.co/api"


class ExplicitABConnectSettings(ABConnectSettings):
    """Settings taken only from the values passed in.

    Nothing is read from process environment variables or ``.env`` files, so
    two clients in one process can hold different logins, clients or
    environments without touching ``os.environ``. Build one with
    :meth:`ABConnectSettings.explicit`.
    """

    @classmethod
    def settings_customise_sources(cls, settings_cls, init_settings, **other_sources):
        return (init_settings,)


def _explicit(cls, *, environment: Literal["staging", "production"], **values) -> ABConnectSettings:
    """Build settings from explicit values only; see :class:`ExplicitABConnectSettings`.

    ``environment`` is required: an omitted environment would silently mean
    production. Pass ``require_credentials=False`` when the client will be
    given a token (``token_storage=`` or ``request=``) instead of logging in.
    """
    return ExplicitABConnectSettings(environment=environment, **values)


ABConnectSettings.explicit = classmethod(_explicit)  # type: ignore[attr-defined]


def load_settings(
    *,
    env: str | None = None,
    env_file: str | None = None,
    require_credentials: bool = True,
) -> ABConnectSettings:
    """Create an :class:`ABConnectSettings` for the given environment.

    Args:
        env: ``"staging"`` or ``"production"``.  When provided the
            corresponding ``.env.{env}`` file is loaded automatically.
        env_file: Explicit credential-file path, overriding automatic file lookup.
            An explicit *env* still selects the server environment.

    Returns:
        Validated settings instance.
    """
    kwargs: dict = {}

    if env_file:
        if os.path.isfile(env_file):
            kwargs["_env_file"] = env_file
    elif env is None:
        if os.path.isfile(".env"):
            kwargs["_env_file"] = ".env"
    else:
        env_specific_file = f".env.{env}"
        if os.path.isfile(env_specific_file):
            kwargs["_env_file"] = env_specific_file
        elif os.path.isfile(".env"):
            kwargs["_env_file"] = ".env"

    if env is not None:
        kwargs["environment"] = env

    kwargs["require_credentials"] = require_credentials
    return ABConnectSettings(**kwargs)

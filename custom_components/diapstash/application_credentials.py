"""Application credentials for DiapStash (OAuth2 server endpoints, DPoP)."""
from homeassistant.components.application_credentials import (
    AuthorizationServer,
    ClientCredential,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.config_entry_oauth2_flow import AbstractOAuth2Implementation

from .const import OAUTH_AUTHORIZATION_URL, OAUTH_TOKEN_URL
from .dpop import DiapStashAuthImplementation


async def async_get_authorization_server(hass: HomeAssistant) -> AuthorizationServer:
    """Return the DiapStash OIDC authorization server URLs."""
    return AuthorizationServer(
        authorize_url=OAUTH_AUTHORIZATION_URL,
        token_url=OAUTH_TOKEN_URL,
    )


async def async_get_auth_implementation(
    hass: HomeAssistant, auth_domain: str, credential: ClientCredential
) -> AbstractOAuth2Implementation:
    """Return the OAuth implementation that binds tokens with DPoP."""
    return DiapStashAuthImplementation(
        hass, auth_domain, credential, await async_get_authorization_server(hass)
    )

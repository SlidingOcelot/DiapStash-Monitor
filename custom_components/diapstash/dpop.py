"""DPoP (RFC 9449) sender-constrained tokens for DiapStash.

With DPoP, DiapStash binds the tokens to a key pair held by Home Assistant and
extends the user's authorization on every refresh-token rotation (up to about a
year from sign-in), instead of ending it at a fixed time. That is what keeps the
integration from asking to re-authorize every few days or weeks.

The private key is stored as a JWK inside the token dict ("dpop_jwk"), so it is
saved with the token in the config entry and handed back on every refresh. If it
were lost, the bound refresh token would become useless and HA would ask to
re-authorize.
"""
from __future__ import annotations

import base64
import hashlib
import json
import logging
import time
import uuid
from typing import Any, cast

from aiohttp import ClientError, ClientResponseError
from cryptography.hazmat.primitives.asymmetric import ec
import jwt
from jwt.algorithms import ECAlgorithm

from homeassistant.components.application_credentials import (
    AuthImplementation,
    AuthorizationServer,
    ClientCredential,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

# Key of the private JWK inside the token dict.
DPOP_KEY = "dpop_jwk"
_ALGORITHM = "ES256"  # listed in DiapStash's dpop_signing_alg_values_supported


def generate_jwk() -> dict[str, Any]:
    """Create a new P-256 key pair and return its private JWK."""
    key = ec.generate_private_key(ec.SECP256R1())
    return cast(dict[str, Any], json.loads(ECAlgorithm.to_jwk(key)))


def _b64url_sha256(value: str) -> str:
    digest = hashlib.sha256(value.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def make_proof(
    jwk: dict[str, Any],
    method: str,
    url: str,
    access_token: str | None = None,
    nonce: str | None = None,
) -> str:
    """Return a DPoP proof JWT for one HTTP request.

    htu is the request URL without query and fragment. For API calls the proof
    also carries ath, the hash of the access token it accompanies.
    """
    private_key = ECAlgorithm.from_jwk(json.dumps(jwk))
    public_jwk = json.loads(ECAlgorithm.to_jwk(private_key.public_key()))
    public_jwk = {k: public_jwk[k] for k in ("kty", "crv", "x", "y")}
    claims: dict[str, Any] = {
        "jti": uuid.uuid4().hex,
        "htm": method.upper(),
        "htu": url.split("?", 1)[0].split("#", 1)[0],
        "iat": int(time.time()),
    }
    if nonce:
        claims["nonce"] = nonce
    if access_token:
        claims["ath"] = _b64url_sha256(access_token)
    return jwt.encode(
        claims, private_key, algorithm=_ALGORITHM, headers={"typ": "dpop+jwt", "jwk": public_jwk}
    )


def is_dpop_token(token: dict[str, Any]) -> bool:
    """True when the access token is DPoP-bound and must be sent with proofs."""
    return bool(token.get(DPOP_KEY)) and str(token.get("token_type", "")).lower() == "dpop"


class DiapStashAuthImplementation(AuthImplementation):
    """Application-credentials OAuth implementation that adds DPoP proofs.

    Every token request (code exchange and refresh) carries a proof signed with
    the entry's key. A token from before DPoP support has no key yet: its next
    refresh creates one and tries to bind; if DiapStash refuses, the refresh is
    repeated without DPoP and binding happens at the next sign-in instead.
    """

    def __init__(
        self,
        hass: HomeAssistant,
        auth_domain: str,
        credential: ClientCredential,
        authorization_server: AuthorizationServer,
    ) -> None:
        super().__init__(hass, auth_domain, credential, authorization_server)
        self._nonce: str | None = None

    async def async_resolve_external_data(self, external_data: Any) -> dict:
        """Exchange the authorization code for DPoP-bound tokens."""
        jwk = generate_jwk()
        token = await self._dpop_token_request(
            {
                "grant_type": "authorization_code",
                "code": external_data["code"],
                "redirect_uri": external_data["state"]["redirect_uri"],
                **self.extra_token_resolve_data,
            },
            jwk,
        )
        return {**token, DPOP_KEY: jwk}

    async def _async_refresh_token(self, token: dict) -> dict:
        """Refresh the tokens, binding a pre-DPoP token on the way if possible."""
        request = {"grant_type": "refresh_token", "refresh_token": token["refresh_token"]}
        jwk = token.get(DPOP_KEY)
        if jwk:
            return {**token, **await self._dpop_token_request(request, jwk)}

        jwk = generate_jwk()
        try:
            new_token = await self._dpop_token_request(dict(request), jwk)
        except ClientResponseError as err:
            if err.status not in (400, 401):
                raise
            _LOGGER.info(
                "DiapStash did not accept DPoP for the existing token (HTTP %s); "
                "it will be used from the next sign-in",
                err.status,
            )
            return {**token, **await self._token_request(dict(request))}
        return {**token, **new_token, DPOP_KEY: jwk}

    async def _dpop_token_request(self, data: dict, jwk: dict[str, Any]) -> dict:
        """POST to the token endpoint with a DPoP proof.

        If the server asks for a nonce (error use_dpop_nonce with a DPoP-Nonce
        header), the request is repeated once with that nonce. The last nonce is
        remembered for the next request.
        """
        session = async_get_clientsession(self.hass)
        data["client_id"] = self.client_id
        if self.client_secret:
            data["client_secret"] = self.client_secret

        for attempt in range(2):
            headers = {"DPoP": make_proof(jwk, "POST", self.token_url, nonce=self._nonce)}
            resp = await session.post(self.token_url, data=data, headers=headers)
            nonce = resp.headers.get("DPoP-Nonce")
            if nonce:
                self._nonce = nonce
            if resp.status < 400:
                return cast(dict, await resp.json())
            try:
                error = await resp.json(content_type=None)
            except (ClientError, ValueError):
                error = {}
            if not isinstance(error, dict):
                error = {}
            if attempt == 0 and nonce and error.get("error") == "use_dpop_nonce":
                continue
            _LOGGER.error(
                "Token request for %s failed (%s): %s",
                self.domain,
                error.get("error", "unknown"),
                error.get("error_description", "unknown error"),
            )
            resp.raise_for_status()
        raise ClientResponseError(resp.request_info, resp.history, status=resp.status)

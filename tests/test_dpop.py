"""Tests for DPoP-bound tokens."""
from __future__ import annotations

import base64
import hashlib
import json
import time
from unittest.mock import patch

from aiohttp import ClientResponseError
import jwt
from jwt.algorithms import ECAlgorithm
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.test_util.aiohttp import (
    AiohttpClientMocker,
    AiohttpClientMockResponse,
)

from homeassistant.components.application_credentials import (
    AuthorizationServer,
    ClientCredential,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import config_entry_oauth2_flow

from custom_components.diapstash.const import DOMAIN, OAUTH_AUTHORIZATION_URL, OAUTH_TOKEN_URL
from custom_components.diapstash.dpop import (
    DPOP_KEY,
    DiapStashAuthImplementation,
    generate_jwk,
    make_proof,
)

from .conftest import CLIENT_ID, LATEST_CHANGE_URL, mock_api


def _decode(proof: str) -> tuple[dict, dict]:
    """Verify a proof with the public key it carries; return (header, claims)."""
    header = jwt.get_unverified_header(proof)
    assert header["typ"] == "dpop+jwt" and header["alg"] == "ES256"
    assert "d" not in header["jwk"]  # never the private key
    key = ECAlgorithm.from_jwk(json.dumps(header["jwk"]))
    return header, jwt.decode(proof, key, algorithms=["ES256"])


def _ath(token: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(token.encode()).digest()).rstrip(b"=").decode()


def _register_dpop_implementation(hass: HomeAssistant) -> None:
    config_entry_oauth2_flow.async_register_implementation(
        hass,
        DOMAIN,
        DiapStashAuthImplementation(
            hass,
            DOMAIN,
            ClientCredential(CLIENT_ID, "secret"),
            AuthorizationServer(OAUTH_AUTHORIZATION_URL, OAUTH_TOKEN_URL),
        ),
    )


def _set_token(hass: HomeAssistant, entry: MockConfigEntry, **token) -> None:
    base = {
        "access_token": "access",
        "refresh_token": "refresh",
        "token_type": "Bearer",
        "expires_in": 3600,
        "expires_at": time.time() + 3600,
    }
    hass.config_entries.async_update_entry(entry, data={**entry.data, "token": {**base, **token}})


def _api_headers(aioclient_mock: AiohttpClientMocker) -> dict:
    return next(h for _m, url, _d, h in aioclient_mock.mock_calls if str(url).startswith(LATEST_CHANGE_URL))


def _token_calls(aioclient_mock: AiohttpClientMocker) -> list:
    return [(d, h) for m, url, d, h in aioclient_mock.mock_calls if str(url) == OAUTH_TOKEN_URL]


async def test_proof_claims() -> None:
    """A proof is signed with the key and carries htm, htu, ath and nonce."""
    jwk = generate_jwk()
    proof = make_proof(jwk, "get", "https://api.example/x?y=1#z", access_token="tok", nonce="n1")
    header, claims = _decode(proof)
    assert header["jwk"]["x"] == jwk["x"]
    assert claims["htm"] == "GET"
    assert claims["htu"] == "https://api.example/x"
    assert claims["ath"] == _ath("tok")
    assert claims["nonce"] == "n1"
    assert abs(claims["iat"] - time.time()) < 5
    assert make_proof(jwk, "GET", "https://a") != make_proof(jwk, "GET", "https://a")  # new jti


async def test_api_calls_use_dpop(
    hass: HomeAssistant, config_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """A DPoP-bound token is sent with the DPoP scheme and a proof per request."""
    jwk = generate_jwk()
    _set_token(hass, config_entry, token_type="DPoP", **{DPOP_KEY: jwk})
    mock_api(aioclient_mock, None, [])
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    headers = _api_headers(aioclient_mock)
    assert headers["Authorization"] == "DPoP access"
    header, claims = _decode(headers["DPoP"])
    assert header["jwk"]["x"] == jwk["x"]
    assert claims["htm"] == "GET" and claims["htu"] == LATEST_CHANGE_URL
    assert claims["ath"] == _ath("access")
    quota = hass.states.get("sensor.diapstash_api_requests_remaining")
    assert quota.attributes["auth"] == "DPoP"


async def test_bearer_token_unchanged(
    hass: HomeAssistant, config_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """A plain token keeps using the Bearer scheme without a proof."""
    mock_api(aioclient_mock, None, [])
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    headers = _api_headers(aioclient_mock)
    assert headers["Authorization"] == "Bearer access"
    assert "DPoP" not in headers
    quota = hass.states.get("sensor.diapstash_api_requests_remaining")
    assert quota.attributes["auth"] == "Bearer"


async def test_refresh_binds_existing_token(
    hass: HomeAssistant, config_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """The first refresh of a pre-DPoP token creates a key and binds the new token."""
    _register_dpop_implementation(hass)
    _set_token(hass, config_entry, expires_at=time.time() - 10)  # expired: refresh now
    mock_api(aioclient_mock, None, [])  # first: it clears all mocks
    aioclient_mock.post(
        OAUTH_TOKEN_URL,
        json={"access_token": "bound", "refresh_token": "r2", "token_type": "DPoP", "expires_in": 3600},
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    token = config_entry.data["token"]
    assert token["token_type"] == "DPoP" and token["refresh_token"] == "r2"
    jwk = token[DPOP_KEY]
    data, headers = _token_calls(aioclient_mock)[0]
    assert data["grant_type"] == "refresh_token" and data["refresh_token"] == "refresh"
    header, claims = _decode(headers["DPoP"])
    assert header["jwk"]["x"] == jwk["x"]
    assert claims["htm"] == "POST" and claims["htu"] == OAUTH_TOKEN_URL and "ath" not in claims

    api = _api_headers(aioclient_mock)
    assert api["Authorization"] == "DPoP bound"
    assert _decode(api["DPoP"])[1]["ath"] == _ath("bound")


async def test_refresh_keeps_key(
    hass: HomeAssistant, config_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """Later refreshes sign with the stored key and keep it in the token."""
    _register_dpop_implementation(hass)
    jwk = generate_jwk()
    _set_token(hass, config_entry, token_type="DPoP", expires_at=time.time() - 10, **{DPOP_KEY: jwk})
    mock_api(aioclient_mock, None, [])  # first: it clears all mocks
    aioclient_mock.post(
        OAUTH_TOKEN_URL, json={"access_token": "a2", "token_type": "DPoP", "expires_in": 3600}
    )
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    token = config_entry.data["token"]
    assert token[DPOP_KEY] == jwk and token["refresh_token"] == "refresh"  # not rotated yet
    _data, headers = _token_calls(aioclient_mock)[0]
    assert _decode(headers["DPoP"])[0]["jwk"]["x"] == jwk["x"]


async def test_refresh_falls_back_without_dpop(
    hass: HomeAssistant, config_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """If DiapStash refuses to bind the old token, refresh without DPoP."""
    _register_dpop_implementation(hass)
    _set_token(hass, config_entry, expires_at=time.time() - 10)
    mock_api(aioclient_mock, None, [])  # first: it clears all mocks
    aioclient_mock.post(
        OAUTH_TOKEN_URL, json={"access_token": "plain", "token_type": "Bearer", "expires_in": 3600}
    )

    async def refuse(self, data, jwk):
        raise ClientResponseError(None, (), status=400)

    with patch.object(DiapStashAuthImplementation, "_dpop_token_request", refuse):
        assert await hass.config_entries.async_setup(config_entry.entry_id)
        await hass.async_block_till_done()

    token = config_entry.data["token"]
    assert DPOP_KEY not in token and token["access_token"] == "plain"
    assert _api_headers(aioclient_mock)["Authorization"] == "Bearer plain"


async def test_token_request_retries_with_nonce(
    hass: HomeAssistant, config_entry: MockConfigEntry, aioclient_mock: AiohttpClientMocker
) -> None:
    """A use_dpop_nonce answer is retried once with the server's nonce."""
    _register_dpop_implementation(hass)
    _set_token(hass, config_entry, expires_at=time.time() - 10)
    calls = 0

    async def token_endpoint(method, url, data):
        nonlocal calls
        calls += 1
        if calls == 1:
            return AiohttpClientMockResponse(
                method, url, status=400, json={"error": "use_dpop_nonce"}, headers={"DPoP-Nonce": "n1"}
            )
        return AiohttpClientMockResponse(
            method, url, json={"access_token": "bound", "token_type": "DPoP", "expires_in": 3600}
        )

    mock_api(aioclient_mock, None, [])  # first: it clears all mocks
    aioclient_mock.post(OAUTH_TOKEN_URL, side_effect=token_endpoint)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()

    first, second = _token_calls(aioclient_mock)
    assert "nonce" not in _decode(first[1]["DPoP"])[1]
    assert _decode(second[1]["DPoP"])[1]["nonce"] == "n1"
    assert config_entry.data["token"]["token_type"] == "DPoP"

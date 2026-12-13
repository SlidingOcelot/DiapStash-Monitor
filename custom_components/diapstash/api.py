"""DiapStash API client."""
from __future__ import annotations

import logging
from typing import Any

import aiohttp

from homeassistant.helpers import config_entry_oauth2_flow
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import ACCIDENT_FETCH_SIZE, API_BASE_URL
from .dpop import is_dpop_token, make_proof

_LOGGER = logging.getLogger(__name__)

# Log a warning when fewer than this many requests remain in the current quota window.
# Gives the user a heads-up before hitting HTTP 429 and triggering backoff.
_RATELIMIT_WARN_THRESHOLD = 10


def _parse_ratelimit_header(value: str) -> dict[str, int]:
    """Parse an IETF RateLimit / RateLimit-Policy header (ratelimit-headers draft 8).

    The server sends e.g. 'RateLimit: "per-user-120"; r=118; t=3540' and
    'RateLimit-Policy: "per-user-120"; q=120; w=3600'. The first token is the quoted
    policy name and is skipped. The DiapStash docs call the reset key 'w' while the
    server (express-rate-limit, draft-8) sends 't', so callers accept both.
    """
    result: dict[str, int] = {}
    for part in value.split(";")[1:]:  # skip the quoted name token
        part = part.strip()
        if "=" in part:
            key, _, raw = part.partition("=")
            try:
                result[key.strip()] = int(raw.strip())
            except ValueError:
                pass
    return result


class DiapStashRateLimitError(Exception):
    """Raised on HTTP 429; carries the raw RateLimit header for backoff calculation."""

    def __init__(self, ratelimit_header: str) -> None:
        self.ratelimit_header = ratelimit_header
        super().__init__("Rate limit exceeded")


class DiapStashApiClient:
    """Thin wrapper around the DiapStash REST API.

    Tokens come from the HA OAuth2 session, which refreshes them when needed;
    requests carry a DPoP proof when the token is DPoP-bound. The DS-API-CLIENT-ID
    header is required by the DiapStash API on every request alongside the Bearer
    token — it identifies which registered OAuth client is making the call.
    """

    def __init__(
        self,
        oauth_session: config_entry_oauth2_flow.OAuth2Session,
        client_id: str,
    ) -> None:
        self._session = oauth_session
        self._client_id = client_id
        # Latest rate-limit state reported by the server:
        #   remaining — requests left in the current window
        #   reset     — seconds until the window resets
        #   limit     — requests allowed per window
        # Keys are absent until the server has reported them.
        self.ratelimit: dict[str, int] = {}

    def _record_ratelimit(self, headers: Any) -> None:
        rl_header = headers.get("RateLimit")
        if rl_header:
            rl = _parse_ratelimit_header(rl_header)
            if "r" in rl:
                self.ratelimit["remaining"] = rl["r"]
            reset_in = rl.get("t", rl.get("w"))
            if reset_in is not None:
                self.ratelimit["reset"] = reset_in
        policy = headers.get("RateLimit-Policy")
        if policy:
            limit = _parse_ratelimit_header(policy).get("q")
            if limit is not None:
                self.ratelimit["limit"] = limit

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Perform an authenticated GET and return the parsed JSON body.

        Rate-limit handling:
          - HTTP 429 raises DiapStashRateLimitError with the raw RateLimit header so
            the coordinator can calculate the exact backoff duration.
          - Other non-2xx responses raise via raise_for_status() and propagate up.
          - The remaining quota is recorded on every response so the coordinator can
            stretch the poll interval before the quota runs out.
        """
        # Refresh the token first if needed, then authenticate with DPoP (token
        # bound to our key: "DPoP" scheme plus a proof per request) or Bearer.
        await self._session.async_ensure_token_valid()
        token = self._session.token
        url = f"{API_BASE_URL}{path}"
        headers = {"DS-API-CLIENT-ID": self._client_id}
        if is_dpop_token(token):
            headers["Authorization"] = f"DPoP {token['access_token']}"
            headers["DPoP"] = make_proof(
                token["dpop_jwk"], "GET", url, access_token=token["access_token"]
            )
        else:
            headers["Authorization"] = f"Bearer {token['access_token']}"
        resp = await async_get_clientsession(self._session.hass).get(
            url, params=params, headers=headers
        )
        self._record_ratelimit(resp.headers)

        # Check for rate-limit before raise_for_status so we can capture the header.
        if resp.status == 429:
            raise DiapStashRateLimitError(resp.headers.get("RateLimit", ""))
        resp.raise_for_status()

        remaining = self.ratelimit.get("remaining")
        if remaining is not None and remaining < _RATELIMIT_WARN_THRESHOLD:
            _LOGGER.warning(
                "DiapStash quota low: %d requests remaining (resets in %s s).",
                remaining,
                self.ratelimit.get("reset", "?"),
            )

        return await resp.json()

    async def get_latest_change(self) -> dict[str, Any] | None:
        """Return the user's ongoing or most recent change, or None if there is none.

        The change is active while its endTime is null. Each diaper in the response
        carries its type details (name, brand, primary image, variant) inline, so no
        separate type lookups are needed.
        """
        try:
            return await self._get("/api/v1/history/latest-change")
        except aiohttp.ClientResponseError as err:
            if err.status == 404:  # the user has no change recorded at all
                return None
            raise

    async def get_accidents(self, size: int = ACCIDENT_FETCH_SIZE) -> list[dict[str, Any]]:
        """Return the most recent accidents, newest first.

        The coordinator uses this one list for the current-change sensors, the
        outside-change sensor, the daily/weekly counts and the history attribute.
        """
        data = await self._get(
            "/api/v1/history/accidents",
            params={"size": size, "sort": "when,desc"},
        )
        return data.get("data", [])

    async def get_stats(self) -> dict[str, Any]:
        """Return lifetime totals: changes, diapers, time in diapers, per-period counts."""
        return await self._get("/api/v1/history/stats")

    async def get_streak(self, break_minutes: int) -> dict[str, Any]:
        """Return the most recent streak of completed changes.

        Changes belong to the same streak while the gap between one change's end and
        the next one's start is at most break_minutes (0-30).
        """
        return await self._get(
            "/api/v1/history/stats/streak", params={"break": break_minutes}
        )

    async def get_changes(self, since: str, size: int) -> list[dict[str, Any]]:
        """Return the changes started at or after `since` (ISO UTC), newest first.

        Like latest-change, every diaper carries its type details inline.
        """
        data = await self._get(
            "/api/v1/history/changes",
            params={"size": size, "sort": "startTime,desc", "startTime.gte": since},
        )
        return data.get("data", [])

    @property
    def uses_dpop(self) -> bool:
        """True when requests are authenticated with a DPoP-bound token."""
        return is_dpop_token(self._session.token)

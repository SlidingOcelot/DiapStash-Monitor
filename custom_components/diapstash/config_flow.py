"""Config flow for DiapStash — OAuth2 via Application Credentials."""
from __future__ import annotations

import logging
from typing import Any

import jwt
import voluptuous as vol

from homeassistant.config_entries import SOURCE_REAUTH, ConfigEntry, ConfigFlowResult, OptionsFlow
from homeassistant.core import callback
from homeassistant.helpers import config_entry_oauth2_flow, selector

from .const import (
    CONF_SCAN_INTERVAL,
    DEFAULT_SCAN_INTERVAL,
    DOMAIN,
    MAX_SCAN_INTERVAL,
    MIN_SCAN_INTERVAL,
    SCOPES,
)


class DiapStashOAuth2FlowHandler(
    config_entry_oauth2_flow.AbstractOAuth2FlowHandler,
    domain=DOMAIN,
):
    """Handle the OAuth2 config flow for DiapStash."""

    DOMAIN = DOMAIN

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> DiapStashOptionsFlow:
        """Return the options flow (update interval)."""
        return DiapStashOptionsFlow()

    @property
    def logger(self) -> logging.Logger:
        return logging.getLogger(__name__)

    @property
    def extra_authorize_data(self) -> dict[str, Any]:
        """Extra parameters appended to the authorisation URL.

        scope: Explicitly request the scopes defined in const.SCOPES. HA's
          application_credentials path does not automatically propagate scopes from
          the token URL registration, so they must be sent here.

        prompt=consent: Forces the DiapStash consent screen even when the user has
          previously authorised this client. Required to guarantee that the server
          issues a fresh refresh token alongside the access token. Without it,
          re-authorising an existing grant may skip the consent screen and return an
          access token only — leaving HA without a refresh token and causing auth
          failures after the access token expires (~1 hour).
        """
        return {"scope": " ".join(SCOPES), "prompt": "consent"}

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Called automatically by HA when ConfigEntryAuthFailed is raised.

        Shows a confirmation form first so the user understands what is happening
        before the OAuth browser window opens.
        """
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Confirm dialog - clicking Submit opens the DiapStash authorization page."""
        if user_input is None:
            return self.async_show_form(step_id="reauth_confirm")
        return await self.async_step_user()

    async def async_oauth_create_entry(self, data: dict[str, Any]) -> ConfigFlowResult:
        """Create the entry, or update the existing one when re-authenticating.

        The DiapStash account id (the token's subject) is the entry's unique id, so a
        re-auth with a different account is refused instead of silently switching to
        that account's data. Entries created before the id was recorded adopt it on
        their next re-auth.
        """
        account_id = _account_id(data.get("token", {}))
        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            if account_id and entry.unique_id and entry.unique_id != account_id:
                return self.async_abort(reason="wrong_account")
            return self.async_update_reload_and_abort(
                entry, data=data, unique_id=account_id or entry.unique_id
            )
        if account_id:
            await self.async_set_unique_id(account_id)
            self._abort_if_unique_id_configured()
        return self.async_create_entry(title="DiapStash", data=data)


def _account_id(token: dict[str, Any]) -> str | None:
    """Return the DiapStash account id ('sub') from the token response, if present.

    DiapStash grants openid implicitly, so the token response normally carries an ID
    token; a JWT access token would work as well. The token was just received from
    the token endpoint over TLS, so its signature is not re-verified here.
    """
    for key in ("id_token", "access_token"):
        value = token.get(key)
        if not isinstance(value, str) or value.count(".") != 2:
            continue
        try:
            sub = jwt.decode(value, options={"verify_signature": False}).get("sub")
        except jwt.PyJWTError:
            continue
        if sub:
            return str(sub)
    return None


class DiapStashOptionsFlow(OptionsFlow):
    """Options: how often to poll the DiapStash API.

    Each poll uses 2 of the 120 requests per hour the API allows. The minimum of
    MIN_SCAN_INTERVAL minutes keeps polling at no more than half of that budget; the
    coordinator additionally slows down on its own when the server reports a low
    remaining quota.
    """

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(
                data={CONF_SCAN_INTERVAL: int(user_input[CONF_SCAN_INTERVAL])}
            )

        current = self.config_entry.options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)
        schema = vol.Schema(
            {
                vol.Required(CONF_SCAN_INTERVAL, default=current): selector.NumberSelector(
                    selector.NumberSelectorConfig(
                        min=MIN_SCAN_INTERVAL,
                        max=MAX_SCAN_INTERVAL,
                        step=1,
                        mode=selector.NumberSelectorMode.BOX,
                        unit_of_measurement="min",
                    )
                )
            }
        )
        return self.async_show_form(step_id="init", data_schema=schema)

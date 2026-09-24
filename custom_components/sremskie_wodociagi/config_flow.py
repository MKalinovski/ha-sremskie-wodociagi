"""Config flow for the Śremskie Wodociągi eBOK integration."""
from __future__ import annotations

import logging
from typing import Any

import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_PASSWORD, CONF_USERNAME
import homeassistant.helpers.config_validation as cv

from .api import SremAuthError, SremClient, SremData, SremError
from .const import DOMAIN

_LOGGER = logging.getLogger(__name__)

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_USERNAME): cv.string,
        vol.Required(CONF_PASSWORD): cv.string,
    }
)


class SremConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle the Śremskie Wodociągi eBOK config flow."""

    VERSION = 1

    async def _validate(self, username: str, password: str) -> SremData:
        client = SremClient(username, password)
        return await self.hass.async_add_executor_job(client.fetch)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            username = user_input[CONF_USERNAME]
            try:
                data = await self._validate(username, user_input[CONF_PASSWORD])
            except SremAuthError as err:
                _LOGGER.debug("eBOK rejected credentials: %s", err)
                errors["base"] = "invalid_auth"
            except SremError as err:
                _LOGGER.warning(
                    "Śremskie Wodociągi eBOK error during setup: %s", err, exc_info=True
                )
                errors["base"] = "cannot_connect"
            except Exception:  # noqa: BLE001
                _LOGGER.exception("Unexpected error validating eBOK credentials")
                errors["base"] = "unknown"
            else:
                unique = data.meters[0].number if data.meters else username.lower()
                await self.async_set_unique_id(unique)
                self._abort_if_unique_id_configured()
                return self.async_create_entry(
                    title=f"Śremskie Wodociągi ({username})", data=user_input
                )

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()
        if user_input is not None:
            try:
                await self._validate(
                    user_input[CONF_USERNAME], user_input[CONF_PASSWORD]
                )
            except SremAuthError:
                errors["base"] = "invalid_auth"
            except SremError:
                errors["base"] = "cannot_connect"
            else:
                return self.async_update_reload_and_abort(
                    reauth_entry, data=user_input
                )

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=STEP_USER_SCHEMA,
            errors=errors,
        )

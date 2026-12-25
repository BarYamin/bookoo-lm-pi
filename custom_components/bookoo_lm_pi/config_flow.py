"""UI config, reconfigure, and reauth flow for the BOOKOO LM Bridge integration."""

from __future__ import annotations

import asyncio
import logging
import socket
from collections.abc import Mapping
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .auth import BookooHmacClient
from .const import (
    CONF_ACCESS_TOKEN,
    DEFAULT_HOST,
    DOMAIN,
    HTTP_TIMEOUT_SECONDS,
    STATUS_PATH,
)
from .sse_parser import normalize_base_url

_LOGGER = logging.getLogger(__name__)


class BookooLmPiConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle config, reconfigure, and reauth flows for BOOKOO LM Bridge."""

    VERSION = 1

    async def _async_validate_connection(
        self, base_url: str, token: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Validates connectivity and optional Bookoo-HMAC password against GET /api/status."""
        url = f"{base_url}{STATUS_PATH}"
        session = async_get_clientsession(self.hass, family=socket.AF_INET)
        timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
        hmac_client = BookooHmacClient(base_url, token)
        try:
            if hmac_client.has_password:
                await hmac_client.async_ensure_key(session, force_refresh=True)
            headers = hmac_client.build_headers("GET", STATUS_PATH)
            async with session.get(url, headers=headers or None, timeout=timeout) as resp:
                if resp.status == 401:
                    return None, "invalid_auth"
                if resp.status != 200:
                    return None, "cannot_connect"
                data = await resp.json()
                if not isinstance(data, dict) or "bookoo" not in data or "mini" not in data:
                    return None, "invalid_response"
                return data, None
        except (aiohttp.ClientError, asyncio.TimeoutError):
            return None, "cannot_connect"
        except ValueError:
            return None, "invalid_response"
        except Exception:
            _LOGGER.exception("Unexpected error validating BOOKOO LM Bridge at %s", url)
            return None, "unknown"

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        default_host = DEFAULT_HOST

        if user_input is not None:
            base_url = normalize_base_url(str(user_input.get(CONF_HOST, "")))
            token = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            default_host = base_url
            data, err = await self._async_validate_connection(base_url, token)
            if err:
                errors["base"] = err
            elif data is not None:
                mini = data.get("mini") or {}
                mac = str(mini.get("static_mac") or "").strip().upper()
                adv_name = str(mini.get("advertise_name") or "LMZ-BOOKOO")
                unique_id = mac or base_url.lower()
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()
                entry_data: dict[str, Any] = {CONF_HOST: base_url}
                if token:
                    entry_data[CONF_ACCESS_TOKEN] = token
                return self.async_create_entry(
                    title=f"BOOKOO LM Bridge ({adv_name})",
                    data=entry_data,
                )

        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=default_host): str,
                    vol.Optional(CONF_ACCESS_TOKEN, default=""): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Allow updating the bridge URL and/or Portal Password in-place without recreating entities."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        current_host = str(entry.data.get(CONF_HOST) or DEFAULT_HOST)

        if user_input is not None:
            base_url = normalize_base_url(str(user_input.get(CONF_HOST, current_host)))
            token = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            current_host = base_url
            _, err = await self._async_validate_connection(base_url, token)
            if err:
                errors["base"] = err
            else:
                new_data: dict[str, Any] = {CONF_HOST: base_url}
                if token:
                    new_data[CONF_ACCESS_TOKEN] = token
                return self.async_update_reload_and_abort(entry, data=new_data)

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_HOST, default=current_host): str,
                    vol.Optional(CONF_ACCESS_TOKEN, default=""): str,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth(
        self, entry_data: Mapping[str, Any]
    ) -> ConfigFlowResult:
        """Trigger reauthentication when the bridge returns HTTP 401."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Prompt for the updated Portal Password and reload the existing config entry."""
        entry = self._get_reauth_entry()
        errors: dict[str, str] = {}
        base_url = normalize_base_url(str(entry.data.get(CONF_HOST) or DEFAULT_HOST))

        if user_input is not None:
            token = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            _, err = await self._async_validate_connection(base_url, token)
            if err:
                errors["base"] = err
            else:
                new_data: dict[str, Any] = {CONF_HOST: base_url}
                if token:
                    new_data[CONF_ACCESS_TOKEN] = token
                return self.async_update_reload_and_abort(entry, data=new_data)

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Optional(CONF_ACCESS_TOKEN, default=""): str,
                }
            ),
            description_placeholders={"host": base_url},
            errors=errors,
        )

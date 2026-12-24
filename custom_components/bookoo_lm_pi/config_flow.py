"""UI config flow for the BOOKOO LM Bridge integration."""

from __future__ import annotations

import asyncio
import logging
import socket
from typing import Any

import aiohttp
import voluptuous as vol
from homeassistant.config_entries import ConfigFlow, ConfigFlowResult
from homeassistant.const import CONF_HOST
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import CONF_ACCESS_TOKEN, DEFAULT_HOST, DOMAIN, HTTP_TIMEOUT_SECONDS, STATUS_PATH
from .sse_parser import normalize_base_url

_LOGGER = logging.getLogger(__name__)


class BookooLmPiConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for BOOKOO LM Bridge."""

    VERSION = 1

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        default_host = DEFAULT_HOST

        if user_input is not None:
            base_url = normalize_base_url(str(user_input.get(CONF_HOST, "")))
            token = str(user_input.get(CONF_ACCESS_TOKEN, "") or "").strip()
            default_host = base_url
            url = f"{base_url}{STATUS_PATH}"
            session = async_get_clientsession(self.hass, family=socket.AF_INET)
            timeout = aiohttp.ClientTimeout(total=HTTP_TIMEOUT_SECONDS)
            headers = {"Authorization": f"Bearer {token}"} if token else None

            try:
                async with session.get(url, headers=headers, timeout=timeout) as resp:
                    if resp.status == 401:
                        errors["base"] = "invalid_auth"
                    elif resp.status != 200:
                        errors["base"] = "cannot_connect"
                    else:
                        data = await resp.json()
                        if (
                            not isinstance(data, dict)
                            or "bookoo" not in data
                            or "mini" not in data
                        ):
                            errors["base"] = "invalid_response"
                        else:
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
            except (aiohttp.ClientError, asyncio.TimeoutError):
                errors["base"] = "cannot_connect"
            except ValueError:
                errors["base"] = "invalid_response"
            except Exception:
                _LOGGER.exception("Unexpected error validating BOOKOO LM Bridge at %s", url)
                errors["base"] = "unknown"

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

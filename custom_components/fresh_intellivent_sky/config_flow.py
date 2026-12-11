"""Config flow for Fresh Intellivent integration."""
from __future__ import annotations
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

import asyncio
import dataclasses
import logging
from collections import Counter
from typing import Any

import voluptuous as vol
from bleak import BleakError
from homeassistant.components import bluetooth
from homeassistant.components.bluetooth import (
    BluetoothServiceInfo,
    async_discovered_service_info,
)
from homeassistant.config_entries import ConfigFlow
from homeassistant.const import CONF_ADDRESS
from homeassistant.data_entry_flow import FlowResult
from .fresh_intellivent import FreshIntelliVent, FreshIntelliventAuthError
from .helpers import validated_authentication_code

from .const import (
    CONF_AUTH_KEY,
    CONF_AUTO_TITLE,    
    DOMAIN,
    NAME,
    CONF_MODEL,
    AUTH_MANUAL,
    AUTH_FETCH,
    NO_AUTH,
    AUTH_CODE_ONLY_ZERO,
    AUTH_CODE_EMPTY,
    AUTH_REJECTED,
    CANNOT_CONNECT,
    TIMEOUT,
)

_LOGGER = logging.getLogger(__name__)


@dataclasses.dataclass
class Discovery:
    """A discovered Bluetooth device."""

    name: str
    discovery_info: BluetoothServiceInfo
    device: FreshIntelliVent


def get_name(device: FreshIntelliVent) -> str:
    """Generate name with identifier for device."""
    return f"{device.manufacturer} {device.name}"


class FreshIntelliventSkyDeviceUpdateError(Exception):
    """Custom error class for device updates."""


class FreshIntelliventSkyConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Fresh Intellivent."""

    VERSION = 2

    def __init__(self) -> None:
        """Initialize the config flow."""
        self._discovered_device: Discovery | None = None
        self._discovered_devices: dict[str, Discovery] = {}

    async def _get_device_data(
        self, discovery_info: BluetoothServiceInfo
    ) -> FreshIntelliVent:
        ble_device = bluetooth.async_ble_device_from_address(
            self.hass, discovery_info.address
        )
        if ble_device is None:
            raise FreshIntelliventSkyDeviceUpdateError("No ble_device")

        client = FreshIntelliVent(
            ble_device=ble_device,
            model=discovery_info.name,
        )
        error = None

        try:
            await client.connect(timeout=TIMEOUT)
            await client.fetch_device_information()

        except BleakError:
            error = FreshIntelliventSkyDeviceUpdateError("Failed getting device data")
        except Exception as err:
            _LOGGER.exception(
                "Unknown error occurred while getting data from %s",
                discovery_info.address,
            )
            error = err
        finally:
            await client.disconnect()

        if error is not None:
            raise error

        return client

    async def _refresh_device_name(self) -> None:
        """Read the name again; keep the old name if the fan cannot be reached."""
        device = self._discovered_device.device
        try:
            async with asyncio.timeout(15):
                await device.connect(timeout=TIMEOUT)
                await device.fetch_device_information()
        except Exception as err:
            _LOGGER.debug(
                "Could not re-read name from %s, keeping old name: %s",
                device.address,
                err,
            )
        else:
            name = get_name(device)
            self._discovered_device.name = name
            self.context["title_placeholders"] = {"name": name}
        finally:
            await device.disconnect()

    async def async_step_bluetooth(
        self, discovery_info: BluetoothServiceInfo
    ) -> FlowResult:
        """Handle the bluetooth discovery step."""
        await self.async_set_unique_id(discovery_info.address)
        self._abort_if_unique_id_configured()

        try:
            device = await self._get_device_data(discovery_info)
        except FreshIntelliventSkyDeviceUpdateError:
            return self.async_abort(reason="cannot_connect")
        except Exception:
            return self.async_abort(reason="unknown")

        name = get_name(device)
        self.context["title_placeholders"] = {"name": name}
        self._discovered_device = Discovery(name, discovery_info, device)

        return await self.async_step_bluetooth_confirm()

    async def async_step_bluetooth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Confirm discovery."""
        if user_input is None:
            self._set_confirm_only()
            return self.async_show_form(
                step_id="bluetooth_confirm",
                description_placeholders=self.context["title_placeholders"],
            )

        await self._refresh_device_name()
        return await self.async_step_auth_method()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Handle the user step to pick discovered device."""
        if user_input is not None:
            address = user_input[CONF_ADDRESS]
            await self.async_set_unique_id(address, raise_on_progress=False)
            self._abort_if_unique_id_configured()
            discovery = self._discovered_devices[address]

            self.context["title_placeholders"] = {
                "name": discovery.name,
            }
            self._discovered_device = discovery

            return await self.async_step_auth_method()

        current_addresses = self._async_current_ids()
        
        for discovery_info in list(async_discovered_service_info(self.hass)):
            address = discovery_info.address
   
            if address in current_addresses or address in self._discovered_devices:
                continue

            if discovery_info.name not in NAME:
                continue

            try:
                device = await self._get_device_data(discovery_info)
            except FreshIntelliventSkyDeviceUpdateError:
                return self.async_abort(reason="cannot_connect")
            except Exception:
                return self.async_abort(reason="unknown")
            name = get_name(device)
            self._discovered_devices[address] = Discovery(name, discovery_info, device)

        if not self._discovered_devices:
            return self.async_abort(reason="no_devices_found")

        name_counts = Counter(
            discovery.name for discovery in self._discovered_devices.values()
        )
        titles = {
            address: (
                f"{discovery.name} ({address[-5:]})"
                if name_counts[discovery.name] > 1
                else discovery.name
            )
            for (address, discovery) in self._discovered_devices.items()
        }
        return self.async_show_form(
            step_id="user",
            data_schema=vol.Schema(
                {vol.Required(CONF_ADDRESS): vol.In(titles)},
            ),
        )

    async def async_step_auth_method(
        self, user_input: dict[str, Any] | None = None, error: str | None = None
    ) -> FlowResult:
        """Get auth key."""
        errors = {}
        if error is not None:
            errors["base"] = error
            return self.async_show_form(
                step_id="auth_method", errors=errors, last_step=False
            )
        return self.async_show_menu(
            step_id="auth_method", menu_options=[AUTH_FETCH, AUTH_MANUAL, NO_AUTH]
        )

    async def async_step_no_auth(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """No auth key."""
        return self.async_create_entry(
            title=self.context["title_placeholders"]["name"],
            data={
                CONF_AUTO_TITLE: self.context["title_placeholders"]["name"],
                CONF_MODEL: self._discovered_device.discovery_info.name,
            },
        )

    async def _check_auth_key(self, auth_key: str) -> str | None:
        """Try the key on the fan; return an error code, or None if accepted."""
        device = self._discovered_device.device
        try:
            async with asyncio.timeout(20):
                await device.connect(timeout=TIMEOUT)
                await device.authenticate(authentication_code=auth_key, verify=True)
        except FreshIntelliventAuthError:
            return AUTH_REJECTED
        except Exception as err:
            _LOGGER.debug("Could not check the key on %s: %s", device.address, err)
            return CANNOT_CONNECT
        finally:
            await device.disconnect()
        return None

    async def async_step_auth_manual(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Write auth key."""
        errors = {}
        if user_input is not None:
            auth_key = user_input.get(CONF_AUTH_KEY)

            try:
                if auth_key is not None:
                    validated_authentication_code(auth_key)
            except (TypeError, ValueError):
                errors["base"] = "invalid_auth_key"
            else:
                if auth_key:
                    error = await self._check_auth_key(auth_key)
                    if error is not None:
                        return await self.async_step_auth_method(error=error)
                return self.async_create_entry(
                    title=self.context["title_placeholders"]["name"],
                    data={
                        CONF_AUTH_KEY: auth_key,
                        CONF_AUTO_TITLE: self.context["title_placeholders"]["name"],
                        CONF_MODEL: self._discovered_device.discovery_info.name,
                    },
                )

        return self.async_show_form(
            step_id="auth_manual",
            description_placeholders=self.context["title_placeholders"],
            data_schema=vol.Schema({vol.Optional(CONF_AUTH_KEY): TextSelector(TextSelectorConfig(type=TextSelectorType.PASSWORD))}),
            errors=errors,
        )

    async def async_step_auth_fetch(
        self, user_input: dict[str, Any] | None = None
    ) -> FlowResult:
        """Fetch auth key."""
        code = None
        try:
            await self._discovered_device.device.connect(timeout=TIMEOUT)
            code = await self._discovered_device.device.fetch_authentication_code()
            code = validated_authentication_code(code)
        except Exception:
            pass
        finally:
            await self._discovered_device.device.disconnect()

        if code is None:
            return await self.async_step_auth_method(error=AUTH_CODE_EMPTY)

        elif code == bytearray(b"\x00\x00\x00\x00"):
            return await self.async_step_auth_method(error=AUTH_CODE_ONLY_ZERO)

        else:
            return self.async_create_entry(
                title=self.context["title_placeholders"]["name"],
                data={
                    CONF_AUTH_KEY: code.hex(),
                    CONF_AUTO_TITLE: self.context["title_placeholders"]["name"],
                    CONF_MODEL: self._discovered_device.discovery_info.name,
                },
            )
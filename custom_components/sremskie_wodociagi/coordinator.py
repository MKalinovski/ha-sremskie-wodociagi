"""Data update coordinator for the Śremskie Wodociągi eBOK integration."""
from __future__ import annotations

import base64
import logging

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed

from .api import SremAuthError, SremClient, SremData, SremError
from .const import DEFAULT_SCAN_INTERVAL, DOMAIN

_LOGGER = logging.getLogger(__name__)

_PUSHED_STORE_VERSION = 1


class SremCoordinator(DataUpdateCoordinator[SremData]):
    """Fetch balance and water meter readings from the eBOK on a schedule."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: SremClient
    ) -> None:
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=DEFAULT_SCAN_INTERVAL,
        )
        self.entry = entry
        self.client = client
        self._pushed_store = Store[list](
            hass, _PUSHED_STORE_VERSION, f"{DOMAIN}_{entry.entry_id}_pushed_invoices"
        )
        self._pushed: set[str] | None = None

    async def _async_update_data(self) -> SremData:
        try:
            data = await self.hass.async_add_executor_job(self.client.fetch)
        except SremAuthError as err:
            raise ConfigEntryAuthFailed(str(err)) from err
        except SremError as err:
            raise UpdateFailed(str(err)) from err
        await self._push_new_invoices(data)
        return data

    async def _push_new_invoices(self, data: SremData) -> None:
        """Push any not-yet-seen invoice's PDF into the Document Vault.

        Best-effort: `home_docs` is an optional companion integration, and a
        single invoice failing to download/upload shouldn't fail the whole
        poll or spam retries for the others.
        """
        if not self.hass.services.has_service("home_docs", "upload"):
            return
        if self._pushed is None:
            stored = await self._pushed_store.async_load()
            self._pushed = set(stored or [])

        changed = False
        for invoice in data.invoices:
            if not invoice.number or not invoice.download_hash:
                continue
            if invoice.number in self._pushed:
                continue
            try:
                pdf_bytes = await self.hass.async_add_executor_job(
                    self.client.download_invoice, invoice
                )
                await self.hass.services.async_call(
                    "home_docs",
                    "upload",
                    {
                        "content_b64": base64.b64encode(pdf_bytes).decode("ascii"),
                        "filename": f"sremskie-wodociagi-{invoice.number.replace('/', '_')}.pdf",
                        "title": f"Śremskie Wodociągi {invoice.number}",
                        "correspondent": "Śremskie Wodociągi",
                        "document_type": "Faktura",
                    },
                    blocking=True,
                )
            except (SremError, HomeAssistantError) as err:
                _LOGGER.warning(
                    "Could not push invoice %s to the Document Vault: %s",
                    invoice.number,
                    err,
                )
                continue
            self._pushed.add(invoice.number)
            changed = True

        if changed:
            await self._pushed_store.async_save(sorted(self._pushed))

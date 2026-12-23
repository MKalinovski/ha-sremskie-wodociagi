"""Sensor platform for the Śremskie Wodociągi eBOK integration."""
from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfVolume
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .api import WaterMeter
from .const import DOMAIN, MANUFACTURER
from .coordinator import SremCoordinator


@dataclass(frozen=True, kw_only=True)
class MeterSensorDescription(SensorEntityDescription):
    """Describes a per-meter sensor."""

    value_fn: Callable[[WaterMeter], float | str | None]


METER_SENSORS: tuple[MeterSensorDescription, ...] = (
    MeterSensorDescription(
        key="reading",
        translation_key="reading",
        device_class=SensorDeviceClass.WATER,
        state_class=SensorStateClass.TOTAL_INCREASING,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        value_fn=lambda meter: meter.reading_m3,
    ),
    MeterSensorDescription(
        key="consumption",
        translation_key="consumption",
        # Consumption reported for the latest reading is a snapshot, not a running
        # total; device_class water forbids 'measurement', so leave state_class unset.
        device_class=SensorDeviceClass.WATER,
        native_unit_of_measurement=UnitOfVolume.CUBIC_METERS,
        value_fn=lambda meter: meter.consumption_m3,
    ),
    MeterSensorDescription(
        key="alarm",
        translation_key="alarm",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda meter: (meter.alarm if meter.has_alarm else "OK"),
    ),
)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    coordinator: SremCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = [
        BalanceSensor(coordinator, entry),
        NextPaymentSensor(coordinator, entry),
        PaymentDueDateSensor(coordinator, entry),
        LastInvoiceSensor(coordinator, entry),
    ]
    for meter in coordinator.data.meters if coordinator.data else []:
        for description in METER_SENSORS:
            entities.append(MeterSensor(coordinator, entry, meter.number, description))
    async_add_entities(entities)


def _invoice_dict(invoice) -> dict[str, object]:
    return {
        "number": invoice.number,
        "issue_date": invoice.issue_date,
        "due_date": invoice.due_date,
        "gross_amount": invoice.gross_amount,
        "amount_due": invoice.amount_due,
        "status": invoice.status,
        "paid": invoice.paid,
    }


class _AccountSensor(CoordinatorEntity[SremCoordinator], SensorEntity):
    """Base for account-level (non per-meter) sensors."""

    _attr_has_entity_name = True

    def __init__(self, coordinator: SremCoordinator, entry: ConfigEntry, key: str) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_{key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            manufacturer=MANUFACTURER,
            name="Śremskie Wodociągi",
        )


class NextPaymentSensor(_AccountSensor):
    """Total unpaid amount, with the nearest-due invoice in attributes."""

    _attr_translation_key = "next_payment"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "PLN"

    def __init__(self, coordinator: SremCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "next_payment")

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.total_unpaid if self.coordinator.data else None

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        data = self.coordinator.data
        if data is None:
            return None
        nxt = data.next_payment
        return {
            "unpaid_count": len(data.unpaid_invoices),
            "next_due_date": nxt.due_date if nxt else None,
            "next_amount": nxt.amount_due if nxt else None,
            "next_number": nxt.number if nxt else None,
        }


class PaymentDueDateSensor(_AccountSensor):
    """Due date of the nearest unpaid invoice; unknown when everything is paid."""

    _attr_translation_key = "payment_due_date"
    _attr_device_class = SensorDeviceClass.DATE
    _attr_icon = "mdi:calendar-clock"

    def __init__(self, coordinator: SremCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "payment_due_date")

    @property
    def native_value(self) -> date | None:
        return self.coordinator.data.next_due_date if self.coordinator.data else None


class LastInvoiceSensor(_AccountSensor):
    """Latest invoice amount, with details + the recent-invoice list in attributes."""

    _attr_translation_key = "last_invoice"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "PLN"
    _attr_entity_category = EntityCategory.DIAGNOSTIC

    def __init__(self, coordinator: SremCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator, entry, "last_invoice")

    @property
    def native_value(self) -> float | None:
        data = self.coordinator.data
        invoice = data.latest_invoice if data else None
        return invoice.gross_amount if invoice else None

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        data = self.coordinator.data
        if data is None:
            return None
        invoice = data.latest_invoice
        attrs: dict[str, object] = _invoice_dict(invoice) if invoice else {}
        attrs["invoices"] = [_invoice_dict(i) for i in data.invoices[:12]]
        return attrs


class MeterSensor(CoordinatorEntity[SremCoordinator], SensorEntity):
    """A per-meter sensor (reading / consumption / alarm)."""

    entity_description: MeterSensorDescription
    _attr_has_entity_name = True

    def __init__(
        self,
        coordinator: SremCoordinator,
        entry: ConfigEntry,
        meter_number: str,
        description: MeterSensorDescription,
    ) -> None:
        super().__init__(coordinator)
        self.entity_description = description
        self._meter_number = meter_number
        self._attr_unique_id = f"{entry.entry_id}_{meter_number}_{description.key}"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, f"{entry.entry_id}_{meter_number}")},
            manufacturer=MANUFACTURER,
            name=f"Wodomierz {meter_number}",
            model=meter_number,
        )

    def _meter(self) -> WaterMeter | None:
        if self.coordinator.data is None:
            return None
        for meter in self.coordinator.data.meters:
            if meter.number == self._meter_number:
                return meter
        return None

    @property
    def native_value(self) -> float | str | None:
        meter = self._meter()
        return self.entity_description.value_fn(meter) if meter else None

    @property
    def extra_state_attributes(self) -> dict[str, object] | None:
        meter = self._meter()
        if meter is None:
            return None
        return {
            "meter_number": meter.number,
            "last_reading_date": meter.last_reading_date,
            "legalization_expiry": meter.legalization_expiry,
        }


class BalanceSensor(CoordinatorEntity[SremCoordinator], SensorEntity):
    """Account balance (Saldo z odsetkami ogółem)."""

    _attr_has_entity_name = True
    _attr_translation_key = "balance"
    _attr_device_class = SensorDeviceClass.MONETARY
    _attr_native_unit_of_measurement = "PLN"

    def __init__(self, coordinator: SremCoordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._attr_unique_id = f"{entry.entry_id}_balance"
        self._attr_device_info = DeviceInfo(
            identifiers={(DOMAIN, entry.entry_id)},
            manufacturer=MANUFACTURER,
            name="Śremskie Wodociągi",
        )

    @property
    def native_value(self) -> float | None:
        return self.coordinator.data.balance if self.coordinator.data else None

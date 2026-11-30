"""Sensor platform for Dominion Energy."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime
from typing import Any

from dompower import BillPeriodData

from homeassistant.components.sensor import (
    SensorDeviceClass,
    SensorEntity,
    SensorEntityDescription,
    SensorStateClass,
)
from homeassistant.const import PERCENTAGE, UnitOfEnergy, UnitOfPower
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddConfigEntryEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import COST_MODE_SCHEDULE_1
from .coordinator import DominionEnergyConfigEntry, DominionEnergyData
from .entity import DominionEnergyEntity, resolve_identity
from .insights import hour_label
from .rates import (
    LATEST_SCHEDULE_EFFECTIVE_DATE,
    PeriodBill,
    days_since_schedule_change,
    get_schedule_for_date,
    is_schedule_possibly_stale,
)

PARALLEL_UPDATES = 0  # Coordinator handles updates

# ``LATEST_SCHEDULE_EFFECTIVE_DATE`` is the ISO string off the newest encoded
# tariff; SensorDeviceClass.DATE needs a real ``datetime.date``.
_SCHEDULE_EFFECTIVE_FROM = date.fromisoformat(LATEST_SCHEDULE_EFFECTIVE_DATE)
_LATEST_SCHEDULE = get_schedule_for_date(_SCHEDULE_EFFECTIVE_FROM)


@dataclass(frozen=True, kw_only=True)
class DominionEnergySensorDescription(SensorEntityDescription):  # type: ignore[override]
    """Describes a Dominion Energy sensor."""

    value_fn: Callable[[DominionEnergyData], float | str | date | datetime | None]
    # When the total this sensor reports started counting. Only for sensors
    # whose value belongs to one day and is replaced by the next day's.
    last_reset_fn: Callable[[DominionEnergyData], datetime | None] | None = None


def _data_day_start(data: DominionEnergyData) -> datetime | None:
    """Return midnight at the start of the day the daily figures describe.

    The daily sensors each hold one day's total, and the next day's replaces
    it -- a different total, not more of the same one. `total_increasing`
    cannot express that: it treats a higher value as the old total having
    grown and records only the difference, so 35.2 kWh followed by 38.7 kWh
    would go down as 3.5. It only ever added up because the value used to dip
    to zero every night while the next day was unpublished, which read as a
    meter reset.

    That dip is gone, so the reset is now stated instead of implied: `total`
    with a `last_reset` that moves when the day does.
    """
    if data.data_date is None:
        return None
    return dt_util.start_of_local_day(data.data_date)


def _last_bill(data: DominionEnergyData) -> BillPeriodData | None:
    """Return the last closed billing period, or None if there is not one yet.

    Both halves of that have to be checked. The forecast itself is absent when
    a refresh could not reach the API, and `BillForecast.last_bill` is
    separately optional: an account with no closed bill yet is left as None
    rather than filled in with a zero-valued period, so that it stays
    distinguishable from an account whose last bill genuinely came to zero.
    Reaching through either one raises and takes the whole platform down.
    """
    if data.bill_forecast is None:
        return None
    return data.bill_forecast.last_bill


SENSORS: tuple[DominionEnergySensorDescription, ...] = (
    # Existing sensors
    DominionEnergySensorDescription(
        key="latest_interval_usage",
        translation_key="latest_interval_usage",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        # Note: Not using device_class=ENERGY because state_class=MEASUREMENT
        # is incompatible with energy device class (requires total/total_increasing)
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
        value_fn=lambda data: data.latest_usage,
    ),
    DominionEnergySensorDescription(
        key="daily_usage",
        translation_key="daily_usage",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=lambda data: data.daily_total,
        last_reset_fn=_data_day_start,
    ),
    DominionEnergySensorDescription(
        key="monthly_usage",
        translation_key="monthly_usage",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda data: data.monthly_total,
    ),
    DominionEnergySensorDescription(
        key="daily_cost",
        translation_key="daily_cost",
        native_unit_of_measurement="USD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=lambda data: data.daily_cost,
        last_reset_fn=_data_day_start,
    ),
    DominionEnergySensorDescription(
        key="monthly_cost",
        translation_key="monthly_cost",
        native_unit_of_measurement="USD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=lambda data: data.monthly_cost,
    ),
    # New bill forecast sensors - Primary
    DominionEnergySensorDescription(
        key="last_bill_charges",
        translation_key="last_bill_charges",
        native_unit_of_measurement="USD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=lambda data: (
            bill.charges if (bill := _last_bill(data)) is not None else None
        ),
    ),
    DominionEnergySensorDescription(
        key="last_bill_usage",
        translation_key="last_bill_usage",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=1,
        value_fn=lambda data: (
            bill.usage if (bill := _last_bill(data)) is not None else None
        ),
    ),
    DominionEnergySensorDescription(
        key="current_period_usage",
        translation_key="current_period_usage",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=1,
        value_fn=lambda data: (
            data.bill_forecast.current_usage_kwh if data.bill_forecast else None
        ),
    ),
    DominionEnergySensorDescription(
        key="effective_rate",
        translation_key="effective_rate",
        native_unit_of_measurement="USD/kWh",
        device_class=None,  # No standard device class for rates
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=4,
        value_fn=lambda data: (
            data.bill_forecast.derived_rate if data.bill_forecast else None
        ),
    ),
    # Billing period tracking - Primary
    #
    # ``current_period_usage`` above is whatever the bill forecast endpoint
    # reports; the two below are computed from our own interval data since the
    # start of the billing period, so they update daily instead of whenever
    # Dominion refreshes the forecast, and they carry a matching cost.
    DominionEnergySensorDescription(
        key="period_to_date_usage",
        translation_key="period_to_date_usage",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        # TOTAL rather than TOTAL_INCREASING: the value legitimately drops back
        # to ~0 when a new billing period starts, which is a reset, not a
        # meter rollover.
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=1,
        value_fn=lambda data: data.period_to_date_usage,
    ),
    DominionEnergySensorDescription(
        key="period_to_date_cost",
        translation_key="period_to_date_cost",
        native_unit_of_measurement="USD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=lambda data: data.period_to_date_cost,
    ),
    DominionEnergySensorDescription(
        key="projected_period_usage",
        translation_key="projected_period_usage",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=0,
        value_fn=lambda data: data.projected_period_usage,
    ),
    DominionEnergySensorDescription(
        key="projected_period_cost",
        translation_key="projected_period_cost",
        native_unit_of_measurement="USD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=lambda data: data.projected_period_cost,
    ),
    # What the house draws with nothing running. Watts rather than kWh: this
    # is a rate, and "410 W" is the unit people compare appliances in.
    DominionEnergySensorDescription(
        key="baseline_load",
        translation_key="baseline_load",
        native_unit_of_measurement=UnitOfPower.WATT,
        device_class=SensorDeviceClass.POWER,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda data: data.baseline.watts if data.baseline else None,
    ),
    # When the house actually uses its electricity. The state is the hour
    # spelled the way a person says it ("6 PM") rather than 0-23, because the
    # point of the sensor is to be readable at a glance on a dashboard; the
    # numeric hour and the full 24-hour shape ride along as attributes for
    # templates and charts.
    DominionEnergySensorDescription(
        key="peak_usage_hour",
        translation_key="peak_usage_hour",
        value_fn=lambda data: data.profile.peak_label if data.profile else None,
    ),
    # New bill forecast sensors - Diagnostic
    DominionEnergySensorDescription(
        key="billing_period_start",
        translation_key="billing_period_start",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: (
            data.bill_forecast.current_period_start if data.bill_forecast else None
        ),
    ),
    DominionEnergySensorDescription(
        key="billing_period_end",
        translation_key="billing_period_end",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        # `period_end_date`, not the raw forecast field: the API reports an
        # in-progress period as ending today, which would put this sensor a
        # week or more before the date the projection extrapolates to.
        value_fn=lambda data: data.period_end_date,
    ),
    DominionEnergySensorDescription(
        key="is_time_of_use",
        translation_key="is_time_of_use",
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: (
            "Yes" if data.bill_forecast and data.bill_forecast.is_tou else "No"
        ),
    ),
    # Rate model self-check - Diagnostic
    #
    # The coordinator prices the last bill with our encoded Schedule 1 tariff
    # and compares the result against what Dominion actually charged. A drift
    # that grows over time means rates.py has missed a filing.
    DominionEnergySensorDescription(
        key="rate_check_estimated",
        translation_key="rate_check_estimated",
        native_unit_of_measurement="USD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: data.rate_check_estimated,
    ),
    DominionEnergySensorDescription(
        key="rate_check_drift",
        translation_key="rate_check_drift",
        # ``rate_check_discrepancy`` is a signed fraction (0.031 = 3.1% high),
        # which nobody wants to read off a dashboard. Surface it as a percent;
        # the two dollar figures behind it ride along as attributes.
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=1,
        entity_category=EntityCategory.DIAGNOSTIC,
        value_fn=lambda data: (
            data.rate_check_discrepancy * 100
            if data.rate_check_discrepancy is not None
            else None
        ),
    ),
    DominionEnergySensorDescription(
        key="rate_schedule_effective_date",
        translation_key="rate_schedule_effective_date",
        device_class=SensorDeviceClass.DATE,
        entity_category=EntityCategory.DIAGNOSTIC,
        # Constant for a given release: it says which tariff filing the bundled
        # rate table is built from, which is the context needed to judge the
        # drift sensor above.
        value_fn=lambda _data: _SCHEDULE_EFFECTIVE_FROM,
    ),
    DominionEnergySensorDescription(
        key="last_successful_update",
        translation_key="last_successful_update",
        device_class=SensorDeviceClass.TIMESTAMP,
        entity_category=EntityCategory.DIAGNOSTIC,
        # The coordinator keeps serving the last good numbers through a
        # transient API failure rather than taking every entity unavailable,
        # which is the right trade for a source that publishes once a day --
        # but it means "the sensors have values" no longer proves the API is
        # answering. This is the entity that does, and the one to automate an
        # alert on if it stops moving.
        value_fn=lambda data: data.last_success,
    ),
)

# Budget sensors. Only created when a budget is actually configured - see
# async_setup_entry - so nobody who has not set one gets entities that read
# `unknown` forever.
BUDGET_SENSORS: tuple[DominionEnergySensorDescription, ...] = (
    DominionEnergySensorDescription(
        key="budget_remaining",
        translation_key="budget_remaining",
        native_unit_of_measurement="USD",
        device_class=SensorDeviceClass.MONETARY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=lambda data: data.budget_remaining,
    ),
    DominionEnergySensorDescription(
        key="budget_used",
        translation_key="budget_used",
        native_unit_of_measurement=PERCENTAGE,
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=0,
        value_fn=lambda data: data.budget_used,
    ),
)


# Generation (solar export) sensors. Kept separate from SENSORS because they
# are only created for meters that actually report exported energy - see
# async_setup_entry.
GENERATION_SENSORS: tuple[DominionEnergySensorDescription, ...] = (
    DominionEnergySensorDescription(
        key="latest_interval_generation",
        translation_key="latest_interval_generation",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        # Same reason as latest_interval_usage: state_class=MEASUREMENT is
        # incompatible with device_class=ENERGY.
        state_class=SensorStateClass.MEASUREMENT,
        suggested_display_precision=3,
        value_fn=lambda data: data.latest_generation,
    ),
    DominionEnergySensorDescription(
        key="daily_generation",
        translation_key="daily_generation",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL,
        suggested_display_precision=2,
        value_fn=lambda data: data.daily_generation_total,
        last_reset_fn=_data_day_start,
    ),
    DominionEnergySensorDescription(
        key="monthly_generation",
        translation_key="monthly_generation",
        native_unit_of_measurement=UnitOfEnergy.KILO_WATT_HOUR,
        device_class=SensorDeviceClass.ENERGY,
        state_class=SensorStateClass.TOTAL_INCREASING,
        suggested_display_precision=2,
        value_fn=lambda data: data.monthly_generation_total,
    ),
)


def _breakdown_attributes(bill: PeriodBill) -> dict[str, Any]:
    """Render a priced billing period as flat, readable attributes.

    Flat rather than a nested dict so the more-info dialog lists the line items
    the way a bill does, and six attributes rather than six entities because
    nobody graphs "transmission charges" — they read it once when the total
    surprises them.
    """
    attrs: dict[str, Any] = dict(bill.components())
    attrs["breakdown_total"] = round(bill.total, 2)
    attrs["breakdown_largest"] = bill.largest_component()
    attrs["breakdown_basis"] = bill.schedule_name
    attrs["breakdown_effective_date"] = bill.schedule_effective_date
    attrs["season"] = bill.season.value
    return attrs


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DominionEnergyConfigEntry,
    async_add_entities: AddConfigEntryEntitiesCallback,
) -> None:
    """Set up Dominion Energy sensors."""
    coordinator = entry.runtime_data
    identity = resolve_identity(hass, entry)

    def _build(
        description: DominionEnergySensorDescription,
    ) -> DominionEnergySensor:
        return DominionEnergySensor(
            coordinator=coordinator,
            description=description,
            identity=identity,
        )

    async_add_entities(_build(description) for description in SENSORS)

    # Budget entities exist only for people who set a budget. Unlike the
    # generation gate below this needs no listener: the budget is an option,
    # and an options change reloads the entry.
    if coordinator.period_budget is not None:
        async_add_entities(_build(description) for description in BUDGET_SENSORS)

    # Generation entities would be dead weight on the overwhelming majority of
    # meters, which never export anything, so they are only created once the
    # coordinator has seen generation. ``has_generation`` is derived from a
    # fetch window and can be False on the first refresh and True later (a
    # brand-new PV system, or a fetch that only covered an overcast day), so
    # rather than deciding once at setup we keep watching the coordinator and
    # add the entities the moment generation shows up. That avoids both the
    # clutter and the "restart Home Assistant to see your solar sensors" trap
    # of a one-shot check, and beats shipping them disabled-by-default, which
    # Home Assistant would never re-enable on its own once registered.
    generation_added = False

    @callback
    def _async_add_generation_sensors() -> None:
        """Add the generation entities the first time export is reported."""
        nonlocal generation_added
        data = coordinator.data
        if generation_added or data is None or not data.has_generation:
            return
        generation_added = True
        async_add_entities(_build(description) for description in GENERATION_SENSORS)

    _async_add_generation_sensors()
    if not generation_added:
        entry.async_on_unload(
            coordinator.async_add_listener(_async_add_generation_sensors)
        )


class DominionEnergySensor(DominionEnergyEntity, SensorEntity):
    """Representation of a Dominion Energy sensor."""

    entity_description: DominionEnergySensorDescription

    @property
    def native_value(self) -> float | str | date | None:
        """Return the sensor value."""
        if self.coordinator.data is None:
            return None
        return self.entity_description.value_fn(self.coordinator.data)

    @property
    def last_reset(self) -> datetime | None:
        """Return when this sensor's total started counting, where it has one."""
        last_reset_fn = self.entity_description.last_reset_fn
        if last_reset_fn is None or self.coordinator.data is None:
            return None
        return last_reset_fn(self.coordinator.data)

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        """Return extra state attributes including data_date.

        Adds data_date attribute to daily/interval sensors to indicate which
        day the data represents (since data is delayed by ~1 day).
        """
        key = self.entity_description.key
        attrs: dict[str, Any] = {}

        # Provenance of the bundled tariff, so a drifting rate check can be
        # traced back to the filing it was priced against. Independent of
        # coordinator data.
        if key == "rate_schedule_effective_date":
            attrs["schedule"] = _LATEST_SCHEDULE.name
            attrs["source_url"] = _LATEST_SCHEDULE.source_url
            attrs["source_retrieved"] = _LATEST_SCHEDULE.source_retrieved
            attrs["days_since_effective"] = days_since_schedule_change()
            attrs["possibly_stale"] = is_schedule_possibly_stale()
            return attrs

        if self.coordinator.data is None:
            return None

        data = self.coordinator.data

        # Add data_date for daily and interval sensors
        if (
            key
            in (
                "daily_usage",
                "daily_cost",
                "latest_interval_usage",
                "daily_generation",
                "latest_interval_generation",
            )
            and data.data_date
        ):
            attrs["data_date"] = data.data_date.isoformat()

        # Add date range for monthly sensors
        if key in ("monthly_usage", "monthly_cost", "monthly_generation"):
            if data.month_start_date:
                attrs["month_start"] = data.month_start_date.isoformat()
            if data.month_end_date:
                attrs["month_end"] = data.month_end_date.isoformat()

        # The drift sensor is a percentage; carry the two figures it was
        # derived from so the comparison is readable in one place.
        # ``rate_check_actual`` is the same number as the "Last bill charges"
        # sensor, so it deliberately does not get an entity of its own.
        if key == "rate_check_drift":
            attrs["estimated"] = data.rate_check_estimated
            attrs["actual"] = data.rate_check_actual

        # What the standing draw actually costs, and how much of the day it
        # accounts for. Both are the point of the sensor -- "410 W" means
        # little on its own, "$37 a month, a third of everything you use" does.
        if key == "baseline_load" and data.baseline is not None:
            baseline = data.baseline
            attrs["daily_kwh"] = baseline.daily_kwh
            # Which hours it looked at, since those are picked per household
            # rather than fixed. Both the numbers and the readable labels: an
            # automation wants 10, a dashboard wants "10 AM".
            attrs["quiet_hours"] = list(baseline.quiet_hours)
            attrs["quiet_hours_label"] = ", ".join(
                hour_label(hour) for hour in baseline.quiet_hours
            )
            attrs["days_sampled"] = baseline.days
            attrs["intervals_sampled"] = baseline.sampled_intervals
            attrs["intervals_excluded_hvac"] = baseline.excluded_intervals
            attrs["hvac_filtered"] = baseline.hvac_filtered
            attrs["first_day"] = baseline.first_day.isoformat()
            attrs["last_day"] = baseline.last_day.isoformat()

            rate = data.bill_forecast.derived_rate if data.bill_forecast else None
            if rate:
                attrs["estimated_monthly_cost"] = round(
                    baseline.daily_kwh * 30 * rate, 2
                )
            if data.profile and data.profile.average_daily_kwh > 0:
                attrs["share_of_daily_usage_percent"] = round(
                    baseline.daily_kwh / data.profile.average_daily_kwh * 100, 1
                )

        # The shape behind the headline hour. `hourly_average_kwh` is a plain
        # 24-element list indexed by hour so a chart card can read it directly.
        if key == "peak_usage_hour" and data.profile is not None:
            profile = data.profile
            attrs["peak_hour"] = profile.peak_hour
            attrs["peak_hour_average_kwh"] = profile.peak_average
            attrs["quietest_hour"] = profile.quietest_hour
            attrs["quietest_hour_label"] = profile.quietest_label
            attrs["quietest_hour_average_kwh"] = profile.quietest_average
            attrs["average_daily_kwh"] = profile.average_daily_kwh
            attrs["hourly_average_kwh"] = profile.hourly_average
            attrs["days_averaged"] = profile.days
            attrs["first_day"] = profile.first_day.isoformat()
            attrs["last_day"] = profile.last_day.isoformat()

        # Where the projected bill actually goes. Six components rather than
        # six more entities: nobody puts "transmission charges" on a dashboard,
        # but everybody wants to know why the total moved.
        if key == "projected_period_cost" and data.projected_bill is not None:
            attrs.update(_breakdown_attributes(data.projected_bill))
            # The breakdown always prices the full tariff; the sensor's own
            # state follows the configured cost mode. Say plainly whether the
            # two are the same number, so nobody reconciles a difference that
            # is a mode choice rather than an error.
            attrs["breakdown_matches_state"] = (
                self.coordinator.cost_mode == COST_MODE_SCHEDULE_1
            )

        return attrs if attrs else None

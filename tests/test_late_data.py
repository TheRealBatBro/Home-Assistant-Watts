"""Meter data that arrives late, in pieces, or corrected."""

from datetime import datetime, timedelta
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from homeassistant.components.recorder import get_instance
from homeassistant.components.recorder.statistics import statistics_during_period
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.watts_energy.const import DOMAIN
from custom_components.watts_energy.coordinator import DeviceData
from custom_components.watts_energy.sensor import _last_full_day

from .conftest import _iso

STAT_ID = "watts_energy:571313100000000001_consumption"


class FakeMeter:
    """Hourly readings that a test can add to, change and remove."""

    def __init__(self, days_late: int) -> None:
        end = dt_util.start_of_local_day() - timedelta(days=days_late)
        self.end = dt_util.as_utc(end)
        self.hours = {self.end - timedelta(hours=h): 1.0 for h in range(1, 24 * 40)}

    def records(self, device_id, start, end=None):
        return [{"t": _iso(t), "v": v} for t, v in self.hours.items() if t >= start]


async def _setup(hass, meter):
    entry = MockConfigEntry(domain=DOMAIN, data={"client_id": "abc", "client_secret": "s"})
    entry.add_to_hass(hass)
    with patch(
        "custom_components.watts_energy.api.WattsApiClient.async_get_consumptions",
        AsyncMock(side_effect=meter.records),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await async_wait_recording_done(hass)
        yield entry


async def _refresh(hass, entry):
    entry.runtime_data._last_slow_update = None
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    await async_wait_recording_done(hass)


async def _rows(hass):
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period, hass, dt_util.utcnow() - timedelta(days=90), None,
        {STAT_ID}, "hour", None, {"sum", "state"},
    )
    return {dt_util.utc_from_timestamp(r["start"]): r for r in stats[STAT_ID]}


def _assert_matches(rows, meter):
    """Every hour has the meter's value, and the sum rises by exactly that."""
    assert set(rows) == set(meter.hours)
    total = 0.0
    for start in sorted(rows):
        total += meter.hours[start]
        assert rows[start]["state"] == pytest.approx(meter.hours[start])
        assert rows[start]["sum"] == pytest.approx(total)


def _state(hass, suffix):
    return next(s for s in hass.states.async_all("sensor") if s.entity_id.endswith(suffix))


async def test_last_reading_is_kept_when_data_is_late(hass, mock_api):
    # Longer than any month, so the "this month" window cannot hide the problem.
    meter = FakeMeter(days_late=45)
    async for entry in _setup(hass, meter):
        # Once on first setup, once when the statistic already exists (as after a restart).
        for _ in range(2):
            latest = _state(hass, "latest_hourly_reading")
            assert float(latest.state) == 1.0
            assert latest.attributes["hour_start"] == (meter.end - timedelta(hours=1)).isoformat()
            last_day = _state(hass, "last_full_day")
            assert float(last_day.state) in (23.0, 24.0, 25.0)
            expected = dt_util.as_local(meter.end - timedelta(hours=1)).date().isoformat()
            assert last_day.attributes["date"] == expected
            await _refresh(hass, entry)


async def test_late_and_corrected_hours_reach_the_statistic(hass, mock_api):
    meter = FakeMeter(days_late=3)
    late = [meter.end - timedelta(hours=h) for h in range(30, 40)]
    for start in late:
        del meter.hours[start]
    async for entry in _setup(hass, meter):
        _assert_matches(await _rows(hass), meter)

        for start in late:  # the gap is filled
            meter.hours[start] = 2.0
        meter.hours[meter.end - timedelta(hours=100)] = 5.5  # a correction
        meter.hours[meter.end] = 3.0  # and a new hour
        await _refresh(hass, entry)
        _assert_matches(await _rows(hass), meter)


async def test_missing_hours_are_kept_and_nothing_is_rewritten(hass, mock_api):
    meter = FakeMeter(days_late=3)
    async for entry in _setup(hass, meter):
        before = await _rows(hass)
        everything = dict(meter.hours)
        write = "custom_components.watts_energy.statistics.async_add_external_statistics"

        with patch(write) as add:
            await _refresh(hass, entry)
            meter.hours = {}  # the API answers with nothing
            await _refresh(hass, entry)
        add.assert_not_called()

        # A partial answer with one new hour must not drop the hours it left out.
        meter.hours = {meter.end: 4.0}
        await _refresh(hass, entry)
        meter.hours = {**everything, meter.end: 4.0}
        rows = await _rows(hass)
        _assert_matches(rows, meter)
        assert all(rows[t]["sum"] == before[t]["sum"] for t in before)


@pytest.mark.parametrize(("day", "hours"), [((2026, 3, 29), 23), ((2026, 10, 25), 25)])
async def test_full_day_when_the_clock_changes(hass, freezer, day, hours):
    await hass.config.async_set_time_zone("Europe/Copenhagen")
    midnight = datetime(*day, tzinfo=ZoneInfo("Europe/Copenhagen"))
    freezer.move_to(midnight + timedelta(days=3))
    start = dt_util.as_utc(midnight)
    hourly = [(start + timedelta(hours=h), 1.0) for h in range(hours)]
    dev = DeviceData({"id": "1"}, "loc1", hourly=hourly)
    assert _last_full_day(dev) == (midnight.date().isoformat(), float(hours))
    dev.hourly = hourly[:-1]
    assert _last_full_day(dev) is None

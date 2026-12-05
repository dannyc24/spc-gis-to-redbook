"""AWIPS/EDEX Redbook time interpretation.

EDEX does not use a Redbook product's plot-space valid time to build its
``DataTime``.  It reads the WMO DTG, bins that timestamp according to the WMO
ID, and then adds the forecast hour from ``redbookFcstMap.xml``::

    DataTime = floor(wmo_dtg / bin_period) * bin_period
               + bin_offset + forecast_hours

The SPC categorical and hazard products use different bin periods and forecast
hours.  A single narrative issue time therefore produces different CAVE times.
Call :func:`wmo_time_for_data_time` when writing each layer so that all layers
of an outlook day resolve to the same CAVE time.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Dict

_EPOCH = datetime(1970, 1, 1)


@dataclass(frozen=True)
class RedbookTimeMapping:
    """The relevant values from AWIPS ``redbookFcstMap.xml``."""

    bin_period: int = 12 * 3600
    bin_offset: int = 0
    forecast_hours: int = 0


DEFAULT_TIME_MAPPING = RedbookTimeMapping()

#: SPC Redbook IDs and their EDEX binning/forecast-hour rules.
WMO_TIME_MAPPINGS: Dict[str, RedbookTimeMapping] = {
    # Day 1 categorical has a one-hour bin and no forecast-hour offset.
    "PGWE46": RedbookTimeMapping(bin_period=3600),
    # Day 2 categorical also has a one-hour bin, but is a 48-hour forecast.
    "PGWI47": RedbookTimeMapping(bin_period=3600, forecast_hours=48),
}

for _wmo in ("PGNE00", "PENE00", "PWNE00"):
    WMO_TIME_MAPPINGS[_wmo] = RedbookTimeMapping(forecast_hours=24)

for _wmo in ("PGNE02", "PENE02", "PWNE02", "PGNI00"):
    WMO_TIME_MAPPINGS[_wmo] = RedbookTimeMapping(forecast_hours=48)

for _wmo in ("PGWK48", "PZNK00"):
    WMO_TIME_MAPPINGS[_wmo] = RedbookTimeMapping(forecast_hours=72)

for _day in range(4, 9):
    WMO_TIME_MAPPINGS[f"PGNW{_day + 45}"] = RedbookTimeMapping(
        bin_period=24 * 3600,
        bin_offset=12 * 3600,
        forecast_hours=24 * _day,
    )


def _naive_utc(value: datetime) -> datetime:
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.replace(second=0, microsecond=0)


def _epoch_seconds(value: datetime) -> int:
    return int((_naive_utc(value) - _EPOCH).total_seconds())


def _from_epoch_seconds(seconds: int) -> datetime:
    return _EPOCH + timedelta(seconds=seconds)


def time_mapping(wmo: str) -> RedbookTimeMapping:
    """Return the EDEX time rule for ``wmo``, including the default rule."""
    return WMO_TIME_MAPPINGS.get(
        str(wmo).strip().upper(), DEFAULT_TIME_MAPPING
    )


def wmo_time_for_data_time(wmo: str, data_time: datetime) -> datetime:
    """Return the WMO DTG that EDEX maps to ``data_time`` for ``wmo``.

    ``data_time`` is the desired CAVE ``DataTime`` (normally the outlook's
    12Z expiration time).  The returned naive UTC timestamp is suitable for
    both the WMO header and the product-ID block.
    """
    rule = time_mapping(wmo)
    seconds = (
        _epoch_seconds(data_time)
        - rule.forecast_hours * 3600
        - rule.bin_offset
    )
    bucket = (seconds // rule.bin_period) * rule.bin_period
    return _from_epoch_seconds(bucket)


def edex_data_time(wmo: str, wmo_dtg: datetime) -> datetime:
    """Return the ``DataTime`` EDEX computes from a WMO DTG.

    This is the inverse of :func:`wmo_time_for_data_time` and is useful for
    checking generated products and for regression tests.
    """
    rule = time_mapping(wmo)
    seconds = _epoch_seconds(wmo_dtg)
    binned = (seconds // rule.bin_period) * rule.bin_period + rule.bin_offset
    return _from_epoch_seconds(binned + rule.forecast_hours * 3600)

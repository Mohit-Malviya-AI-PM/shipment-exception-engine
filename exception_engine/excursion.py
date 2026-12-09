"""Temperature excursion detection and mean kinetic temperature (MKT).

An excursion is a contiguous run of readings outside the labeled range. Its duration runs from
the first out-of-range reading to the first reading back in range (or the last reading if it never
recovers). Gaps in the sensor stream longer than max_gap are reported separately, because a gap
means we cannot prove the product stayed in range.

MKT (USP <1079>) collapses a fluctuating temperature history into one Arrhenius-weighted value:
    MKT_K = (dH/R) / -ln( (1/n) * sum(exp(-(dH/R) / T_i)) ),  T_i in Kelvin
With dH = 83.144 kJ/mol, dH/R is about 10,000 K. MKT never hides a single excursion: it is a
companion metric for QA disposition, not a replacement for the excursion rule.
"""
from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import datetime, timedelta

from .models import SensorReading

DH_OVER_R = 10_000.0  # Kelvin


@dataclass
class Excursion:
    start: datetime
    end: datetime
    minutes: float
    peak_c: float
    recovered: bool


@dataclass
class DataGap:
    start: datetime
    end: datetime
    minutes: float


def find_excursions(readings: list[SensorReading], tmin: float, tmax: float) -> list[Excursion]:
    out: list[Excursion] = []
    start, peak = None, None
    for r in sorted(readings, key=lambda x: x.ts):
        outside = r.temp_c < tmin or r.temp_c > tmax
        if outside and start is None:
            start, peak = r.ts, r.temp_c
        elif outside:
            peak = max(peak, r.temp_c) if r.temp_c > tmax else min(peak, r.temp_c)
        elif start is not None:
            out.append(Excursion(start, r.ts, (r.ts - start).total_seconds() / 60, peak, True))
            start = None
    if start is not None:
        last = max(readings, key=lambda x: x.ts).ts
        out.append(Excursion(start, last, (last - start).total_seconds() / 60, peak, False))
    return out


def find_gaps(readings: list[SensorReading], max_gap: timedelta) -> list[DataGap]:
    rs = sorted(readings, key=lambda x: x.ts)
    return [DataGap(a.ts, b.ts, (b.ts - a.ts).total_seconds() / 60)
            for a, b in zip(rs, rs[1:]) if b.ts - a.ts > max_gap]


def mkt_c(temps_c: list[float], dh_over_r: float = DH_OVER_R) -> float:
    if not temps_c:
        raise ValueError("MKT needs at least one reading")
    mean = sum(math.exp(-dh_over_r / (t + 273.15)) for t in temps_c) / len(temps_c)
    return dh_over_r / -math.log(mean) - 273.15

"""Pure helpers for normalising timestamps, bucketing half-hourly data, and
computing the summary stats the tools return. No I/O, fully unit-testable."""

from __future__ import annotations

import bisect
import re
from datetime import date, datetime, time, timedelta, timezone
from decimal import ROUND_HALF_EVEN, Decimal
from typing import Any
from zoneinfo import ZoneInfo

# UK bills, tariff windows and "days" are all local: through BST a UTC day
# runs 01:00-01:00 local, so bucketing in UTC silently disagrees with every
# figure the customer can check. Timestamps go to Octopus in UTC; buckets and
# their labels are Europe/London.
LONDON = ZoneInfo("Europe/London")

_DATE_ONLY = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def parse_dt(value: str) -> datetime:
    """Parse an ISO-8601 timestamp (with ``Z`` or an offset) into aware UTC."""
    s = (value or "").strip()
    if s.endswith("Z") or s.endswith("z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def fmt_z(dt: datetime) -> str:
    """Format an aware datetime as a UTC ``Z`` timestamp."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def fmt_local(dt: datetime) -> str:
    """Format an aware datetime in UK local time, with its offset."""
    return dt.astimezone(LONDON).isoformat(timespec="seconds")


def to_utc_z(value: str, end_of_day: bool = False) -> str:
    """Normalise a period bound to an ISO-8601 UTC ``Z`` string.

    A bare date (``2026-08-01``) means UK local midnight, which is what a
    customer means by "1 August" and what their bill buckets by -- so it
    becomes ``2026-07-31T23:00:00Z`` in summer. ``end_of_day`` moves a bare
    date to the following midnight, so ``period_to=2026-08-31`` covers the
    whole of the 31st.
    """
    s = (value or "").strip()
    if not s:
        raise ValueError("period bounds are required (ISO-8601 UTC, or YYYY-MM-DD)")
    if _DATE_ONLY.match(s):
        local = datetime.fromisoformat(s).replace(tzinfo=LONDON)
        if end_of_day:
            naive = local.replace(tzinfo=None) + timedelta(days=1)
            local = naive.replace(tzinfo=LONDON)
        return fmt_z(local)
    try:
        return fmt_z(parse_dt(s))
    except ValueError as exc:
        raise ValueError(
            f"{s!r} is not a date or timestamp. Use YYYY-MM-DD (UK local) or "
            "ISO-8601 UTC like 2026-08-01T00:00:00Z."
        ) from exc


def seconds_until_next_publish(hour: int = 16, floor: int = 300) -> int:
    """Seconds until the next Agile publish (about 4pm UK local).

    Next-day Agile and Agile Outgoing rates land between 4pm and 8pm, so a
    cache holding a forward-looking window should expire around then rather
    than sitting on yesterday's answer for a day.
    """
    now = datetime.now(LONDON)
    target = now.replace(hour=hour, minute=0, second=0, microsecond=0)
    if target <= now:
        naive = target.replace(tzinfo=None) + timedelta(days=1)
        target = naive.replace(tzinfo=LONDON)
    delta = target.astimezone(timezone.utc) - now.astimezone(timezone.utc)
    return max(floor, int(delta.total_seconds()))


def normalise_period(period_from: str, period_to: str) -> tuple[str, str]:
    """Both period bounds as UTC ``Z`` strings, validated before any request.

    Catches reversed and unparseable ranges here rather than spending a round
    trip to have Octopus reject them with a message about the wrong field.
    """
    start = to_utc_z(period_from)
    end = to_utc_z(period_to, end_of_day=True)
    if parse_dt(start) >= parse_dt(end):
        raise ValueError(
            f"period_from ({start}) must be before period_to ({end})."
        )
    return start, end


def bucket_start(dt: datetime, group_by: str) -> datetime:
    """Floor a timestamp to the start of its bucket, in UK local time."""
    local = dt.astimezone(LONDON)
    if group_by == "half_hour":
        minute = 0 if local.minute < 30 else 30
        return local.replace(minute=minute, second=0, microsecond=0)
    if group_by == "hour":
        return local.replace(minute=0, second=0, microsecond=0)
    if group_by == "day":
        return local.replace(hour=0, minute=0, second=0, microsecond=0)
    if group_by == "week":
        start = local.replace(hour=0, minute=0, second=0, microsecond=0)
        return start - timedelta(days=start.weekday())  # Monday
    if group_by == "month":
        return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    raise ValueError(f"unsupported group_by: {group_by}")


def bucket_end(start: datetime, group_by: str) -> datetime:
    """The nominal end of a bucket given its start.

    Day, week and month advance in local wall time, so the clocks-change days
    are correctly 23 and 25 hours long rather than a fixed 24.
    """
    if group_by == "half_hour":
        return start + timedelta(minutes=30)
    if group_by == "hour":
        return start + timedelta(hours=1)
    naive = start.astimezone(LONDON).replace(tzinfo=None)
    if group_by == "day":
        naive += timedelta(days=1)
    elif group_by == "week":
        naive += timedelta(days=7)
    elif group_by == "month":
        year, month = naive.year, naive.month + 1
        if month == 13:
            month, year = 1, year + 1
        naive = naive.replace(year=year, month=month)
    else:
        raise ValueError(f"unsupported group_by: {group_by}")
    return naive.replace(tzinfo=LONDON)


def summarize(
    rows: list[dict[str, Any]],
    period_from: str,
    period_to: str,
    group_by: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Aggregate half-hourly rows into ``group_by`` buckets and compute stats.

    Buckets are UK local (Europe/London), so a "day" is the day the bill
    charges for, and series timestamps carry their offset. Returns
    ``(series, stats)`` where each entry is ``{start, end, value}`` and stats
    carry totals, min/max/mean, the peak slot, and the count of missing
    half-hour intervals in the requested range.
    """
    values = [float(r["consumption"]) for r in rows]
    n = len(values)
    total = sum(values)

    buckets: dict[datetime, float] = {}
    for r in rows:
        key = bucket_start(parse_dt(r["interval_start"]), group_by)
        buckets[key] = buckets.get(key, 0.0) + float(r["consumption"])

    series = [
        {
            "start": fmt_local(key),
            "end": fmt_local(bucket_end(key, group_by)),
            "value": round(buckets[key], 3),
        }
        for key in sorted(buckets)
    ]

    if n:
        peak = max(rows, key=lambda r: float(r["consumption"]))
        try:
            expected = int(
                round((parse_dt(period_to) - parse_dt(period_from)) / timedelta(minutes=30))
            )
        except Exception:
            expected = n
        stats = {
            "total": round(total, 3),
            "mean": round(total / n, 3),
            "min": round(min(values), 3),
            "max": round(max(values), 3),
            "n": n,
            "peak_period": fmt_local(parse_dt(peak["interval_start"])),
            "missing_intervals": max(0, expected - n),
        }
    else:
        stats = {
            "total": 0.0,
            "mean": None,
            "min": None,
            "max": None,
            "n": 0,
            "peak_period": None,
            "missing_intervals": 0,
        }
    return series, stats


def parse_tariff_code(tariff_code: str) -> dict[str, str | None]:
    """Split a tariff code into its parts.

    ``E-1R-AGILE-18-02-21-C`` -> fuel ``E``, registers ``1R``,
    product ``AGILE-18-02-21``, region ``C``.
    """
    parts = (tariff_code or "").split("-")
    if len(parts) < 4:
        return {"fuel": None, "registers": None, "product_code": None, "region": None}
    return {
        "fuel": parts[0],
        "registers": parts[1],
        "product_code": "-".join(parts[2:-1]),
        "region": parts[-1],
    }


def fuel_from_tariff(tariff_code: str) -> str:
    """``E-`` tariffs are electricity, anything else is treated as gas."""
    return "electricity" if (tariff_code or "").startswith("E-") else "gas"


def tariff_path(fuel: str) -> str:
    """The REST path segment for a fuel's tariffs."""
    return "electricity-tariffs" if fuel == "electricity" else "gas-tariffs"


# --- Billing-accurate cost (spec §1.2) ----------------------------------
#
# Octopus bills each half-hour by rounding the interval's consumption to
# 0.01 kWh (banker's rounding) and pricing it at the *exc-VAT* unit rate.
# Those costs are then summed at full precision: rounding each half-hour to a
# whole penny biases the total upwards by ~1% at typical domestic usage
# (~10p per interval, so the fractional pence do not cancel). Only the period
# totals are rounded -- unit cost to the penny, then the standing charge, then
# VAT on their sum at the rate in force on the supply date. bill_cost()
# implements exactly that, in Decimal, so totals line up with the invoice
# rather than with a rounding artefact.

_KWH_CENT = Decimal("0.01")
_COST_PRECISION = Decimal("0.0001")  # pence; kept sub-penny until the total
_ONE_PENCE = Decimal("1")
_SECONDS_PER_DAY = Decimal("86400")

# --- VAT on domestic fuel and power --------------------------------------
#
# The reduced rate is 5%. Domestic *electricity* is zero-rated from
# 1 Oct 2026 to 31 Mar 2027 inclusive (temporary relief; gas stays at 5%).
# Periods are [start, end) on the UK-local supply date. When a relief is
# extended or a new one announced, add it here -- nothing else changes.
#
# The rate comes from this calendar, not from the feed's inc/exc pair: when
# the cut started Octopus restated its open-ended rate records in place, so a
# standing charge valid from April 2026 now reads value_inc_vat ==
# value_exc_vat even though April-September were billed at 5%. Inferring VAT
# from the feed would underbill those months. Disagreements are reported in
# the notes instead (see _feed_vat_note).
_VAT_STANDARD = Decimal("0.05")
_VAT_RELIEF: dict[str, list[tuple[date, date, Decimal]]] = {
    "electricity": [(date(2026, 10, 1), date(2027, 4, 1), Decimal("0"))],
    "gas": [],
}
_VAT_TOLERANCE = Decimal("0.0005")  # 0.05pp: published figures are rounded


def vat_rate(fuel: str, day: date) -> Decimal:
    """Domestic VAT rate for ``fuel`` supplied on UK-local ``day``."""
    for start, end, rate in _VAT_RELIEF.get(fuel, []):
        if start <= day < end:
            return rate
    return _VAT_STANDARD


def vat_rate_at(fuel: str, when: datetime) -> Decimal:
    """Domestic VAT rate for ``fuel`` supplied at instant ``when`` (aware)."""
    return vat_rate(fuel, when.astimezone(LONDON).date())


def _vat_segments(
    fuel: str, lo: datetime, hi: datetime
) -> list[tuple[datetime, datetime, Decimal]]:
    """Split ``[lo, hi)`` where the VAT rate changes (at UK-local midnight)."""
    cuts = set()
    for start, end, _rate in _VAT_RELIEF.get(fuel, []):
        for d in (start, end):
            t = datetime.combine(d, time(0), tzinfo=LONDON).astimezone(timezone.utc)
            if lo < t < hi:
                cuts.add(t)
    edges = [lo, *sorted(cuts), hi]
    return [(a, b, vat_rate_at(fuel, a)) for a, b in zip(edges, edges[1:]) if a < b]


def _dec(value: Any) -> Decimal:
    """Decimal from int/float/str via str(), so 0.1 and 25.1251 stay exact."""
    return value if isinstance(value, Decimal) else Decimal(str(value))


def m3_to_kwh_factor(calorific_value: float | Decimal = 39.5) -> float:
    """kWh per m3 of gas: ``CV x 1.02264 / 3.6`` (spec §1.2).

    A calorific value of 39.5 MJ/m3 -- typical for the UK grid -- gives
    ~11.22 kWh/m3. The exact figure varies by region and period and is
    printed on the gas bill; pass it when you have it.
    """
    return float(_dec(calorific_value) * Decimal("1.02264") / Decimal("3.6"))


def _billing_index(
    rates: list[dict[str, Any]],
) -> dict[str, list[tuple[datetime, datetime | None, Decimal]]]:
    """Index exc-VAT unit rates as ``{payment_method: [(valid_from, valid_to, value)]}``."""
    methods: dict[str, list[tuple[datetime, datetime | None, Decimal]]] = {}
    for r in rates:
        value = r.get("value_exc_vat")
        if value is None or not r.get("valid_from"):
            continue
        pm = (r.get("payment_method") or "").strip().upper()
        methods.setdefault(pm, []).append(
            (
                parse_dt(r["valid_from"]),
                parse_dt(r["valid_to"]) if r.get("valid_to") else None,
                _dec(value),
            )
        )
    for entries in methods.values():
        entries.sort(key=lambda e: e[0])
    return methods


def _billing_rate_at(
    methods: dict[str, list[tuple[datetime, datetime | None, Decimal]]],
    starts_by_pm: dict[str, list[datetime]],
    when: datetime,
    pm: str | None,
) -> tuple[Decimal | None, str | None]:
    """Exc-VAT rate covering ``when`` plus the tier it came from.

    Tier preference mirrors the GBP estimator: the requested payment method,
    then a payment-method-free rate, then the highest other rate (so costs
    are never understated when the method is unpinned).
    """

    def covering(entries: list, starts: list[datetime]) -> Decimal | None:
        i = bisect.bisect_right(starts, when) - 1
        while i >= 0:
            _vf, vt, value = entries[i]
            if vt is None or vt > when:
                return value
            i -= 1
        return None

    if pm:
        value = covering(methods.get(pm, []), starts_by_pm.get(pm, []))
        if value is not None:
            return value, "exact"
    value = covering(methods.get("", []), starts_by_pm.get("", []))
    if value is not None:
        return value, "single"
    best: Decimal | None = None
    for method, entries in methods.items():
        if method in ("", pm):
            continue
        value = covering(entries, starts_by_pm[method])
        if value is not None and (best is None or value > best):
            best = value
    if best is not None:
        return best, "fallback"
    return None, None


def sc_value_exc_vat(row: dict[str, Any], fuel: str = "electricity") -> Decimal | None:
    """Ex-VAT pence/day from a standing-charge row.

    The REST endpoint returns ``value_exc_vat`` and ``value_inc_vat`` (never a
    bare ``value`` -- reading that key is what made every standing charge look
    like zero). ``value`` is still accepted last, for older payloads. An
    inc-VAT-only row is backed out at the rate in force when it starts.
    """
    if row.get("value_exc_vat") is not None:
        return _dec(row["value_exc_vat"])
    if row.get("value_inc_vat") is not None:
        rate = (
            vat_rate_at(fuel, parse_dt(row["valid_from"]))
            if row.get("valid_from")
            else _VAT_STANDARD
        )
        return _dec(row["value_inc_vat"]) / (1 + rate)
    if row.get("value") is not None:
        return _dec(row["value"])
    return None


def sc_pence_for_period(
    sc_rows: list[dict[str, Any]] | None,
    period_from: str,
    period_to: str,
    pm: str | None = None,
    fuel: str = "electricity",
) -> tuple[Decimal, str | None, str | None]:
    """Standing charge for ``[period_from, period_to)`` in **ex-VAT pence**.

    API rows are per-day values weighted by their overlap with the period and
    filtered by payment method the same way unit rates are: the requested
    method, else rows carrying no method, else the dearest other method.

    The published charge is the only source: nothing here is configurable.
    A tariff that publishes none contributes zero pence and says so in the
    note, rather than quietly inventing a figure.

    Returns ``(pence_exc_vat, note, source)`` with source ``"api"`` or
    ``None`` when the tariff publishes no standing charge at all.
    """
    lo, hi = parse_dt(period_from), parse_dt(period_to)
    groups: dict[str, Decimal] = {}
    for row in sc_rows or []:
        value = sc_value_exc_vat(row, fuel)
        if value is None:
            continue
        vf = parse_dt(row["valid_from"]) if row.get("valid_from") else lo
        vt = parse_dt(row["valid_to"]) if row.get("valid_to") else hi
        overlap_days = max(
            Decimal("0"),
            _dec((min(hi, vt) - max(lo, vf)).total_seconds()) / _SECONDS_PER_DAY,
        )
        if overlap_days <= 0:
            continue
        key = (row.get("payment_method") or "").strip().upper()
        groups[key] = groups.get(key, Decimal("0")) + value * overlap_days

    note: str | None = None
    chosen: Decimal | None = None
    if pm and groups.get(pm):
        chosen = groups[pm]
    elif groups.get(""):
        chosen = groups[""]
    else:
        priced = [(k, v) for k, v in groups.items() if v > 0]
        if priced:
            method, chosen = max(priced, key=lambda kv: kv[1])
            note = (
                f"No standing charge published for payment method {pm}; used the "
                f"{method or 'unlabelled'} one instead."
                if pm
                else "The tariff publishes a standing charge per payment method and "
                "none was pinned; the highest was used (conservative)."
            )
    if chosen:
        return chosen, note, "api"
    return (
        Decimal("0"),
        "This tariff publishes no standing charge for the period, so none is "
        "included in the total. If your bill shows one, the total is that much low.",
        None,
    )


def sc_staleness_note(
    sc_rows: list[dict[str, Any]] | None,
    period_from: str,
    max_age_days: int = 730,
) -> str | None:
    """Warn when the standing charge covering the period was published years ago.

    Some products carry a placeholder the feed never refreshes -- Agile's
    region-A charge is still the 20p/day row dated 2017 -- which makes the
    tariff look cheaper than it bills. The figure is reported as published;
    this just says how old it is.
    """
    lo = parse_dt(period_from)
    published: datetime | None = None
    for row in sc_rows or []:
        value = sc_value_exc_vat(row)
        if not value or not row.get("valid_from"):
            continue
        vf = parse_dt(row["valid_from"])
        vt = parse_dt(row["valid_to"]) if row.get("valid_to") else None
        if vf <= lo and (vt is None or vt > lo):
            published = vf if published is None else max(published, vf)
    if published is None:
        return None
    age_days = (lo - published).days
    if age_days <= max_age_days:
        return None
    return (
        f"The standing charge used here was last published on "
        f"{published.date().isoformat()} ({age_days // 365} years before this "
        "period) and may not be what the tariff actually bills."
    )


def rate_bands(kwh_by_rate: dict[Decimal, Decimal]) -> dict[str, Any] | None:
    """How a tariff's rates actually applied to this consumption.

    ``None`` for a single-rate tariff. For a time-of-use one it reports the
    share of kWh that landed in the cheapest band, which is the number that
    decides whether the tariff is worth switching to -- an unweighted average
    of the published rates says nothing about when the energy was used.
    """
    if len(kwh_by_rate) < 2:
        return None
    total = sum(kwh_by_rate.values())
    if not total:
        return None
    lo, hi = min(kwh_by_rate), max(kwh_by_rate)
    band = lo + Decimal("0.5")  # within half a penny of the cheapest rate
    cheapest_kwh = sum(v for k, v in kwh_by_rate.items() if k <= band)
    return {
        "distinct_rates": len(kwh_by_rate),
        "min_p_kwh_exc_vat": round(float(lo), 4),
        "max_p_kwh_exc_vat": round(float(hi), 4),
        "kwh_in_cheapest_band": round(float(cheapest_kwh), 3),
        "share_in_cheapest_band": round(float(cheapest_kwh / total), 4),
    }


def sc_pence_inc_vat_for_period(
    sc_rows: list[dict[str, Any]] | None,
    period_from: str,
    period_to: str,
    pm: str | None = None,
    fuel: str = "electricity",
) -> tuple[Decimal, str | None, str | None]:
    """Like ``sc_pence_for_period`` but inc VAT, at the rate for each supply date."""
    total = Decimal("0")
    note: str | None = None
    source: str | None = None
    for a, b, rate in _vat_segments(fuel, parse_dt(period_from), parse_dt(period_to)):
        exc, n, src = sc_pence_for_period(sc_rows, a.isoformat(), b.isoformat(), pm, fuel)
        total += exc * (1 + rate)
        note = note or n
        source = source or src
    return total, note, source


def _feed_vat_note(
    fuel: str,
    rows: list[dict[str, Any]],
    lo: datetime,
    hi: datetime,
) -> str | None:
    """Say so when the feed's inc/exc pair disagrees with the statutory rate.

    Each row overlapping ``[lo, hi)`` is checked at the start of its overlap.
    Known causes: Octopus restating open-ended records in place when a VAT
    change starts (so months before it read as the new rate), and Tracker
    standing charges published with inc == exc. The total always uses the
    statutory rate; this only makes the disagreement visible.
    """
    seen: set[tuple[str, str]] = set()
    for row in rows:
        exc, inc = row.get("value_exc_vat"), row.get("value_inc_vat")
        if exc is None or inc is None or not row.get("valid_from"):
            continue
        exc_d = _dec(exc)
        if exc_d <= 0:
            continue
        vf = parse_dt(row["valid_from"])
        vt = parse_dt(row["valid_to"]) if row.get("valid_to") else hi
        start = max(lo, vf)
        if start >= min(hi, vt):
            continue
        statutory = vat_rate_at(fuel, start)
        implied = _dec(inc) / exc_d - 1
        if abs(implied - statutory) > _VAT_TOLERANCE:
            seen.add((f"{float(implied) * 100:.1f}", f"{float(statutory) * 100:g}"))
    if not seen:
        return None
    pairs = ", ".join(f"{i}% where {s}% applies" for i, s in sorted(seen))
    return (
        "Some published inc-VAT figures for this period imply a VAT rate that "
        f"differs from the statutory one ({pairs}). The total uses the statutory "
        "rate on each supply date, applied to the exc-VAT figures."
    )


def bill_cost(
    rows: list[dict[str, Any]],
    rates: list[dict[str, Any]],
    period_from: str,
    period_to: str,
    pm: str | None = None,
    sc_rows: list[dict[str, Any]] | None = None,
    fuel: str = "electricity",
) -> dict[str, Any]:
    """Billing-accurate cost of ``rows`` priced at ``rates`` (spec §1.2).

    Per half-hour: consumption rounded to 0.01 kWh (half-even), priced at the
    exc-VAT unit rate, kept to 0.0001p. The period's unit cost is then rounded
    to the penny, the standing charge added (also ex-VAT), and VAT applied
    once to the sum at the domestic rate for ``fuel`` on the supply date
    (see ``vat_rate``). A period that straddles a VAT change is split at the
    change and each part is rounded and taxed on its own, as a bill would.

    Returns a breakdown dict (pence as ints, ``total_gbp`` rounded to 2 dp)
    plus ``unpriced_kwh``, ``sc_source`` and a ``notes`` list. Returns
    ``{"error": "no_rates" | "no_priced_intervals", ...}`` when nothing can
    be priced.
    """
    methods = _billing_index(rates)
    if not methods:
        return {
            "error": "no_rates",
            "message": (
                "The tariff returned no unit rates with an exc-VAT value; "
                "cannot price consumption."
            ),
        }
    starts_by_pm = {m: [e[0] for e in entries] for m, entries in methods.items()}

    lo, hi = parse_dt(period_from), parse_dt(period_to)
    segments = _vat_segments(fuel, lo, hi)
    seg_starts = [s[0] for s in segments]
    seg_unit_exact = [Decimal("0")] * len(segments)

    unit_pence_exact = Decimal("0")
    billed_kwh = Decimal("0")
    kwh_by_rate: dict[Decimal, Decimal] = {}
    total_kwh = 0.0
    unpriced_kwh = 0.0
    priced_intervals = 0
    used_fallback = False
    notes: list[str] = []
    for r in rows:
        kwh = float(r["consumption"])
        when = parse_dt(r["interval_start"])
        total_kwh += kwh
        value, tier = _billing_rate_at(methods, starts_by_pm, when, pm)
        if value is None:
            unpriced_kwh += kwh
            continue
        if tier == "fallback":
            used_fallback = True
        kwh_billed = _dec(kwh).quantize(_KWH_CENT, rounding=ROUND_HALF_EVEN)
        billed_kwh += kwh_billed
        kwh_by_rate[value] = kwh_by_rate.get(value, Decimal("0")) + kwh_billed
        cost = (kwh_billed * value).quantize(_COST_PRECISION, rounding=ROUND_HALF_EVEN)
        unit_pence_exact += cost
        seg = max(0, bisect.bisect_right(seg_starts, when) - 1)
        seg_unit_exact[seg] += cost
        priced_intervals += 1
    if rows and not priced_intervals:
        return {
            "error": "no_priced_intervals",
            "message": "No consumption interval fell inside a rate's validity window.",
        }

    sc_source: str | None = None
    seg_sc_exact: list[Decimal] = []
    for a, b, _rate in segments:
        sc_exact, sc_note, src = sc_pence_for_period(
            sc_rows, a.isoformat(), b.isoformat(), pm, fuel
        )
        seg_sc_exact.append(sc_exact)
        if sc_note and sc_note not in notes:
            notes.append(sc_note)
        sc_source = sc_source or src
    if sc_source == "api":
        stale = sc_staleness_note(sc_rows, period_from)
        if stale:
            notes.append(stale)
    feed_note = _feed_vat_note(fuel, list(rates) + list(sc_rows or []), lo, hi)
    if feed_note:
        notes.append(feed_note)
    if unpriced_kwh:
        notes.append(
            f"{round(unpriced_kwh, 3)} kWh had no matching rate and are "
            "excluded from the total."
        )
    if used_fallback:
        if pm:
            notes.append(
                f"Part of the period has no rate for payment method {pm}; "
                "the available rate was used instead."
            )
        else:
            notes.append(
                "The tariff has multiple payment-method rates and no payment "
                "method was pinned; the highest rate was used (conservative)."
            )

    def pence(x: Decimal) -> int:
        return int(x.quantize(_ONE_PENCE, rounding=ROUND_HALF_EVEN))

    unit_pence = sc_pence = vat = 0
    vat_segments: list[dict[str, Any]] = []
    for (a, b, rate), u_exact, s_exact in zip(segments, seg_unit_exact, seg_sc_exact):
        u, s = pence(u_exact), pence(s_exact)
        v = pence(_dec(u + s) * rate)
        unit_pence += u
        sc_pence += s
        vat += v
        vat_segments.append(
            {
                "from": a.isoformat().replace("+00:00", "Z"),
                "to": b.isoformat().replace("+00:00", "Z"),
                "vat_rate_pct": float(rate * 100),
                "subtotal_ex_vat_pence": u + s,
                "vat_pence": v,
            }
        )
    subtotal = unit_pence + sc_pence
    total = subtotal + vat
    rates_used = {seg["vat_rate_pct"] for seg in vat_segments}
    if len(vat_segments) > 1:
        notes.append(
            "The VAT rate changes during this period, so each part was rounded "
            "and taxed at its own rate (see vat_segments)."
        )
    return {
        "total_kwh": round(total_kwh, 3),
        "billed_kwh": float(billed_kwh),
        "rate_bands": rate_bands(kwh_by_rate),
        "effective_p_kwh_exc_vat": (
            round(float(unit_pence_exact / billed_kwh), 4) if billed_kwh else None
        ),
        "unit_cost_pence": unit_pence,
        "standing_charge_pence": sc_pence,
        "subtotal_ex_vat_pence": subtotal,
        "vat_pence": vat,
        "vat_rate_pct": rates_used.pop() if len(rates_used) == 1 else None,
        "vat_segments": vat_segments if len(vat_segments) > 1 else None,
        "total_inc_vat_pence": total,
        "total_gbp": round(total / 100, 2),
        "sc_source": sc_source,
        "unpriced_kwh": round(unpriced_kwh, 3),
        "notes": notes,
    }

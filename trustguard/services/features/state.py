"""Per-member behavioural state and its transitions.

The state is a plain JSON-serializable dict so the same object can live in a
Python dict (offline replay) or as one Redis value (online scoring). All
mutation happens in the pure functions below, which both state backends call.
That is what guarantees the online and offline feature values agree.

Layout (short keys keep the Redis value small)
    v      schema version
    n      total transactions seen
    first  epoch of first transaction seen
    last   epoch of latest transaction seen
    ev     recent events, ascending by time: [ts, amount, channel_code, type_code]
           kept for 7 days (velocity, channel switching, deposits)
    amt    rolling 90-day stats of outgoing amounts:
           {"a": [count, sum, sum_sq], "d": [[day, count, sum, sum_sq], ...]}
    mcc    same structure per merchant category code
    hr     24 counters: transactions by local hour of day
    mer    merchant_id -> epoch first seen (most recent 600 merchants)
    ch     channel -> count
    geo    [lat, lon, ts] of the latest in-person transaction
    cells  0.1 degree grid cell -> in-person transaction count (learned home)
    lh     learned home [lat, lon], present once enough in-person history exists
    home   declared home [lat, lon]
    joined epoch the member joined the institution
    pe     profile events: {"email"|"phone"|"address"|"pw": epoch of latest}
    chk    recent check deposits: [ts, amount, drawer_token], kept 30 days
    pd     last day index on which per-MCC stats were pruned
"""

from __future__ import annotations

from bisect import insort
from typing import Any

MemberState = dict[str, Any]

STATE_VERSION = 1

CHANNEL_CODE = {"pos": 0, "online": 1, "mobile_app": 2, "branch": 3, "atm": 4, "phone": 5}
TYPE_CODE = {"card_present": 0, "card_not_present": 1, "ach": 2, "wire": 3, "p2p": 4,
             "atm": 5, "check_deposit": 6, "bill_pay": 7}
TYPE_CNP = TYPE_CODE["card_not_present"]
TYPE_CHECK_DEPOSIT = TYPE_CODE["check_deposit"]

# A transaction is "in person" when the card or the member was physically
# present. Only these anchor the travel-speed check: comparing the location of
# an online merchant with a gas station would flag every web purchase.
PHYSICAL_TYPES = frozenset({"card_present", "atm"})
PHYSICAL_CHANNELS = frozenset({"pos", "atm", "branch"})

DAY = 86_400
EVENT_RETENTION_S = 7 * DAY
STATS_WINDOW_DAYS = 90
CHECK_RETENTION_S = 30 * DAY
MAX_EVENTS = 2_000
MAX_MERCHANTS = 600
MAX_CHECKS = 100
MAX_GEO_CELLS = 40
LEARNED_HOME_MIN_TXNS = 10

PROFILE_EVENT_KEY = {
    "email_changed": "email",
    "phone_changed": "phone",
    "address_changed": "address",
    "password_reset": "pw",
}


def new_member_state() -> MemberState:
    return {
        "v": STATE_VERSION, "n": 0, "ev": [],
        "amt": {"a": [0, 0.0, 0.0], "d": []},
        "mcc": {}, "hr": [0] * 24, "mer": {}, "ch": {}, "cells": {}, "pe": {}, "chk": [],
    }


def is_physical(txn_type: str, channel: str) -> bool:
    return txn_type in PHYSICAL_TYPES or channel in PHYSICAL_CHANNELS


# ---------------------------------------------------------------------------
# Rolling 90-day amount statistics
# ---------------------------------------------------------------------------


def _new_agg() -> dict[str, list]:
    return {"a": [0, 0.0, 0.0], "d": []}


def _evict(agg: dict[str, list], day: int) -> None:
    """Drop day buckets older than the window and subtract them from the totals."""
    d, a = agg["d"], agg["a"]
    lo = day - STATS_WINDOW_DAYS
    drop = 0
    for b in d:
        if b[0] >= lo:
            break
        a[0] -= b[1]
        a[1] -= b[2]
        a[2] -= b[3]
        drop += 1
    if drop:
        del d[:drop]


def _bucket_add(agg: dict[str, list], day: int, amount: float) -> None:
    d, a = agg["d"], agg["a"]
    if d and day < d[-1][0] - STATS_WINDOW_DAYS:
        return  # a very late arrival that is already outside the window
    if d and day > d[-1][0]:
        _evict(agg, day)
    sq = amount * amount
    if d and d[-1][0] == day:
        b = d[-1]
        b[1] += 1
        b[2] += amount
        b[3] += sq
    elif not d or d[-1][0] < day:
        d.append([day, 1, amount, sq])
    else:
        # Out-of-order arrival for an earlier day inside the window.
        for b in d:
            if b[0] == day:
                b[1] += 1
                b[2] += amount
                b[3] += sq
                break
        else:
            insort(d, [day, 1, amount, sq])
    a[0] += 1
    a[1] += amount
    a[2] += sq


def window_stats(agg: dict[str, list], day: int) -> tuple[int, float, float]:
    """(count, sum, sum of squares) over [day - 90, day], without mutating the state.

    Buckets that fell out of the window since the last write sit at the front of
    the list, and buckets from the future (possible only when replaying a late
    arrival) sit at the back, so both corrections stop after a step or two.
    """
    n, s, ss = agg["a"]
    lo = day - STATS_WINDOW_DAYS
    d = agg["d"]
    for b in d:
        if b[0] >= lo:
            break
        n -= b[1]
        s -= b[2]
        ss -= b[3]
    for b in reversed(d):
        if b[0] <= day:
            break
        n -= b[1]
        s -= b[2]
        ss -= b[3]
    return n, s, ss


# ---------------------------------------------------------------------------
# Transitions
# ---------------------------------------------------------------------------


def _update_learned_home(st: MemberState, lat: float, lon: float) -> None:
    cells = st["cells"]
    key = f"{round(lat, 1)}|{round(lon, 1)}"
    cells[key] = cells.get(key, 0) + 1
    if len(cells) > MAX_GEO_CELLS:
        del cells[min(cells, key=cells.get)]  # type: ignore[arg-type]
    best = max(cells, key=cells.get)  # type: ignore[arg-type]
    if cells[best] >= LEARNED_HOME_MIN_TXNS:
        la, lo = best.split("|")
        st["lh"] = [float(la), float(lo)]


def update_member_state(st: MemberState, fi: Any) -> None:
    """Fold one transaction into the member's state. `fi` is a FeatureInput."""
    ts = fi.ts
    ev = st["ev"]
    rec = [ts, fi.amount, CHANNEL_CODE[fi.channel], TYPE_CODE[fi.txn_type]]
    if ev and ts < ev[-1][0]:
        insort(ev, rec)  # late arrival: keep the list ordered by time
    else:
        ev.append(rec)
    cutoff = ev[-1][0] - EVENT_RETENTION_S
    drop = 0
    for e in ev:
        if e[0] >= cutoff:
            break
        drop += 1
    if len(ev) - drop > MAX_EVENTS:
        drop = len(ev) - MAX_EVENTS
    if drop:
        del ev[:drop]

    st["n"] += 1
    st["hr"][fi.local_hour] += 1
    if "first" not in st or ts < st["first"]:
        st["first"] = ts
    if ts > st.get("last", 0):
        st["last"] = ts

    day = int(ts // DAY)
    if fi.direction == "debit":
        _bucket_add(st["amt"], day, fi.amount)
        if fi.mcc:
            agg = st["mcc"].get(fi.mcc)
            if agg is None:
                agg = st["mcc"][fi.mcc] = _new_agg()
            _bucket_add(agg, day, fi.amount)
    if st.get("pd") != day:
        # Once a day per member: forget categories with nothing left in the window.
        st["pd"] = day
        stale = []
        for code, agg in st["mcc"].items():
            _evict(agg, day)
            if not agg["d"]:
                stale.append(code)
        for code in stale:
            del st["mcc"][code]

    if fi.merchant_id:
        mer = st["mer"]
        if fi.merchant_id not in mer:
            mer[fi.merchant_id] = ts
            if len(mer) > MAX_MERCHANTS:
                del mer[next(iter(mer))]

    ch = st["ch"]
    ch[fi.channel] = ch.get(fi.channel, 0) + 1

    if fi.geo_lat is not None and is_physical(fi.txn_type, fi.channel):
        geo = st.get("geo")
        if geo is None or ts >= geo[2]:
            st["geo"] = [fi.geo_lat, fi.geo_lon, ts]
        if "home" not in st:
            _update_learned_home(st, fi.geo_lat, fi.geo_lon)

    if fi.txn_type == "check_deposit":
        chk = st["chk"]
        chk.append([ts, fi.amount, fi.payee])
        lo = ts - CHECK_RETENTION_S
        while chk and (chk[0][0] < lo or len(chk) > MAX_CHECKS):
            chk.pop(0)


def apply_profile_event(st: MemberState, event_type: str, ts: float) -> None:
    key = PROFILE_EVENT_KEY[event_type]
    pe = st["pe"]
    if ts > pe.get(key, 0):
        pe[key] = ts


def set_profile(st: MemberState, home_lat: float | None, home_lon: float | None,
                joined_ts: float | None) -> None:
    if home_lat is not None and home_lon is not None:
        st["home"] = [home_lat, home_lon]
    if joined_ts is not None:
        st["joined"] = joined_ts

"""Fraud incident generator: ten typologies, each built from how the scheme works in practice.

ALL OUTPUT IS FICTIONAL DEMO DATA.

Each incident is a short story (a victim or perpetrator, a sequence of
transactions and, where relevant, profile events) rather than a random row with
a fraud flag. That matters because TrustGuard detects fraud from behaviour in
context: velocity, deviation from the member's own baseline, new devices and
payees, impossible travel, shared infrastructure. Realistic stories give the
rule miner and the models realistic signal, including the hard cases where the
member authorizes the payment on their own device (scams) and the only clues
are the payee and the amount.

Reporting is modelled per incident: with some probability the incident is never
reported, and otherwise the label arrives days or weeks after the last
fraudulent transaction. The institution-facing `label` reflects that; the truth
files do not.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from data.synthetic.generator import DAY, MONTH_DAYS, SyntheticGenerator, make_frame
from data.synthetic.reference import (
    CAT_INDEX,
    DESTINATIONS,
    PERSONA_INDEX,
    TYPOLOGIES,
    USER_AGENTS_FRAUD,
)
from services.features.geo import haversine_km

_COLS = ["m", "lts", "amount", "ttype", "channel", "merchant_idx", "device_id", "ip", "ua",
         "geo_lat", "geo_lon", "geo_m", "payee", "new_payee", "auth", "has_card", "is_fraud",
         "typology", "event_id", "rep_lts", "rep_source"]
_IX = {c: i for i, c in enumerate(_COLS)}
_EVENT_COLS = ["m", "lts", "event_type", "channel", "device_id"]

# A few incidents are placed in the live window so that a demo replay always
# has something to catch.
_SHOWCASE = ("card_testing", "account_takeover", "stolen_card", "p2p_scam", "ai_scam")


class FraudInjector:
    def __init__(self, g: SyntheticGenerator) -> None:
        self.g = g
        self.rng = np.random.default_rng(g.cfg.seed + 7919)
        self.rows: list[list] = []
        self.events: list[list] = []
        self._eid = 0
        self._it_times: np.ndarray = np.array([])
        self.d_lat = np.array([d[2] for d in DESTINATIONS])
        self.d_lon = np.array([d[3] for d in DESTINATIONS])

        months = (g.L_live_end - g.L_start) / DAY / MONTH_DAYS
        expected = (g.card_rate.sum() + g.p2p_rate.sum() + g.wire_rate.sum() + g.check_rate.sum()
                    + g.b_member.size) * months
        target = expected * g.cfg.fraud_rate
        self.plan = {typ: max(1, int(round(target * spec["share"] / spec["avg_len"])))
                     for typ, spec in TYPOLOGIES.items()}
        cnp_incidents = self.plan["card_testing"] + self.plan["account_takeover"]
        self._n_fraud_devices = max(6, cnp_incidents // 3)
        self._payee_pools = {"SCAM": max(3, self.plan["p2p_scam"] // 4),
                             "AISCAM": max(2, self.plan["ai_scam"] // 2),
                             "ATO": max(3, self.plan["account_takeover"] // 3)}

    # ------------------------------------------------------------- helpers

    def _new_event(self, typ: str) -> str:
        self._eid += 1
        return f"{self.g.prefix}-F-{typ}-{self._eid:06d}"

    def _add(self, m: int, lts: float, amount: float, ttype: str, channel: str, typ: str, eid: str, *,
             merchant: int = -1, device: str | None = None, ip: str | None = None, ua: str | None = None,
             geo: tuple[float, float] | None = None, geo_m: bool = False, payee: str | None = None,
             new_payee: bool | None = None, auth: str | None = None, card: bool = False,
             fraud: bool = True) -> None:
        self.rows.append([
            int(m), float(lts), round(float(amount), 2), ttype, channel, int(merchant), device, ip, ua,
            geo[0] if geo else np.nan, geo[1] if geo else np.nan, geo_m, payee, new_payee, auth, card,
            fraud, typ, eid, np.nan, None,
        ])

    def _event(self, m: int, lts: float, event_type: str, channel: str, device: str | None) -> None:
        self.events.append([int(m), float(lts), event_type, channel, device])

    def _close(self, typ: str, start: int) -> None:
        """Decide whether and when the incident that began at rows[start] is reported."""
        spec = TYPOLOGIES[typ]
        fraud_rows = [r for r in self.rows[start:] if r[_IX["is_fraud"]]]
        if not fraud_rows or self.rng.random() >= spec["report"]:
            return
        last = max(r[_IX["lts"]] for r in fraud_rows)
        reported = last + self.rng.uniform(*spec["delay"]) * DAY
        names = list(spec["sources"])
        source = str(self.rng.choice(names, p=list(spec["sources"].values())))
        for r in fraud_rows:
            r[_IX["rep_lts"]] = reported
            r[_IX["rep_source"]] = source

    def _frame(self, rows: list[list]) -> pd.DataFrame:
        if not rows:
            return make_frame(0, m=np.array([], dtype=np.int64), lts=np.array([], dtype=np.float64),
                              amount=np.array([], dtype=np.float64), ttype=np.array([], dtype=object),
                              channel=np.array([], dtype=object))
        df = pd.DataFrame(rows, columns=_COLS)
        return df.astype({"m": np.int64, "lts": np.float64, "amount": np.float64, "merchant_idx": np.int64,
                          "geo_lat": np.float64, "geo_lon": np.float64, "geo_m": bool, "has_card": bool,
                          "is_fraud": bool, "rep_lts": np.float64})

    def _victim(self, t: float, personas: tuple[int, ...] | None = None, min_history_days: float = 45) -> int:
        g = self.g
        n = g.cfg.n_members
        for _ in range(80):
            m = int(self.rng.integers(0, n))
            if (g.joined[m] < t - min_history_days * DAY and not g.synthetic_identity[m]
                    and (personas is None or g.persona[m] in personas)):
                return m
        if personas is not None:
            return self._victim(t, None, min_history_days)
        return int(np.argmin(g.joined))

    def _fraud_device(self) -> tuple[str, str, str]:
        """A device controlled by a fraudster. Reused across victims, as real fraud rings do."""
        k = int(self.rng.integers(0, self._n_fraud_devices))
        return (f"{self.g.prefix}-XDEV-{k:04d}", f"198.18.{k % 250}.{1 + (k * 7) % 250}",
                str(self.rng.choice(USER_AGENTS_FRAUD)))

    def _own_phone(self, m: int, t: float) -> tuple[str, str, str]:
        g = self.g
        gen = int(g.phone_generation(m, t))
        ip = g.home_ip[m] if self.rng.random() < 0.6 else g.mobile_ip[m]
        return g.dev_tbl[m, gen], ip, g.ua_tbl[m, gen]

    def _home_geo(self, m: int) -> tuple[float, float]:
        g = self.g
        return (float(g.home_lat[m] + self.rng.normal(0, 0.01)), float(g.home_lon[m] + self.rng.normal(0, 0.01)))

    def _branch_geo(self, m: int) -> tuple[float, float]:
        g = self.g
        return float(g.town_lat[g.town[m]]), float(g.town_lon[g.town[m]])

    def _pool_payee(self, kind: str) -> str:
        return f"{self.g.prefix}-PAYEE-X-{kind}-{int(self.rng.integers(0, self._payee_pools[kind]))}"

    def _destination(self, m: int, lo_km: float, hi_km: float) -> int:
        g = self.g
        dist = np.array([haversine_km(g.home_lat[m], g.home_lon[m], la, lo)
                         for la, lo in zip(self.d_lat, self.d_lon)])
        options = np.flatnonzero((dist >= lo_km) & (dist <= hi_km))
        return int(self.rng.choice(options if options.size else np.arange(dist.size)))

    def _dest_merchant(self, dest: int, cat: str) -> int:
        return int(self.g.dest_pool[dest, CAT_INDEX[cat], int(self.rng.integers(0, 2))])

    def _dest_geo(self, dest: int) -> tuple[float, float]:
        return (float(self.d_lat[dest] + self.rng.normal(0, 0.05)), float(self.d_lon[dest] + self.rng.normal(0, 0.05)))

    def _at_hour(self, t: float, lo: float, hi: float) -> float:
        """Same local day as `t`, at a uniformly random time between hours lo and hi."""
        return float(t // DAY * DAY + self.rng.uniform(lo * 3600, hi * 3600))

    def _u(self, lo: float, hi: float) -> float:
        return float(self.rng.uniform(lo, hi))

    # -------------------------------------------------------------- driver

    def generate_all(self) -> tuple[pd.DataFrame, pd.DataFrame]:
        """Every incident except impossible travel, which needs each month's legitimate rows."""
        g, rng = self.g, self.rng
        lo = g.L_start + 20 * DAY
        hi = max(lo + DAY, g.L_live_end - DAY)
        schedule: list[tuple[str, float]] = []
        for typ, count in self.plan.items():
            times = np.sort(rng.uniform(lo, hi, count))
            if typ == "impossible_travel":
                self._it_times = times
            else:
                schedule += [(typ, float(t)) for t in times]
        if g.cfg.live_days >= 2:
            schedule += [(typ, g.L_end + self._u(0.3, g.cfg.live_days - 1) * DAY) for typ in _SHOWCASE]
        # Bust-outs first: they re-date their members' join dates, which other
        # incidents must see when choosing victims.
        schedule.sort(key=lambda item: (item[0] != "bust_out", item[1]))
        for typ, t in schedule:
            start = len(self.rows)
            getattr(self, f"_{typ}")(t, self._new_event(typ))
            self._close(typ, start)
        events = pd.DataFrame(self.events, columns=_EVENT_COLS)
        self._main_rows = len(self.rows)
        return self._frame(self.rows), events.astype({"m": np.int64, "lts": np.float64})

    def impossible_travel_rows(self, L0: int, L1: int) -> pd.DataFrame:
        """Cloned-card use far away, minutes after the member's genuine purchase at home."""
        g, rng = self.g, self.rng
        count = int(((self._it_times >= L0) & (self._it_times < L1)).sum())
        if g.cfg.live_days >= 2 and L0 >= g.L_end:
            count = max(count, 1)
        anchors_m, anchors_t = g._anchors
        start = len(self.rows)
        for _ in range(count):
            if anchors_m.size == 0:
                break
            i = int(rng.integers(0, anchors_m.size))
            m, t_home = int(anchors_m[i]), float(anchors_t[i])
            eid = self._new_event("impossible_travel")
            first = len(self.rows)
            dest = self._destination(m, 1500, 20000)
            cur = t_home + self._u(600, 5400)
            for _ in range(int(rng.integers(1, 4))):
                cat = str(rng.choice(["electronics", "department", "clothing", "gas", "restaurants"]))
                self._add(m, cur, self._u(80, 900), "card_present", "pos", "impossible_travel", eid,
                          merchant=self._dest_merchant(dest, cat), geo_m=True, card=True,
                          auth=str(rng.choice(["swipe", "chip"])))
                cur += self._u(300, 1800)
            self._close("impossible_travel", first)
        return self._frame(self.rows[start:])

    # ---------------------------------------------------------- typologies

    def _card_testing(self, t: float, eid: str) -> None:
        """Stolen card numbers are validated with a burst of tiny online charges, then cashed out."""
        g, rng = self.g, self.rng
        m = self._victim(t)
        dev, ip, ua = self._fraud_device()
        geo = self._dest_geo(int(rng.integers(0, len(DESTINATIONS)))) if rng.random() < 0.5 else None
        pool = np.concatenate([g.online_pool[CAT_INDEX["digital_goods"]], g.online_pool[CAT_INDEX["charity"]]])
        merchants = rng.choice(pool, int(rng.integers(1, 4)))
        cur = t
        for _ in range(int(rng.integers(8, 23))):
            cur += self._u(8, 70)
            self._add(m, cur, self._u(0.5, 4.99), "card_not_present", "online", "card_testing", eid,
                      merchant=int(rng.choice(merchants)), device=dev, ip=ip, ua=ua, geo=geo, card=True)
        if rng.random() < 0.6:
            big = np.concatenate([g.online_pool[CAT_INDEX["electronics"]], g.online_pool[CAT_INDEX["online_retail"]]])
            for _ in range(int(rng.integers(1, 3))):
                cur += self._u(300, 2400)
                self._add(m, cur, self._u(150, 1200), "card_not_present", "online", "card_testing", eid,
                          merchant=int(rng.choice(big)), device=dev, ip=ip, ua=ua, geo=geo, card=True,
                          auth="password")

    def _account_takeover(self, t: float, eid: str) -> None:
        """Credentials are reset from an unknown device, contact details changed, then money moved out."""
        rng = self.rng
        m = self._victim(t)
        dev, ip, ua = self._fraud_device()
        geo = self._dest_geo(int(rng.integers(0, len(DESTINATIONS)))) if rng.random() < 0.6 else None
        if rng.random() < 0.5:
            t = self._at_hour(t, 0, 5)      # takeovers favour hours when the member is asleep
        self._event(m, t, "password_reset", "online", dev)
        if rng.random() < 0.7:
            self._event(m, t + self._u(120, 1800), str(rng.choice(["email_changed", "phone_changed"])), "online", dev)
        cur = t + self._u(1200, 36 * 3600)
        payee = self._pool_payee("ATO")
        first = True
        for _ in range(int(rng.integers(1, 5))):
            kind = str(rng.choice(["p2p", "wire", "ach"], p=[0.55, 0.2, 0.25]))
            amount = {"p2p": self._u(400, 2500), "wire": self._u(2500, 15000), "ach": self._u(800, 6000)}[kind]
            self._add(m, cur, amount, kind, str(rng.choice(["online", "mobile_app"])), "account_takeover", eid,
                      device=dev, ip=ip, ua=ua, geo=geo, payee=payee, new_payee=first,
                      auth=str(rng.choice(["password", "otp"])))
            first = False
            cur += self._u(120, 5400)
            if rng.random() < 0.3:
                payee, first = self.g.next_payee(), True

    def _stolen_card(self, t: float, eid: str) -> None:
        """A physical card is stolen and used in person, far from where the member lives."""
        rng = self.rng
        m = self._victim(t)
        dest = self._destination(m, 90, 800)
        cur = self._at_hour(t, 10, 22)
        amounts = {"gas": (60, 120), "electronics": (300, 1800), "department": (200, 900),
                   "groceries": (150, 500), "clothing": (120, 600), "jewelry": (400, 2500)}
        for _ in range(int(rng.integers(2, 7))):
            cat = str(rng.choice(list(amounts), p=[0.25, 0.2, 0.2, 0.15, 0.1, 0.1]))
            self._add(m, cur, self._u(*amounts[cat]), "card_present", "pos", "stolen_card", eid,
                      merchant=self._dest_merchant(dest, cat), geo_m=True, card=True,
                      auth=str(rng.choice(["swipe", "contactless", "chip"], p=[0.45, 0.35, 0.2])))
            cur += self._u(300, 4200)

    def _p2p_scam(self, t: float, eid: str) -> None:
        """Authorized push payment fraud: the member is tricked into paying a scammer themselves."""
        g, rng = self.g, self.rng
        m = self._victim(t)
        payee = self._pool_payee("SCAM")       # the same collection account receives from several victims
        cur = self._at_hour(t, 9, 21)
        scale = float(min(1.6, max(0.6, g.amt_mult[m])))
        for i in range(int(rng.integers(1, 4))):
            dev, ip, ua = self._own_phone(m, cur)
            self._add(m, cur, self._u(150, 2800) * scale, "p2p", "mobile_app", "p2p_scam", eid,
                      device=dev, ip=ip, ua=ua, geo=self._home_geo(m), payee=payee, new_payee=(i == 0),
                      auth=str(rng.choice(["biometric", "password"], p=[0.7, 0.3])))
            cur += self._u(300, 2 * DAY)

    def _mule_network(self, t: float, eid: str) -> None:
        """A ring of accounts run from shared devices: bad checks in, fast transfers out to collectors."""
        g, rng = self.g, self.rng
        n = g.cfg.n_members
        size = int(rng.integers(4, 11))
        mules: list[int] = []
        for _ in range(size * 40):
            m = int(rng.integers(0, n))
            recent = g.joined[m] > t - 240 * DAY
            if (g.joined[m] < t - 20 * DAY and not g.synthetic_identity[m] and m not in mules
                    and (recent or rng.random() < 0.25)):
                mules.append(m)
            if len(mules) == size:
                break
        devices = [self._fraud_device() for _ in range(int(rng.integers(1, 3)))]
        collectors = [g.next_payee() for _ in range(int(rng.integers(1, 3)))]
        for m in mules:
            g.is_mule[m] = True
            cur = t + self._u(0, 6 * DAY)
            paid: set[str] = set()
            for j in range(int(rng.integers(1, 4))):
                dev, ip, ua = devices[int(rng.integers(0, len(devices)))]
                deposit = self._u(900, 4800)
                self._add(m, cur, deposit, "check_deposit", "mobile_app", "mule_network", eid,
                          device=dev, ip=ip, ua=ua, payee=f"{g.prefix}-DRAWER-X-{eid}-{m}-{j}", auth="password")
                out_t = cur + self._u(2 * 3600, 30 * 3600)
                collector = collectors[int(rng.integers(0, len(collectors)))]
                kind = "p2p" if rng.random() < 0.7 else "wire"
                self._add(m, out_t, deposit * self._u(0.85, 0.97), kind,
                          str(rng.choice(["mobile_app", "online"])), "mule_network", eid,
                          device=dev, ip=ip, ua=ua, payee=collector, new_payee=collector not in paid,
                          auth="password")
                paid.add(collector)
                cur = out_t + self._u(1 * DAY, 3 * DAY)

    def _elder_exploitation(self, t: float, eid: str) -> None:
        """Someone with access to an older member's finances drains them gradually over weeks."""
        g, rng = self.g, self.rng
        m = self._victim(t, personas=(PERSONA_INDEX["retiree"],))
        payee = g.next_payee()
        exploiter_dev = self._fraud_device() if rng.random() < 0.6 else None
        count = int(rng.integers(6, 15))
        times = np.sort(t + rng.uniform(0, self._u(21, 56) * DAY, count))
        base = self._u(200, 600)
        other_towns = [ti for ti in g.active_towns if ti != g.town[m]]
        if rng.random() < 0.4:
            self._event(m, float(times[min(2, count - 1)]) + 3600,
                        str(rng.choice(["address_changed", "phone_changed"])), "phone", None)
        first_transfer = True
        for i, when in enumerate(times):
            amount = base * (1.22 ** i) * self._u(0.8, 1.2)
            kind = str(rng.choice(["p2p", "ach", "atm", "wire"], p=[0.45, 0.2, 0.3, 0.05]))
            if kind == "atm" and other_towns:
                town = int(rng.choice(other_towns))
                pool = g.local_pool[(town, CAT_INDEX["atm_cash"])]
                self._add(m, self._at_hour(float(when), 21, 28), min(500.0, 20 * round(amount / 20) or 20), "atm",
                          "atm", "elder_exploitation", eid, merchant=int(rng.choice(pool)), geo_m=True,
                          card=True, auth="chip")
                continue
            if kind == "atm":
                kind = "p2p"
            dev, ip, ua = exploiter_dev or self._own_phone(m, float(when))
            self._add(m, float(when), min(amount, 9000), kind, "online" if kind != "p2p" else "mobile_app",
                      "elder_exploitation", eid, device=dev, ip=ip, ua=ua, payee=payee,
                      new_payee=first_transfer, auth="password")
            first_transfer = False

    def _bust_out(self, t: float, eid: str) -> None:
        """A synthetic identity behaves well for months, then extracts everything in a few days."""
        g, rng = self.g, self.rng
        n = g.cfg.n_members
        m = next((c for c in (int(rng.integers(0, n)) for _ in range(200))
                  if not g.synthetic_identity[c] and not g.is_mule[c]), 0)
        g.synthetic_identity[m] = True
        g.joined[m] = t - self._u(120, 300) * DAY
        g.card_rate[m] *= 0.45            # light, well-behaved activity while building trust
        g.p2p_rate[m] *= 0.3
        dev, ip, ua = self._own_phone(m, t)
        cur = self._at_hour(t, 8, 12)
        for j in range(int(rng.integers(1, 3))):
            self._add(m, cur, self._u(2000, 9000), "check_deposit", "mobile_app", "bust_out", eid,
                      device=dev, ip=ip, ua=ua, payee=f"{g.prefix}-DRAWER-X-{eid}-{j}", auth="biometric")
            cur += self._u(600, 7200)
        cur += self._u(3600, 20 * 3600)
        online_big = np.concatenate([g.online_pool[CAT_INDEX["electronics"]], g.online_pool[CAT_INDEX["jewelry"]]])
        town = int(g.town[m])
        for _ in range(int(rng.integers(8, 21))):
            u = rng.random()
            if u < 0.35:
                self._add(m, cur, self._u(300, 2500), "card_not_present", "online", "bust_out", eid,
                          merchant=int(rng.choice(online_big)), device=dev, ip=ip, ua=ua, card=True, auth="password")
            elif u < 0.65:
                cat = str(rng.choice(["electronics", "jewelry", "department"]))
                self._add(m, cur, self._u(300, 2000), "card_present", "pos", "bust_out", eid,
                          merchant=int(rng.choice(g.local_pool[(town, CAT_INDEX[cat])])), geo_m=True,
                          card=True, auth="chip")
            elif u < 0.80:
                self._add(m, cur, float(rng.choice([300, 400, 500])), "atm", "atm", "bust_out", eid,
                          merchant=int(rng.choice(g.local_pool[(town, CAT_INDEX["atm_cash"])])), geo_m=True,
                          card=True, auth="chip")
            else:
                self._add(m, cur, self._u(500, 2500), "p2p", "mobile_app", "bust_out", eid, device=dev, ip=ip,
                          ua=ua, payee=g.next_payee(), new_payee=True, auth="biometric")
            cur += self._u(300, 3 * 3600)
        g.closed_after[m] = cur + 2 * DAY    # the institution closes the account once the losses surface

    def _ai_scam(self, t: float, eid: str) -> None:
        """A cloned voice or convincing impersonation persuades the member to wire money urgently."""
        g, rng = self.g, self.rng
        u = rng.random()
        personas = ((PERSONA_INDEX["retiree"],) if u < 0.45
                    else (PERSONA_INDEX["small_business_owner"],) if u < 0.8 else None)
        m = self._victim(t, personas=personas)
        payee = self._pool_payee("AISCAM")
        cur = self._at_hour(t, 9, 17)
        scale = float(min(2.0, 0.6 + g.amt_mult[m] / 2))
        for i in range(2 if rng.random() < 0.35 else 1):
            wire = rng.random() < 0.7
            amount = self._u(2500, 28000) * scale if wire else self._u(1000, 3500)
            channel = str(rng.choice(["phone", "branch", "online"], p=[0.3, 0.2, 0.5])) if wire else "mobile_app"
            if channel in ("online", "mobile_app"):
                dev, ip, ua = self._own_phone(m, cur)
                self._add(m, cur, amount, "wire" if wire else "p2p", channel, "ai_scam", eid, device=dev, ip=ip,
                          ua=ua, geo=self._home_geo(m), payee=payee, new_payee=(i == 0),
                          auth=str(rng.choice(["otp", "password", "biometric"])))
            else:
                self._add(m, cur, amount, "wire", channel, "ai_scam", eid,
                          geo=self._branch_geo(m) if channel == "branch" else None, payee=payee,
                          new_payee=(i == 0), auth="otp" if channel == "phone" else None)
            cur += self._u(3600, DAY)

    def _check_fraud(self, t: float, eid: str) -> None:
        """Duplicate mobile deposits, and check kiting between accounts."""
        g, rng = self.g, self.rng
        m = self._victim(t, min_history_days=30)
        if rng.random() < 0.6:
            # Duplicate deposit: the same paper check is deposited twice.
            drawer = f"{g.prefix}-DRAWER-{g.drawers[m, int(rng.integers(0, 3))]}"
            amount = self._u(300, 2500)
            dev, ip, ua = self._own_phone(m, t)
            cur = self._at_hour(t, 9, 20)
            self._add(m, cur, amount, "check_deposit", "mobile_app", "check_fraud", eid, device=dev, ip=ip,
                      ua=ua, payee=drawer, auth="biometric", fraud=False)       # the first deposit is genuine
            again = cur + self._u(1, 6) * DAY
            channel = str(rng.choice(["mobile_app", "atm", "branch"], p=[0.6, 0.25, 0.15]))
            if channel == "mobile_app":
                self._add(m, again, amount, "check_deposit", channel, "check_fraud", eid, device=dev, ip=ip,
                          ua=ua, payee=drawer, auth="biometric")
            else:
                self._add(m, again, amount, "check_deposit", channel, "check_fraud", eid,
                          geo=self._branch_geo(m), payee=drawer)
            return
        # Kiting: deposits from an account the member controls elsewhere, withdrawn before they clear.
        drawer = f"{g.prefix}-DRAWER-X-{eid}"
        other_account = g.next_payee()
        dev, ip, ua = self._own_phone(m, t)
        base = self._u(800, 1500)
        cur = self._at_hour(t, 9, 18)
        town = int(g.town[m])
        first = True
        for i in range(int(rng.integers(5, 11))):
            deposit = base * (1.3 ** i)
            self._add(m, cur, deposit, "check_deposit", "mobile_app", "check_fraud", eid, device=dev, ip=ip,
                      ua=ua, payee=drawer, auth="biometric")
            out_t = cur + self._u(6 * 3600, 36 * 3600)
            if rng.random() < 0.3:
                self._add(m, out_t, 500.0, "atm", "atm", "check_fraud", eid,
                          merchant=int(rng.choice(g.local_pool[(town, CAT_INDEX["atm_cash"])])), geo_m=True,
                          card=True, auth="chip")
            else:
                kind = "wire" if rng.random() < 0.4 else "p2p"
                self._add(m, out_t, deposit * self._u(0.6, 0.9), kind, "online" if kind == "wire" else "mobile_app",
                          "check_fraud", eid, device=dev, ip=ip, ua=ua, payee=other_account, new_payee=first,
                          auth="password")
                first = False
            cur = out_t + self._u(1.5, 3.5) * DAY

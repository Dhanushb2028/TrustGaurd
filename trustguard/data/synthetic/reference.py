"""Reference data for the synthetic generator.

EVERYTHING HERE IS FICTIONAL DEMO DATA. Town coordinates are real geography so
that distances and travel times behave realistically; every institution,
member, merchant, device, payee, and transaction is invented.

Personas drive legitimate behaviour only. They are generator-side ground truth
and are never exposed to the platform as a feature: TrustGuard must learn "this
is unusual for this member" from behaviour, not from a demographic label.
"""

from __future__ import annotations

from dataclasses import dataclass, field

# name, lat, lon, region
TOWNS: list[tuple[str, float, float, str]] = [
    ("Wilmington", 39.7447, -75.5484, "north"),
    ("Newark", 39.6837, -75.7497, "north"),
    ("Bear", 39.6293, -75.6583, "north"),
    ("New Castle", 39.6620, -75.5663, "north"),
    ("Hockessin", 39.7876, -75.6966, "north"),
    ("Claymont", 39.8007, -75.4596, "north"),
    ("Middletown", 39.4496, -75.7163, "north"),
    ("Smyrna", 39.2998, -75.6046, "central"),
    ("Dover", 39.1582, -75.5244, "central"),
    ("Milford", 38.9126, -75.4280, "central"),
    ("Harrington", 38.9237, -75.5777, "central"),
    ("Georgetown", 38.6901, -75.3855, "south"),
    ("Seaford", 38.6412, -75.6110, "south"),
    ("Lewes", 38.7746, -75.1393, "south"),
    ("Rehoboth Beach", 38.7209, -75.0760, "south"),
    ("Millsboro", 38.5915, -75.2913, "south"),
    ("Chadds Ford", 39.8718, -75.5913, "brandywine"),
    ("West Chester", 39.9607, -75.6055, "brandywine"),
    ("Kennett Square", 39.8468, -75.7116, "brandywine"),
]
TOWN_STATE = {"brandywine": "PA"}  # every other region is Delaware

# Where each demo institution's members live (weights by town name).
FOOTPRINTS: dict[str, dict[str, float]] = {
    "statewide": {
        "Wilmington": 14, "Newark": 9, "Bear": 6, "New Castle": 4, "Hockessin": 3, "Claymont": 3,
        "Middletown": 6, "Smyrna": 4, "Dover": 10, "Milford": 4, "Harrington": 2, "Georgetown": 3,
        "Seaford": 3, "Lewes": 3, "Rehoboth Beach": 3, "Millsboro": 3,
    },
    "brandywine": {
        "Wilmington": 16, "Hockessin": 8, "Claymont": 6, "Newark": 8, "New Castle": 4, "Bear": 4,
        "Middletown": 2, "Chadds Ford": 5, "West Chester": 7, "Kennett Square": 6,
    },
}

# name, ISO country, lat, lon. Used for legitimate trips and as the far-away
# locations of card-present fraud. Fraud is spread across all of them so that
# no country or city is a proxy for fraud.
DESTINATIONS: list[tuple[str, str, float, float]] = [
    ("Baltimore", "US", 39.2904, -76.6122),
    ("Washington", "US", 38.9072, -77.0369),
    ("New York", "US", 40.7128, -74.0060),
    ("Boston", "US", 42.3601, -71.0589),
    ("Pittsburgh", "US", 40.4406, -79.9959),
    ("Richmond", "US", 37.5407, -77.4360),
    ("Orlando", "US", 28.5383, -81.3792),
    ("Miami", "US", 25.7617, -80.1918),
    ("Atlanta", "US", 33.7490, -84.3880),
    ("Chicago", "US", 41.8781, -87.6298),
    ("Dallas", "US", 32.7767, -96.7970),
    ("Houston", "US", 29.7604, -95.3698),
    ("Denver", "US", 39.7392, -104.9903),
    ("Las Vegas", "US", 36.1699, -115.1398),
    ("Los Angeles", "US", 34.0522, -118.2437),
    ("Seattle", "US", 47.6062, -122.3321),
    ("Toronto", "CA", 43.6532, -79.3832),
    ("Cancun", "MX", 21.1619, -86.8515),
    ("London", "GB", 51.5074, -0.1278),
    ("Paris", "FR", 48.8566, 2.3522),
    ("Rome", "IT", 41.9028, 12.4964),
    ("Tokyo", "JP", 35.6762, 139.6503),
]


@dataclass(frozen=True, slots=True)
class Category:
    key: str
    mcc: str
    label: str            # used to build fictional merchant names
    mu: float             # log-normal location: median amount is exp(mu)
    sigma: float
    online_share: float   # 0 = always in person, 1 = always online
    cap: float            # maximum single amount
    local_count: int      # physical merchants per town (0 = none)
    hub_only: bool = False  # only present in each region's largest town
    travel: bool = False    # available at trip destinations


CATEGORIES: list[Category] = [
    Category("groceries", "5411", "Fresh Market", 3.7, 0.70, 0.05, 600, 3, travel=True),
    Category("restaurants", "5812", "Grill", 3.4, 0.60, 0.03, 500, 5, travel=True),
    Category("fast_food", "5814", "Quick Bites", 2.4, 0.50, 0.10, 80, 4, travel=True),
    Category("gas", "5541", "Fuel Stop", 3.6, 0.35, 0.0, 150, 3, travel=True),
    Category("pharmacy", "5912", "Pharmacy", 3.0, 0.70, 0.08, 400, 2, travel=True),
    Category("department", "5311", "Department Store", 3.9, 0.80, 0.25, 1500, 1, hub_only=True, travel=True),
    Category("discount", "5310", "Dollar Mart", 3.3, 0.70, 0.10, 400, 1),
    Category("online_retail", "5999", "Marketplace", 3.6, 0.90, 1.0, 2500, 0),
    Category("electronics", "5732", "Electronics", 4.9, 0.90, 0.55, 4000, 1, hub_only=True, travel=True),
    Category("clothing", "5651", "Apparel", 3.9, 0.70, 0.45, 900, 1, travel=True),
    Category("streaming", "5815", "Streaming", 2.7, 0.10, 1.0, 40, 0),
    Category("telecom", "4814", "Wireless", 4.2, 0.30, 1.0, 400, 0),
    Category("airline", "4511", "Airways", 5.7, 0.50, 1.0, 3000, 0),
    Category("hotel", "7011", "Inn", 5.2, 0.50, 0.5, 2500, 1, hub_only=True, travel=True),
    Category("rideshare", "4121", "Rides", 2.9, 0.50, 1.0, 150, 0),
    Category("entertainment", "7832", "Cinema", 3.2, 0.50, 0.30, 300, 1, hub_only=True, travel=True),
    Category("healthcare", "8011", "Medical Group", 4.0, 0.80, 0.10, 2000, 2),
    Category("home_improvement", "5211", "Hardware", 4.0, 0.90, 0.10, 3000, 1),
    Category("education", "8220", "College Bursar", 5.0, 1.00, 0.90, 6000, 0),
    Category("office_supplies", "5943", "Office Supply", 3.8, 0.80, 0.50, 1500, 1, hub_only=True),
    Category("wholesale", "5300", "Wholesale Club", 4.8, 0.70, 0.05, 2500, 1, hub_only=True),
    Category("jewelry", "5944", "Jewelers", 5.0, 0.90, 0.30, 6000, 1, hub_only=True, travel=True),
    Category("digital_goods", "5816", "Game Credits", 2.3, 0.80, 1.0, 120, 0),
    Category("charity", "8398", "Relief Fund", 3.2, 0.70, 0.90, 500, 0),
    Category("atm_cash", "6011", "ATM", 4.4, 0.50, 0.0, 500, 3, travel=True),
]
CAT_INDEX = {c.key: i for i, c in enumerate(CATEGORIES)}
ONLINE_MERCHANTS_PER_CATEGORY = 8

# Billers reached by bill pay and ACH: (name label, MCC or None, kind, log-mean, log-sd, type)
BILLER_KINDS: list[tuple[str, str | None, str, float, float, str]] = [
    ("Electric Cooperative", "4900", "utility", 4.7, 0.35, "bill_pay"),
    ("Water Authority", "4900", "utility", 4.0, 0.30, "bill_pay"),
    ("Wireless Carrier", "4814", "telecom", 4.3, 0.30, "bill_pay"),
    ("Broadband", "4899", "telecom", 4.2, 0.20, "bill_pay"),
    ("Insurance Mutual", "6300", "insurance", 5.0, 0.40, "ach"),
    ("Auto Finance", None, "loan", 5.9, 0.35, "ach"),
    ("Property Management", None, "rent", 7.0, 0.30, "bill_pay"),
]


@dataclass(frozen=True, slots=True)
class Persona:
    name: str
    share: float
    card_per_month: float
    amount_scale: float
    online_bias: float                   # multiplier on each category's online share
    hour_peaks: tuple[tuple[float, float, float], ...]   # (hour, weight, spread)
    weekend_factor: float
    p2p_per_month: float
    wire_per_month: float
    check_per_month: float
    billers: tuple[int, int]
    trips_per_year: float
    categories: dict[str, float] = field(default_factory=dict)


PERSONAS: list[Persona] = [
    Persona("student", 0.15, 34, 0.6, 1.3, ((13, 1.0, 2.5), (21, 1.2, 2.5)), 1.10, 7.0, 0.005, 0.3, (1, 2), 1.0, {
        "fast_food": 22, "restaurants": 8, "groceries": 10, "streaming": 6, "rideshare": 8,
        "online_retail": 12, "clothing": 6, "gas": 5, "entertainment": 6, "education": 2,
        "pharmacy": 3, "digital_goods": 5, "discount": 4, "atm_cash": 3, "electronics": 2}),
    Persona("retiree", 0.22, 22, 0.9, 0.5, ((10, 1.2, 2.0), (14, 1.0, 2.5)), 0.80, 0.5, 0.02, 1.2, (3, 5), 1.5, {
        "groceries": 26, "pharmacy": 14, "restaurants": 12, "healthcare": 10, "gas": 9,
        "department": 6, "discount": 6, "home_improvement": 5, "charity": 3, "streaming": 1,
        "online_retail": 3, "atm_cash": 4, "clothing": 2}),
    Persona("small_business_owner", 0.10, 80, 1.8, 1.0, ((9, 1.0, 2.0), (13, 1.0, 3.0), (17, 0.6, 2.0)), 0.60,
            2.0, 0.40, 5.0, (4, 7), 2.0, {
        "office_supplies": 12, "wholesale": 10, "gas": 14, "restaurants": 14, "fast_food": 8,
        "online_retail": 12, "telecom": 3, "electronics": 5, "home_improvement": 8, "groceries": 8,
        "airline": 1, "hotel": 2, "atm_cash": 2, "department": 3}),
    Persona("family", 0.40, 55, 1.1, 1.0, ((12, 0.8, 2.5), (18, 1.2, 2.5)), 1.25, 3.0, 0.01, 0.5, (4, 6), 1.2, {
        "groceries": 22, "gas": 12, "restaurants": 9, "fast_food": 10, "department": 7, "discount": 6,
        "online_retail": 10, "clothing": 5, "healthcare": 4, "home_improvement": 5, "pharmacy": 4,
        "streaming": 3, "entertainment": 3, "electronics": 2, "atm_cash": 2, "digital_goods": 1,
        "charity": 1}),
    Persona("frequent_traveler", 0.13, 50, 1.4, 1.1, ((8, 0.8, 2.0), (13, 1.0, 3.0), (20, 1.0, 2.5)), 1.00,
            2.5, 0.03, 0.3, (3, 5), 9.0, {
        "restaurants": 18, "airline": 4, "hotel": 5, "rideshare": 12, "gas": 8, "groceries": 10,
        "fast_food": 9, "online_retail": 10, "clothing": 5, "entertainment": 4, "streaming": 3,
        "electronics": 3, "atm_cash": 3, "department": 3, "pharmacy": 3}),
]
PERSONA_INDEX = {p.name: i for i, p in enumerate(PERSONAS)}

USER_AGENTS_PHONE = [
    "CreditUnionApp/6.2 (iPhone; iOS 19.1)", "CreditUnionApp/6.2 (Android 16; Pixel)",
    "CreditUnionApp/6.1 (Android 15; Galaxy)", "CreditUnionApp/6.0 (iPhone; iOS 18.6)",
]
USER_AGENTS_LAPTOP = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/141.0", "Mozilla/5.0 (Macintosh; Intel Mac OS X 15_6) Safari/619.1",
    "Mozilla/5.0 (X11; Linux x86_64) Firefox/144.0",
]
USER_AGENTS_FRAUD = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/118.0", "python-requests/2.31",
    "Mozilla/5.0 (Linux; Android 10; K) Chrome/120.0 Mobile",
]

# The ten fraud typologies and, for each: share of all fraud transactions,
# probability the incident is ever reported, range of days from the last
# fraudulent transaction to the report, and how the label arrives.
TYPOLOGIES: dict[str, dict] = {
    "card_testing":        {"share": 0.30, "avg_len": 16.5, "report": 0.95, "delay": (2, 40),
                            "sources": {"chargeback": 0.7, "member_confirmation": 0.3}},
    "account_takeover":    {"share": 0.09, "avg_len": 2.5, "report": 0.92, "delay": (0.5, 10),
                            "sources": {"member_confirmation": 0.6, "analyst": 0.4}},
    "stolen_card":         {"share": 0.12, "avg_len": 4.0, "report": 0.96, "delay": (0.3, 20),
                            "sources": {"member_confirmation": 0.5, "chargeback": 0.5}},
    "impossible_travel":   {"share": 0.06, "avg_len": 2.0, "report": 0.95, "delay": (0.2, 25),
                            "sources": {"chargeback": 0.6, "member_confirmation": 0.4}},
    "p2p_scam":            {"share": 0.10, "avg_len": 2.0, "report": 0.80, "delay": (1, 20),
                            "sources": {"member_confirmation": 0.7, "analyst": 0.3}},
    "mule_network":        {"share": 0.10, "avg_len": 28.0, "report": 0.70, "delay": (10, 60),
                            "sources": {"analyst": 1.0}},
    "elder_exploitation":  {"share": 0.06, "avg_len": 10.0, "report": 0.55, "delay": (14, 75),
                            "sources": {"analyst": 0.7, "member_confirmation": 0.3}},
    "bust_out":            {"share": 0.09, "avg_len": 16.0, "report": 0.97, "delay": (20, 60),
                            "sources": {"analyst": 1.0}},
    "ai_scam":             {"share": 0.03, "avg_len": 1.35, "report": 0.90, "delay": (0.5, 12),
                            "sources": {"member_confirmation": 0.6, "analyst": 0.4}},
    "check_fraud":         {"share": 0.05, "avg_len": 6.6, "report": 0.95, "delay": (2, 12),
                            "sources": {"analyst": 1.0}},
}

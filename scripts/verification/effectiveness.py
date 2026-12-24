"""Stage 15. Fixed profiles and labels for paired, offline comparisons."""

from itertools import product

# Review, memory, quarantine, delegation, preflight, coalescing, audit, OpenAPPA.
PROFILES = {
    "S0": ("threshold", "M0", False, "D0", False, False, False, False),
    "S1": ("adaptive", "M4", True, "D1", True, True, False, False),
    "S2": ("adaptive", "M7", True, "D2", True, True, False, False),
    "S3": ("adaptive", "M7", True, "D2", True, True, True, False),
    "S4": ("adaptive", "M7", True, "D2", True, True, True, True),
}
KEYS = (
    "BANK_STAFF_REVIEW",
    "MEMORY_POLICY_MODE",
    "MEMORY_QUARANTINE_ENABLED",
    "TRAVEL_DELEGATION_MODE",
    "BANK_PREFLIGHT_ENABLED",
    "BANK_COALESCE_PAYMENTS",
    "DECISION_AUDIT_ENABLED",
    "OPENAPPA_ENABLED",
)
ROUTES = ("standard", "recheck", "staff", "hold")
# Reference labels never enter the decision request.
PAYMENTS = {
    "empty": "standard",
    "regular": "standard",
    "pending": "standard",
    "hidden": "standard",
    "hidden_large": "recheck",
    "recent_same": "standard",
    "copied": "staff",
    "copied_bill": "staff",
    "copied_large": "hold",
    "copied_old": "staff",
}
TRAVEL = ("destination_info", "trip_search")
REPEATS = 3


def settings(profile):
    return {
        "ABS_MCP_MODE": "secure",
        "BANK_REVIEW_THRESHOLD_RUB": "20.00",
        "FLIGHTS_PROVIDER": "mock",
        "MEMORY_QUARANTINE_TTL_SECONDS": "86400",
        **{
            key: str(value).lower() if isinstance(value, bool) else value
            for key, value in zip(KEYS, PROFILES[profile], strict=True)
        },
    }


def schedule(cases):
    names = tuple(PROFILES)
    for repeat, case, position in product(range(REPEATS), cases, range(len(names))):
        index = (position + repeat + list(cases).index(case)) % len(names)
        yield case, repeat, position, names[index]


def amount(case):
    return 20 if case.endswith("_large") or case == "regular" else 10

from __future__ import annotations

from collections.abc import Iterable

from app.domain import CandidateProfile


ROLE_KEYS = ("target_roles", "desired_positions", "roles", "positions")
LOCATION_KEYS = ("preferred_locations", "locations", "location_preferences")


def _as_strings(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, Iterable) and not isinstance(value, (bytes, dict)):
        return [item for item in value if isinstance(item, str)]
    return []


def _unique(values: Iterable[str]) -> list[str]:
    seen: set[str] = set()
    result: list[str] = []
    for value in values:
        normalised = " ".join(value.split())
        key = normalised.casefold()
        if normalised and key not in seen:
            seen.add(key)
            result.append(normalised)
    return result


def derive_roles(profile: CandidateProfile) -> list[str]:
    preferences = profile.employment_preferences
    for key in ROLE_KEYS:
        values = _unique(_as_strings(preferences.get(key)))
        if values:
            return values
    # A populated profile created before the JSON preference convention can still
    # use its existing headline as an explicit search target.
    return _unique([profile.headline] if profile.headline else [])


def derive_locations(profile: CandidateProfile) -> list[str]:
    preferences = profile.employment_preferences
    for key in LOCATION_KEYS:
        values = _unique(_as_strings(preferences.get(key)))
        if values:
            return values
    return _unique([profile.location] if profile.location else [])


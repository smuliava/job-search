from uuid import uuid4

from app.domain import CandidateProfile
from app.profiles import derive_locations, derive_roles


def profile(preferences: dict[str, object], *, headline: str | None = "Platform Engineer") -> CandidateProfile:
    return CandidateProfile(uuid4(), headline, "Kyiv", "remote", preferences)


def test_roles_prefer_target_roles_and_are_normalised() -> None:
    candidate = profile({"target_roles": [" Python Developer ", "python developer", "Backend Engineer"]})

    assert derive_roles(candidate) == ["Python Developer", "Backend Engineer"]


def test_roles_fall_back_to_existing_profile_headline() -> None:
    assert derive_roles(profile({})) == ["Platform Engineer"]


def test_locations_use_preferences_before_profile_location() -> None:
    assert derive_locations(profile({"locations": [" Lviv ", "Kyiv", "lviv"]})) == ["Lviv", "Kyiv"]


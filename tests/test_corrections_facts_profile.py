"""Correction semantics for identity facts and user profile facts.

FactStore: a corrected fact replaces the old one as the ACTIVE fact.
UserProfile: latest disclosure wins; a conflicting value is uncertain
only until the latest value is confirmed by an agreeing repeat.
"""

from __future__ import annotations

from core.identity_facts import FactSource, FactStatus, FactStore
from core.user_profile import UserProfile


def _merge(store: FactStore, field: str, value: str):
    return store.merge_or_reinforce(
        field=field,
        value=value,
        confidence=0.9,
        reasons=["user stated"],
        source=FactSource.USER_INFERRED,
    )


# --- FactStore supersession -------------------------------------------------


def test_fact_correction_blue_to_green_is_active_findable_and_reinforceable():
    store = FactStore()
    blue = _merge(store, "preferences.favorite_color", "blue")
    green = _merge(store, "preferences.favorite_color", "green")

    assert green.status is FactStatus.ACTIVE
    found = store.find("preferences.favorite_color")
    assert found is not None
    assert found.fact_id == green.fact_id
    assert found.value == "green"
    assert [f.value for f in store.active()] == ["green"]

    # The corrected value can be reinforced through the normal path:
    # same fact, not a new one, reinforcement count goes up.
    again = _merge(store, "preferences.favorite_color", "green")
    assert again.fact_id == green.fact_id
    assert again.times_reinforced == green.times_reinforced == 1
    assert store.find("preferences.favorite_color").value == "green"

    # The old fact is superseded, linked to its replacement, not active.
    assert blue.status is FactStatus.SUPERSEDED
    assert blue.superseded_by == green.fact_id
    assert blue not in store.active()


def test_fact_correction_chain_keeps_only_latest_active():
    store = FactStore()
    _merge(store, "preferences.editor", "vim")
    _merge(store, "preferences.editor", "emacs")
    latest = _merge(store, "preferences.editor", "helix")

    assert latest.status is FactStatus.ACTIVE
    assert store.find("preferences.editor").value == "helix"
    assert [f.value for f in store.active()] == ["helix"]
    statuses = {f.value: f.status for f in store.by_field("preferences.editor")}
    assert statuses == {
        "vim": FactStatus.SUPERSEDED,
        "emacs": FactStatus.SUPERSEDED,
        "helix": FactStatus.ACTIVE,
    }

    # Correcting back to an earlier value also lands as active.
    back = _merge(store, "preferences.editor", "vim")
    assert back.status is FactStatus.ACTIVE
    assert store.find("preferences.editor").value == "vim"
    assert [f.value for f in store.active()] == ["vim"]


def test_corrected_fact_survives_dict_round_trip_as_active():
    store = FactStore()
    _merge(store, "preferences.favorite_color", "blue")
    _merge(store, "preferences.favorite_color", "green")

    restored = FactStore.from_dict_list(store.to_dict_list())
    found = restored.find("preferences.favorite_color")
    assert found is not None and found.value == "green"
    assert [f.value for f in restored.active()] == ["green"]


# --- UserProfile uncertain clearing -----------------------------------------


def test_profile_correction_then_confirmation_clears_uncertain_and_recalls():
    profile = UserProfile()
    profile.add_or_update("preferences.favorite_color", "blue")

    corrected = profile.add_or_update("preferences.favorite_color", "green")
    assert corrected.value == "green"
    assert corrected.uncertain is True

    confirmed = profile.add_or_update("preferences.favorite_color", "green")
    assert confirmed.value == "green"
    assert confirmed.uncertain is False
    # Confirming is not a new contradiction.
    assert confirmed.contradictions == 1

    block = profile.to_prompt_block()
    assert "green" in block
    assert "uncertain" not in block
    assert any("green" in line for line in profile.recall_lines())
    answer = profile.try_recall_answer("What is my favorite color?")
    assert answer is not None and "green" in answer
    augmented = profile.augment_recall_input("Do you remember my favorite color?")
    assert "green" in augmented


def test_profile_single_correction_without_confirmation_stays_uncertain():
    profile = UserProfile()
    profile.add_or_update("attributes.city", "Tulsa")
    corrected = profile.add_or_update("attributes.city", "Oklahoma City")

    # Latest value is stored, but unresolved: hidden from rendering/recall.
    assert corrected.value == "Oklahoma City"
    assert profile.get_value("attributes.city") == "Oklahoma City"
    assert corrected.uncertain is True
    assert corrected.contradictions == 1
    assert "Oklahoma City" not in profile.to_prompt_block()
    assert profile.recall_lines() == []
    assert profile.try_recall_answer("What is my city?") is None


def test_profile_conflicting_single_reports_stay_uncertain_until_confirmed():
    profile = UserProfile()
    for value in ("coffee", "tea", "coffee", "tea"):
        fact = profile.add_or_update("preferences.drink", value)
        assert fact.value == value  # latest always wins
        if value != "coffee" or fact.times_mentioned > 1:
            assert fact.uncertain is True

    fact = profile.add_or_update("preferences.drink", "tea")
    assert fact.uncertain is False
    assert "tea" in profile.to_prompt_block()

    # A fresh flip is uncertain again until it, too, is confirmed.
    fact = profile.add_or_update("preferences.drink", "coffee")
    assert fact.value == "coffee"
    assert fact.uncertain is True
    fact = profile.add_or_update("preferences.drink", "coffee")
    assert fact.uncertain is False
    answer = profile.try_recall_answer("What is my drink?")
    assert answer is not None and "coffee" in answer


def test_profile_confirmation_clears_even_if_old_value_was_repeated_more():
    profile = UserProfile()
    for _ in range(5):
        profile.add_or_update("preferences.favorite_color", "blue")
    profile.add_or_update("preferences.favorite_color", "green")
    confirmed = profile.add_or_update("preferences.favorite_color", "green")

    # Two confirmed disclosures of the correction beat five stale ones:
    # evidence-count majority must not keep the correction poisoned.
    assert confirmed.uncertain is False
    assert "green" in profile.to_prompt_block()


def test_profile_agreeing_repeats_are_never_uncertain():
    profile = UserProfile()
    for _ in range(3):
        fact = profile.add_or_update("name", "Lace")
    assert fact.uncertain is False
    assert fact.contradictions == 0
    assert "Lace" in profile.to_prompt_block()


def test_profile_persisted_uncertain_recovers_when_latest_was_confirmed():
    profile = UserProfile()
    profile.add_or_update("preferences.favorite_color", "blue")
    profile.add_or_update("preferences.favorite_color", "green")
    profile.add_or_update("preferences.favorite_color", "green")

    data = profile.to_dict()
    # Simulate a profile persisted by the old uncertain-forever logic.
    data["facts"][0]["uncertain"] = True
    restored = UserProfile.from_dict(data)
    fact = restored.get("preferences.favorite_color")
    assert fact is not None
    assert fact.uncertain is False
    assert "green" in restored.to_prompt_block()

    # But a single, unconfirmed correction stays uncertain after reload.
    profile2 = UserProfile()
    profile2.add_or_update("preferences.favorite_color", "blue")
    profile2.add_or_update("preferences.favorite_color", "green")
    restored2 = UserProfile.from_dict(profile2.to_dict())
    assert restored2.get("preferences.favorite_color").uncertain is True

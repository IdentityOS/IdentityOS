from core.identity_facts import FactSource, FactStatus, FactStore


def test_replacement_remains_findable_after_reload():
    store = FactStore()
    field = "user.e_trials"
    original = store.merge_or_reinforce(field, "2019–2024", 0.9, [], FactSource.IMPORTED)
    replacement = store.merge_or_reinforce(field, "2019–2025", 0.9, [], FactSource.IMPORTED)

    reloaded = FactStore.from_dict_full(store.to_dict_full())
    assert reloaded.find(field) == reloaded.get(replacement.fact_id)
    assert reloaded.get(original.fact_id).status == FactStatus.SUPERSEDED
    assert reloaded.get(original.fact_id).superseded_by == replacement.fact_id
    reinforced = reloaded.merge_or_reinforce(field, "2019–2025", 0.95, [], FactSource.IMPORTED)
    assert reinforced.fact_id == replacement.fact_id
    assert len(reloaded.all_versions_for_field(field)) == 2

"""Community autonomy loop: wakes, self-set goals, peer messages, ledger.

Scripted policies only.  These tests prove runtime guarantees, not model
behavior and not sentience.
"""

import pytest

from core.community import CommunityStore

T0 = 1_800_000_000.0
HOUR = 3600.0


@pytest.fixture()
def store(tmp_path):
    s = CommunityStore(tmp_path / "community.db")
    s.register("ada", "Ada", wake_interval_seconds=HOUR, now=T0)
    s.register("bo", "Bo", wake_interval_seconds=HOUR, now=T0)
    yield s
    s.close()


def test_not_due_yet_and_due_after_interval(store):
    assert store.due(T0 + HOUR - 1) == []
    assert sorted(store.due(T0 + HOUR)) == ["ada", "bo"]
    with pytest.raises(ValueError, match="not due"):
        store.wake("ada", lambda view: [], now=T0)


def test_wake_sets_goal_messages_peer_and_transfers(store):
    def policy(view):
        assert view["peers"] == [{"identity_id": "bo", "display_name": "Bo"}]
        assert view["inbox"] == []
        return [
            {"type": "set_goal", "title": "Map the shared archive", "priority": 3},
            {"type": "send_message", "to": "bo", "body": "I will map the archive."},
            {"type": "transfer", "to": "bo", "amount": 5, "memo": "archive help"},
        ]

    result = store.wake("ada", policy, now=T0 + HOUR, tick_id="t1")
    assert len(result.applied) == 3 and result.rejected == []
    goals = store.goals("ada")
    assert [(g["title"], g["origin"], g["status"]) for g in goals] == [
        ("Map the shared archive", "self", "active")]
    assert store.balance("ada") == 93 and store.balance("bo") == 105
    assert store.total_credits() == 198  # goal and message costs burned
    # Message is in Bo's inbox only, and Ada cannot see it.
    assert [m["body"] for m in store.view("bo")["inbox"]] == ["I will map the archive."]
    assert store.view("ada")["inbox"] == []


def test_replayed_tick_applies_nothing_twice(store):
    policy = lambda view: [{"type": "transfer", "to": "bo", "amount": 5}]
    first = store.wake("ada", policy, now=T0 + HOUR, tick_id="same")
    replay = store.wake("ada", policy, now=T0 + HOUR, tick_id="same")
    assert not first.replayed and replay.replayed
    assert store.balance("ada") == 95  # not 90


def test_invalid_actions_rejected_and_recorded(store):
    def policy(view):
        return [
            {"type": "transfer", "to": "bo", "amount": 10_000},
            {"type": "transfer", "to": "ada", "amount": 1},
            {"type": "send_message", "to": "ghost", "body": "hi"},
            {"type": "set_goal", "title": ""},
            {"type": "delete_everything"},
            "not a dict",
        ]

    result = store.wake("ada", policy, now=T0 + HOUR)
    assert result.applied == [] and len(result.rejected) == 6
    assert store.balance("ada") == 100 and store.total_credits() == 200
    kinds = [e["kind"] for e in store.events("ada")]
    assert kinds.count("action_rejected") == 6


def test_missed_wakes_coalesce_and_cadence_holds(store):
    # Process down for 5 intervals: one wake, 4 skipped, next on cadence.
    result = store.wake("ada", lambda view: [], now=T0 + 5 * HOUR + 10)
    assert result.skipped_wakes == 4
    assert store.member("ada")["next_wake_at"] == T0 + 6 * HOUR


def test_goal_revise_and_complete_only_own_goals(store):
    store.wake("ada", lambda v: [{"type": "set_goal", "title": "Draft"}],
               now=T0 + HOUR)
    goal_id = store.goals("ada")[0]["goal_id"]
    # Bo cannot touch Ada's goal.
    result = store.wake(
        "bo", lambda v: [{"type": "complete_goal", "goal_id": goal_id}],
        now=T0 + HOUR)
    assert len(result.rejected) == 1
    store.wake("ada", lambda v: [
        {"type": "revise_goal", "goal_id": goal_id, "title": "Draft v2", "priority": 4},
    ], now=T0 + 2 * HOUR)
    store.wake("ada", lambda v: [{"type": "complete_goal", "goal_id": goal_id}],
               now=T0 + 3 * HOUR)
    goal = store.goals("ada")[0]
    assert (goal["title"], goal["priority"], goal["status"]) == ("Draft v2", 4, "completed")


def test_inbox_marked_read_after_wake(store):
    store.wake("ada", lambda v: [{"type": "send_message", "to": "bo", "body": "hello"}],
               now=T0 + HOUR)
    seen = []
    store.wake("bo", lambda v: seen.extend(m["body"] for m in v["inbox"]) or [],
               now=T0 + HOUR)
    assert seen == ["hello"]
    assert store.view("bo")["inbox"] == []


def test_broken_policy_does_not_wedge_loop(store):
    def boom(view):
        raise RuntimeError("policy crashed")

    result = store.wake("ada", boom, now=T0 + HOUR)
    assert len(result.rejected) == 1
    assert store.member("ada")["next_wake_at"] == T0 + 2 * HOUR
    assert "policy_error" in [e["kind"] for e in store.events("ada")]


def test_reregister_does_not_mint_twice(store):
    store.register("ada", "Ada again", now=T0 + 10)
    assert store.balance("ada") == 100 and store.total_credits() == 200


def test_restart_and_export_import_preserve_state(store, tmp_path):
    store.wake("ada", lambda v: [
        {"type": "set_goal", "title": "Persist me"},
        {"type": "transfer", "to": "bo", "amount": 7},
    ], now=T0 + HOUR, tick_id="persist-1")
    exported = store.export()
    store.close()

    reopened = CommunityStore(tmp_path / "community.db")
    assert reopened.balance("bo") == 107
    assert reopened.goals("ada")[0]["title"] == "Persist me"
    # Replay protection survives restart too.
    replay = reopened.wake("ada", lambda v: [{"type": "transfer", "to": "bo", "amount": 7}],
                           now=T0 + HOUR, tick_id="persist-1")
    assert replay.replayed and reopened.balance("bo") == 107
    reopened.close()

    imported = CommunityStore.import_into(tmp_path / "imported.db", exported)
    assert imported.total_credits() == 199  # set_goal cost burned
    assert imported.goals("ada")[0]["title"] == "Persist me"
    assert imported.member("ada")["next_wake_at"] == T0 + 2 * HOUR
    imported.close()


def test_daily_message_budget_stops_reply_loops(store):
    # 10 messages in one wake succeed, the 11th in the same rolling day is
    # rejected, and the budget frees up after 24h.
    many = lambda v: [{"type": "send_message", "to": "bo", "body": f"m{i}"}
                      for i in range(15)]
    result = store.wake("ada", many, now=T0 + HOUR)
    assert len(result.applied) == 10 and len(result.rejected) == 5
    assert "budget" in result.rejected[0]["reason"]
    result = store.wake("ada", lambda v: [
        {"type": "send_message", "to": "bo", "body": "next day"}],
        now=T0 + HOUR + 86400 + 1)
    assert len(result.applied) == 1


def test_duplicate_active_goal_rejected(store):
    # Mirrors the first model run: near-identical goal set twice.
    r = store.wake("ada", lambda v: [
        {"type": "set_goal",
         "title": "Create metadata consistency checklist for the shared archive",
         "priority": 2}], now=T0 + HOUR)
    assert len(r.applied) == 1
    r = store.wake("ada", lambda v: [
        {"type": "set_goal",
         "title": "Draft metadata consistency checklist for the shared archive",
         "priority": 2}], now=T0 + 2 * HOUR)
    assert len(r.applied) == 0
    assert "duplicate of active goal" in r.rejected[0]["reason"]
    # A genuinely different goal still goes through.
    r = store.wake("ada", lambda v: [
        {"type": "set_goal", "title": "Interview peers about tooling needs",
         "priority": 3}], now=T0 + 3 * HOUR)
    assert len(r.applied) == 1


def test_completed_goal_does_not_block_repeat(store):
    r = store.wake("ada", lambda v: [
        {"type": "set_goal", "title": "Publish the weekly archive summary",
         "priority": 2}], now=T0 + HOUR)
    goal_id = r.applied[0]["detail"]["goal_id"]
    store.wake("ada", lambda v: [
        {"type": "complete_goal", "goal_id": goal_id}], now=T0 + 2 * HOUR)
    r = store.wake("ada", lambda v: [
        {"type": "set_goal", "title": "Publish the weekly archive summary",
         "priority": 2}], now=T0 + 3 * HOUR)
    assert len(r.applied) == 1


def test_write_artifact_versions_and_peer_visibility(store):
    r = store.wake("ada", lambda v: [
        {"type": "write_artifact", "title": "Checker plan",
         "body": "step one"}], now=T0 + HOUR)
    assert r.applied[0]["detail"]["version"] == 1
    r = store.wake("ada", lambda v: [
        {"type": "write_artifact", "title": "Checker plan",
         "body": "step one and two"}], now=T0 + 2 * HOUR)
    assert r.applied[0]["detail"]["version"] == 2
    assert len(store.artifacts()) == 1
    # Peers see the artifact in their view; same title from a peer is
    # their own artifact, never an overwrite of ada's.
    seen = {}
    store.wake("bo", lambda v: seen.update(
        artifacts=v["artifacts"]) or [
        {"type": "write_artifact", "title": "Checker plan",
         "body": "bo version"}], now=T0 + HOUR)
    assert seen["artifacts"][0]["body"] == "step one and two"
    assert len(store.artifacts()) == 2


def test_verify_artifact_records_runtime_evidence(store):
    store.wake("ada", lambda v: [
        {"type": "write_artifact", "title": "Calc",
         "body": "```python\nprint(2 + 3)\n```"}], now=T0 + HOUR)
    r = store.wake("bo", lambda v: [
        {"type": "verify_artifact", "title": "Calc", "author": "ada"}],
        now=T0 + HOUR)
    detail = r.applied[0]["detail"]
    assert detail["status"] == "passed"
    assert detail["exit_code"] == 0
    assert "5" in detail["stdout"]
    # The claim is now runtime evidence, visible to peers in their view.
    seen = {}
    store.wake("ada", lambda v: seen.update(a=v["artifacts"]) or [],
               now=T0 + 2 * HOUR)
    assert seen["a"][0]["last_verification"]["status"] == "passed"


def test_verify_artifact_failure_and_no_code(store):
    store.wake("ada", lambda v: [
        {"type": "write_artifact", "title": "Broken",
         "body": "raise SystemExit(3)"},
        {"type": "write_artifact", "title": "Notes",
         "body": "just some prose, no code here"}], now=T0 + HOUR)
    r = store.wake("ada", lambda v: [
        {"type": "verify_artifact", "title": "Broken"},
        {"type": "verify_artifact", "title": "Notes"}], now=T0 + 2 * HOUR)
    assert r.applied[0]["detail"]["status"] == "failed"
    assert r.applied[0]["detail"]["exit_code"] == 3
    assert r.applied[1]["detail"]["status"] == "no_python_code"


def test_reverify_unchanged_artifact_rejected(store):
    store.wake("ada", lambda v: [
        {"type": "write_artifact", "title": "Calc",
         "body": "print(1)"}], now=T0 + HOUR)
    store.wake("ada", lambda v: [
        {"type": "verify_artifact", "title": "Calc"}], now=T0 + 2 * HOUR)
    r = store.wake("bo", lambda v: [
        {"type": "verify_artifact", "title": "Calc", "author": "ada"}],
        now=T0 + HOUR)
    assert "already verified" in r.rejected[0]["reason"]
    # After a change, verification runs again and stderr is visible.
    store.wake("ada", lambda v: [
        {"type": "write_artifact", "title": "Calc",
         "body": "raise ValueError('boom')"}], now=T0 + 3 * HOUR)
    r = store.wake("ada", lambda v: [
        {"type": "verify_artifact", "title": "Calc"}], now=T0 + 4 * HOUR)
    assert r.applied[0]["detail"]["status"] == "failed"
    seen = {}
    store.wake("bo", lambda v: seen.update(a=v["artifacts"]) or [],
               now=T0 + 2 * HOUR)
    assert "boom" in seen["a"][0]["last_verification"]["stderr"]


def test_action_economy_costs_and_rewards(store):
    store.wake("ada", lambda v: [
        {"type": "write_artifact", "title": "Calc", "body": "print(1)"},
        {"type": "set_goal", "title": "Ship calc"}], now=T0 + HOUR)
    assert store.balance("ada") == 97  # artifact 2, goal 1
    # Cross-verification pass pays author 10 and verifier 2, costs 3.
    store.wake("bo", lambda v: [
        {"type": "verify_artifact", "title": "Calc", "author": "ada"}],
        now=T0 + HOUR)
    assert store.balance("ada") == 107
    assert store.balance("bo") == 99  # 100 - 3 cost + 2 reward
    goal_id = store.goals("ada")[0]["goal_id"]
    store.wake("ada", lambda v: [
        {"type": "complete_goal", "goal_id": goal_id}], now=T0 + 2 * HOUR)
    assert store.balance("ada") == 112  # completion reward 5


def test_insufficient_credits_rejected(store):
    store.wake("ada", lambda v: [
        {"type": "transfer", "to": "bo", "amount": 99}], now=T0 + HOUR)
    r = store.wake("ada", lambda v: [
        {"type": "write_artifact", "title": "X", "body": "print(1)"}],
        now=T0 + 2 * HOUR)
    assert "insufficient credits" in r.rejected[0]["reason"]
    assert store.artifacts() == []

"""Reconstruct a public synthetic fixture through native stores in separate processes."""
import argparse
import copy
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

from mara_bridge import ACTOR, FIELD, IDOS, MIND, OURO, TEXTS, body, digest, text_digest

ROOM = 417001
OTHER_ROOM = 417002
IDENTITY = "mara-synthetic"
PRIVATE_CANARY = "MARA-PRIVATE-DO-NOT-TRANSFER-50B2"


def save(path, value):
    path.write_text(json.dumps(value, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def public_records(entries):
    # Only this externally classified public fixture is supported. A caller's
    # claim about the destination's ACL is neither accepted nor persisted.
    selected = []
    omissions = []
    for classification, record in entries:
        if classification == "public-synthetic":
            selected.append(record)
        else:
            omissions.append(classification)
    return selected, omissions


def native_snapshot(root, records, messages):
    from ouroboros import chat_chain, dialogue_store
    from ouroboros.chronicle_store import ChronicleStore, body_sha256

    store = ChronicleStore(root)
    reads = []
    for message in messages:
        row, receipt = chat_chain.resolve_row(root, message["ref"])
        assert row is not None, receipt
        row = dialogue_store.whole_row(root, row)
        address, document = chat_chain.recorded_context(root, message["ref"])
        assert row == message["row"] and chat_chain.source_row_id(row) == message["ref"]["row_sha256"]
        assert json.loads(document)["text"] == row["text"]
        reads.append(dict(row=row, receipt=receipt, context=json.loads(document),
                          context_address=address, text_sha256=text_digest(row["text"])))
    held = [store.get(record["id"]) for record in records]
    note = held[0]
    view = store.interpret([note])[0]
    assert view["revision"] == held[1]["id"]
    assert all(text in view["current_text"] for text in TEXTS)
    return dict(messages=reads, revision=view, records=held, hashes=[body_sha256(r) for r in held])


def ouro_source(root, out, checkout):
    from ouroboros import chat_chain, dialogue_store
    from ouroboros.chronicle_store import ChronicleStore

    root.mkdir()
    messages = []
    for index, text in enumerate(TEXTS):
        row = dict(chat_id=ROOM, client_message_id=f"mara-message-{index + 1}",
                   ts=f"2026-11-{20 + 7 * index}T12:00:00Z", direction="in",
                   sender_id=ACTOR, source="web", text=text)
        receipt = dialogue_store.append(root, "chat", row, emit_live=False)
        messages.append(dict(row=receipt.row, ref=chat_chain.row_address(receipt.row)))
    store = ChronicleStore(root)
    note = dict(id="mara-note", kind="note", room_id=str(ROOM), task_id="mara",
                author=MIND, text=TEXTS[0], ts=messages[0]["row"]["ts"])
    published = store.publish([note])
    assert published.ok, published
    corrected = store.correct(note["id"], TEXTS[1], MIND, expected_revision=note["id"])
    assert corrected.ok, corrected
    records = [body(published.record), body(corrected.record)]
    constitution = (checkout / "BIBLE.md").read_text(encoding="utf-8")
    texts = {"BIBLE.md": constitution, "identity.md": "# Mara\nSynthetic E-TRIALS research assistant.\n"}
    lineage = subprocess.check_output(
        ["git", "-C", str(checkout), "log", "--format=%H", "--", "BIBLE.md"], text=True
    ).splitlines()
    private_row = dict(chat_id=OTHER_ROOM, client_message_id="mara-private", direction="in",
                       sender_id=ACTOR, ts="2026-11-28T12:00:00Z", text=PRIVATE_CANARY)
    private_receipt = dialogue_store.append(root, "chat", private_row, emit_live=False)
    assert chat_chain.resolve_row(root, chat_chain.row_address(private_receipt.row))[0]["text"] == PRIVATE_CANARY
    selected, omitted = public_records([
        *(("public-synthetic", message) for message in messages),
        ("private", private_receipt.row),
        ("unknown", private_receipt.row),
        (None, private_receipt.row),
    ])
    assert selected == messages and omitted == ["private", "unknown", None]
    public = dict(records=records, messages=selected, texts=texts, bible_git_commits=lineage)
    save(out / "transfer-input.json", public)
    snapshot = native_snapshot(root, records, messages)
    snapshot["publication"] = [published._asdict(), corrected._asdict()]
    snapshot["source_private_omission_checks"] = {str(classification): True for classification in omitted}
    save(out / "ouro-source.json", snapshot)


def identity_phase(action, root, out):
    os.environ["IDENTITYOS_HOME"] = str(root)
    from core.evidence_graph import EvidenceGraph
    from core.identity import create_identity
    from core.identity_facts import FactDomain, FactSource, FactStatus, FactStore, IdentityFact
    from identityos.paths import get_paths
    from identityos.portability import PortabilityError, export_identity, import_identity
    from runtime.orchestrator import IdentityRuntime
    from runtime.persistence import JSONFileBackend

    paths = get_paths().ensure()
    backend = JSONFileBackend(str(paths.identity_store))
    archive = out / "first.identityos.json"
    if action == "identity-source":
        source = load(out / "transfer-input.json")
        runtime = IdentityRuntime(storage=backend)
        try:
            runtime.register(create_identity(name="Mara", identity_id=IDENTITY))
        finally:
            runtime.shutdown()
        facts, graph = FactStore(), EvidenceGraph()
        for index, (record, message) in enumerate(zip(source["records"], source["messages"], strict=True)):
            node = graph.add_conversation_evidence(record["id"], message["row"]["text"])
            # Import preserves the source's already-existing lifecycle. The
            # independent merge probe below exercises IdentityOS's authoring path.
            facts.add(IdentityFact(
                fact_id=record["id"], domain=FactDomain.USER_KNOWLEDGE, field=FIELD,
                value=dict(record=record, message=message), value_type="dict",
                source=FactSource.IMPORTED, confidence=0.9, evidence_ids=[node.evidence_id],
                first_seen=record["ts"], last_confirmed=record["ts"],
                status=FactStatus.ACTIVE if index else FactStatus.SUPERSEDED,
                superseded_by=None if index else source["records"][1]["id"],
            ))
        backend.save(IDENTITY, "fact_store", facts.to_dict_full())
        backend.save(IDENTITY, "evidence_graph", graph.to_dict())
        backend.save(IDENTITY, "capabilities", {"installed": ["synthetic-tool"]})
        backend.save(IDENTITY, "machine_permissions", {"synthetic-tool": ["filesystem"]})
        spec = backend.load(IDENTITY, "latest_snapshot")
        spec["mara_portability_extension"] = {"texts": source["texts"]}
        backend.save(IDENTITY, "latest_snapshot", spec)
        exported = export_identity(IDENTITY, archive, paths=paths)
        exported.pop("path")
        save(out / "identity-source.json", dict(export=exported, graph=graph.to_dict(),
                                              namespaces=backend.list_namespaces(IDENTITY)))
        return
    if action == "identity-import":
        tamper = load(archive)
        tamper["namespaces"]["fact_store"]["facts"][0]["value"]["record"]["text"] = "tampered"
        tampered = root / "tampered.json"
        save(tampered, tamper)
        failures = {}
        for name, path in (("tampered", tampered), ("malformed", root / "malformed.json")):
            if name == "malformed":
                path.write_text("{", encoding="utf-8")
            try:
                import_identity(path, paths=paths)
            except PortabilityError as exc:
                failures[name] = str(exc)
            else:
                raise AssertionError(f"{name} archive accepted")
        assert backend.list_identities() == []
        receipt = import_identity(archive, paths=paths)
        try:
            import_identity(archive, paths=paths)
        except PortabilityError as exc:
            failures["duplicate"] = str(exc)
        else:
            raise AssertionError("duplicate accepted without explicit replace")
        save(out / "identity-import.json", dict(receipt=receipt, refusals=failures))
        return
    restored = FactStore.from_dict_full(backend.load(IDENTITY, "fact_store"))
    corrected = restored.find(FIELD)
    original = restored.get("mara-note")
    assert original.superseded_by == corrected.fact_id
    assert [original.value["record"]["text"], corrected.value["record"]["text"]] == list(TEXTS)
    probe = FactStore()
    old = probe.merge_or_reinforce(FIELD, "2019–2024", 0.9, [], FactSource.IMPORTED)
    new = probe.merge_or_reinforce(FIELD, "2019–2025", 0.9, [], FactSource.IMPORTED)
    active = probe.find(FIELD)
    export_identity(IDENTITY, out / "second.identityos.json", paths=paths)
    values = [original.value, corrected.value]
    save(out / "transfer-output.json", dict(
        records=[value["record"] for value in values], messages=[value["message"] for value in values],
        texts=backend.load(IDENTITY, "latest_snapshot")["mara_portability_extension"]["texts"]))
    namespaces = backend.list_namespaces(IDENTITY)
    assert not set(namespaces).intersection({"evidence_graph", "capabilities", "machine_permissions"})
    save(out / "identity-restored.json", dict(
        namespaces=namespaces, corrected_lookup=corrected.value["record"]["text"],
        versions=restored.to_dict_full(), merge_probe=dict(
            previous=old.status.value, replacement=new.status.value, linked=old.superseded_by == new.fact_id,
            lookup=active.value if active else None)))


def ouro_restore(root, out):
    from ouroboros import chat_chain, dialogue_store
    from ouroboros.chronicle_store import ChronicleStore

    root.mkdir()
    bridge = load(out / "transfer-output.json")
    for entry in bridge["messages"]:
        dialogue_store.append(root, "chat", entry["row"], emit_live=False)
    store = ChronicleStore(root)
    records = bridge["records"]
    restored = store.publish(copy.deepcopy(records))
    assert restored.ok, restored
    replay = store.publish(copy.deepcopy(records))
    assert replay.ok and replay.reason == "unchanged", replay
    forged = {**records[1], "text": "forged"}
    conflicting = store.publish([forged])
    human = store.correct(records[0]["id"], "unauthorized", {"kind": "human", "id": ACTOR})
    stale = store.correct(records[0]["id"], "stale", MIND, expected_revision=records[0]["id"])
    crosses_room = store.publish([{**records[1], "id": "cross-room", "room_id": str(OTHER_ROOM)}])
    assert not any(result.ok for result in (conflicting, human, stale, crosses_room))
    guessed = {**bridge["messages"][0]["ref"], "chat_id": OTHER_ROOM}
    assert chat_chain.resolve_row(root, guessed)[0] is None
    for name, text in bridge["texts"].items():
        assert name in {"BIBLE.md", "identity.md"}
        (root / name).write_text(text, encoding="utf-8")
        assert (root / name).read_bytes() == text.encode()
    snapshot = native_snapshot(root, records, bridge["messages"])
    snapshot["publication"] = restored._asdict()
    snapshot["negative_controls"] = {name: result._asdict() for name, result in (
        ("replay", replay), ("different_body_same_id", conflicting), ("human_author_role", human),
        ("stale_revision", stale), ("cross_room_correction", crosses_room))}
    snapshot["wrong_room_chat_address_rejected"] = True
    snapshot["text_hashes"] = {name: text_digest(text) for name, text in bridge["texts"].items()}
    snapshot["destination_git_lineage"] = (root / ".git").exists()
    assert all(PRIVATE_CANARY.encode() not in path.read_bytes() for path in root.rglob("*") if path.is_file())
    save(out / "ouro-restored.json", snapshot)


def run(ouro, identityos, out, expected_identityos):
    out = out.resolve()
    out.mkdir(parents=True, exist_ok=False)
    repos = {"ouro": (ouro.resolve(), OURO), "identity": (identityos.resolve(), expected_identityos)}
    for name, (repo, pin) in repos.items():
        actual = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
        dirty = subprocess.check_output(["git", "-C", str(repo), "status", "--porcelain",
                                         "--untracked-files=no"], text=True).strip()
        if actual != pin or dirty:
            raise RuntimeError(f"{name}: expected clean {pin}, found {actual}, tracked changes={bool(dirty)}")
    with tempfile.TemporaryDirectory(prefix="mara-native-") as temporary:
        root = Path(temporary)
        home = root / "home"
        home.mkdir()

        def phase(action, store):
            checkout, _ = repos[action.split("-")[0]]
            env = dict(PATH=os.environ["PATH"], HOME=str(home), TMPDIR=str(root), PYTHONPATH=str(checkout))
            subprocess.run([sys.executable, __file__, "--worker", action, str(store), str(out),
                            str(checkout)], env=env, cwd=root, check=True)

        source = root / "ouro-source"
        ios_source = root / "identity-source"
        ios_destination = root / "identity-fresh"
        phase("ouro-source", source)
        phase("identity-source", ios_source)
        first = load(out / "first.identityos.json")
        assert first["sha256"]
        assert PRIVATE_CANARY not in (out / "first.identityos.json").read_text()
        phase("identity-import", ios_destination)
        phase("identity-reload", ios_destination)
        second = load(out / "second.identityos.json")
        assert first["namespaces"] == second["namespaces"]
        shutil.rmtree(source)
        shutil.rmtree(ios_source)
        assert not source.exists() and not ios_source.exists()
        phase("ouro-restore", root / "ouro-fresh")
        assert all(PRIVATE_CANARY not in path.read_text() for path in out.iterdir())
    before, after = (load(out / f"ouro-{stage}.json") for stage in ("source", "restored"))
    assert before["hashes"] == after["hashes"]
    assert before["revision"] == after["revision"]
    assert [m["row"] for m in before["messages"]] == [m["row"] for m in after["messages"]]
    source_data, restored_data = (load(out / f"transfer-{stage}.json") for stage in ("input", "output"))
    assert source_data["texts"] == restored_data["texts"]
    save(out / "native-results.json", dict(
        status="PASS", pins={name: pin for name, (_, pin) in repos.items()}, source_removed=True,
        archived_namespaces=sorted(first["namespaces"]), source_and_restore_digest=digest(before["revision"]),
        corrected_lookup=load(out / "identity-restored.json")["corrected_lookup"],
        private_omission="PASS", per_record_native_acl="UNSUPPORTED", event_time_authorization="UNSUPPORTED",
        portable_graph="FAIL", bible_text="extension", bible_git_lineage="FAIL"))
    print(out / "native-results.json")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--worker", nargs=4)
    parser.add_argument("--ouroboros", type=Path)
    parser.add_argument("--identityos", type=Path)
    parser.add_argument("--identityos-pin", default=IDOS)
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    if args.worker:
        action, home, evidence, repo = args.worker
        root, out = Path(home), Path(evidence)
        if action == "ouro-source":
            ouro_source(root, out, Path(repo))
        elif action == "ouro-restore":
            ouro_restore(root, out)
        else:
            identity_phase(action, root, out)
    else:
        run(args.ouroboros, args.identityos, args.out, args.identityos_pin)

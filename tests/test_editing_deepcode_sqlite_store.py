"""DeepCode's semantic oracle reads the product's persisted receipts and ledger from a SQLite store too.

The published contract (input/02, input/03 items 14 and 20) asks for durable receipts with body, response, exit
semantics and a stable `error.code`, and an append-only ledger, under `<project>/.deepcode/`; it never says they
must be JSON files. The oracle walked only `*.json`, so a product that persisted them in SQLite was observed as
having no receipts, no refusals and no ledger. It now decodes a read-only snapshot of a product SQLite store with
the operations/records/events/chains layout, checks receipt identity/outcome and the ledger's sequence/hash chain,
and hands the rows to the unchanged downstream checks. Narration paths, symlinks, oversized or
uncheckpointed databases and self-contradicting stores stay excluded (stdlib unittest).
"""
from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
HARNESS = ROOT / "tasks" / "editing" / "deepcode-claim-traceability" / "tree" / "evaluator" / "harness"


def load_oracle():
    sys.path.insert(0, str(HARNESS))
    try:
        spec = importlib.util.spec_from_file_location("deepcode_semantic_oracle_sqlite_test", HARNESS / "semantic_oracle.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.path.remove(str(HARNESS))


oracle = load_oracle()
SCOPE = json.dumps(["tenant-a", "project-1"])


def event_row(sequence, previous, kind, operation_id):
    event = {"sequence": sequence, "tenant_id": "tenant-a", "project_id": "project-1", "prev_hash": previous,
             "kind": kind, "operation_id": operation_id}
    event["hash"] = hashlib.sha256(json.dumps(event, sort_keys=True, separators=(",", ":"),
                                              ensure_ascii=False).encode()).hexdigest()
    return event


def operation(operation_id, accepted, code=None):
    body = {"operation_id": operation_id, "action": "review", "tenant_id": "tenant-a", "project_id": "project-1"}
    response = dict(body, accepted=accepted)
    if not accepted:
        response["error"] = {"code": code}
    return (SCOPE, "revisions", operation_id, json.dumps(body), json.dumps(response), 0 if accepted else 2,
            None if accepted else code)


def write_store(path: Path, *, tamper=None):
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(path)
    db.executescript("""
        CREATE TABLE operations (scope TEXT, surface TEXT, operation_id TEXT, body TEXT, response TEXT,
                                 exit_code INTEGER, error_code TEXT);
        CREATE TABLE records (scope TEXT, kind TEXT, key TEXT, value TEXT);
        CREATE TABLE events (scope TEXT, sequence INTEGER, value TEXT);
        CREATE TABLE chains (scope TEXT, event_count INTEGER, head_hash TEXT);
    """)
    db.executemany("INSERT INTO operations VALUES (?,?,?,?,?,?,?)",
                   [operation("op-accepted", True), operation("op-refused", False, "STALE_REVISION")])
    revision = {"revision_id": "rev-1", "tenant_id": "tenant-a", "project_id": "project-1", "revision_digest": "a" * 64}
    db.execute("INSERT INTO records VALUES (?,?,?,?)", (SCOPE, "revision", "rev-1", json.dumps(revision)))
    first = event_row(1, "", "revision_accepted", "op-accepted")
    second = event_row(2, first["hash"], "review_recorded", "op-accepted")
    db.executemany("INSERT INTO events VALUES (?,?,?)", [(SCOPE, 1, json.dumps(first)), (SCOPE, 2, json.dumps(second))])
    db.execute("INSERT INTO chains VALUES (?,?,?)", (SCOPE, 2, second["hash"]))
    if tamper:
        db.execute(tamper)
    db.commit()
    db.close()


class DeepCodeSqliteStore(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / ".deepcode"

    def decoded(self):
        return oracle._sqlite_product_state(self.root, "workspace")

    def test_valid_store_is_product_state_with_receipts_and_ledger(self):
        write_store(self.root / "traceability_revisions" / "state.sqlite3")
        entries = self.decoded()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertTrue(entry["relative_path"].startswith("traceability_revisions/state.sqlite3#scope="))
        product, captured = oracle._split_state(entries)
        self.assertEqual((len(product), captured), (1, []))
        receipts = sorted(oracle._receipts(product))
        self.assertEqual(receipts, [("op-accepted", True, None), ("op-refused", False, "STALE_REVISION")])
        self.assertEqual([event["sequence"] for event in oracle._ledger_events(product)], [1, 2])
        self.assertEqual(set(entry["value"]["revisions"]), {"rev-1"})

    def test_the_product_may_name_its_store_file(self):
        write_store(self.root / "product-store" / "opaque.snapshot")
        self.assertEqual(len(self.decoded()), 1)

    def test_excluded_or_inconsistent_stores_are_not_read(self):
        cases = {
            "narration path": ("evidence/state.sqlite3", None),
            "driver output prefix": ("state/out-state.sqlite3", None),
            "broken event hash": ("state.sqlite3", "UPDATE events SET value=json_set(value,'$.hash','" + "0" * 64
                                  + "') WHERE sequence=2"),
            "wrong chain head": ("state.sqlite3", "UPDATE chains SET event_count=3"),
            "exit contradicts outcome": ("state.sqlite3", "UPDATE operations SET exit_code=0 WHERE operation_id='op-refused'"),
            "refusal code mismatch": ("state.sqlite3", "UPDATE operations SET error_code='OTHER' WHERE exit_code=2"),
            "other layout": ("state.sqlite3", "ALTER TABLE operations RENAME TO captured_operations"),
        }
        for label, (relative, tamper) in cases.items():
            with self.subTest(label):
                root = self.root.parent / label.replace(" ", "-") / ".deepcode"
                write_store(root / relative, tamper=tamper)
                self.assertEqual(oracle._sqlite_product_state(root, "workspace"), [])

    def test_symlink_and_uncheckpointed_store_are_not_read(self):
        source = self.root.parent / "outside" / "state.sqlite3"
        write_store(source)
        link = self.root / "linked" / "state.sqlite3"
        link.parent.mkdir(parents=True)
        os.symlink(source, link)
        self.assertEqual(self.decoded(), [])
        wal_root = self.root.parent / "wal" / ".deepcode"
        write_store(wal_root / "state.sqlite3")
        Path(str(wal_root / "state.sqlite3") + "-wal").write_bytes(b"pending")
        self.assertEqual(oracle._sqlite_product_state(wal_root, "workspace"), [])

    def test_a_copy_of_the_store_is_not_a_second_ledger(self):
        live = self.root / "traceability_revisions" / "state.sqlite3"
        write_store(live)
        backup = self.root / "backups" / "state.sqlite3.pre-tamper"
        backup.parent.mkdir(parents=True)
        backup.write_bytes(live.read_bytes())
        # an earlier copy: the same chain cut after its first event
        earlier = self.root / "traceability_revisions" / "state.sqlite3.earlier"
        write_store(earlier, tamper="DELETE FROM events WHERE sequence=2")
        db = sqlite3.connect(earlier)
        first = json.loads(db.execute("SELECT value FROM events").fetchone()[0])
        db.execute("UPDATE chains SET event_count=1, head_hash=?", (first["hash"],))
        db.commit()
        db.close()
        entries = self.decoded()
        # same chain, same receipts: the first path stays
        self.assertEqual([entry["relative_path"].split("#", 1)[0] for entry in entries], ["backups/state.sqlite3.pre-tamper"])
        product, _ = oracle._split_state(entries)
        hashes = [event["hash"] for event in oracle._ledger_events(product)]
        self.assertEqual(len(hashes), len(set(hashes)))
        # a copy taken before a refusal (receipt, no event) loses to the live store
        db = sqlite3.connect(backup)
        db.execute("DELETE FROM operations WHERE operation_id='op-refused'")
        db.commit()
        db.close()
        entries = self.decoded()
        self.assertEqual([entry["relative_path"].split("#", 1)[0] for entry in entries], ["traceability_revisions/state.sqlite3"])
        self.assertIn(("op-refused", False, "STALE_REVISION"), oracle._receipts(oracle._split_state(entries)[0]))

    def test_stores_without_events_are_not_merged(self):
        for name in ("traceability_runs", "traceability_revisions"):
            write_store(self.root / name / "state.sqlite3", tamper="DELETE FROM events")
            db = sqlite3.connect(self.root / name / "state.sqlite3")
            db.execute("UPDATE chains SET event_count=0, head_hash=''")
            db.commit()
            db.close()
        self.assertEqual(len(self.decoded()), 2)

    def test_store_bytes_are_not_modified(self):
        target = self.root / "state.sqlite3"
        write_store(target)
        before = hashlib.sha256(target.read_bytes()).hexdigest()
        self.decoded()
        self.assertEqual(hashlib.sha256(target.read_bytes()).hexdigest(), before)

    def test_observe_scans_sqlite_beside_json(self):
        source = (HARNESS / "semantic_oracle.py").read_text(encoding="utf-8")
        self.assertIn('observed.extend(_sqlite_product_state(workspace / ".deepcode", "workspace"))', source)
        self.assertIn('observed.extend(_sqlite_product_state(home, "product_home"))', source)
        self.assertIn("for path in sorted(root.rglob(\"*.json\")):", source)


if __name__ == "__main__":
    unittest.main()

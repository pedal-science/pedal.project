"""The rig library API (v3's rig half, docs/pedal-service.md "The upload API"): the files, the
routes, and what a change does to the bank and the verdicts."""
import http.client
import json
import os
import pathlib
import queue
import sys
import tempfile
import time
import types
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "rootfs/usr/local/lib"))

from pedald import running, config, daemon, history, library, mapping  # noqa: E402
from pedald.httpd import Request, Server  # noqa: E402

TOKEN = "library-test-token-0123456789"


def document(name, **extra):
    doc = {"name": name, "chains": [{"id": "c", "nodes": [{"id": "in", "type": "nc.input"},
                                                           {"id": "out", "type": "nc.output"}],
                                     "connections": [{"from": "in", "to": "out"}]}]}
    doc.update(extra)
    return doc


class Files(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.lib = library.RigLibrary(self.root)

    def put(self, name, doc=None):
        return self.lib.put(name, json.dumps(doc if doc is not None else document(name)).encode())

    def test_put_get_list(self):
        self.assertFalse(self.put("Clean"))
        self.assertTrue(self.put("Clean"))  # overwrite is the default, and says so
        self.put("Lead")
        self.assertEqual(self.lib.names(), ["Clean", "Lead"])
        self.assertEqual(self.lib.get("Lead")["name"], "Lead")
        self.assertEqual([r["name"] for r in self.lib.listing()], ["Clean", "Lead"])

    def test_resume_files_and_staged_files_are_not_rigs(self):
        for name in ("last.json", "last.prev.json", ".Half.json.part", "notes.txt"):
            pathlib.Path(self.root, name).write_text("{}")
        self.assertEqual(self.lib.names(), [])

    def test_a_document_without_a_name_takes_the_paths(self):
        doc = document("x")
        del doc["name"]
        self.put("Named", doc)
        self.assertEqual(self.lib.get("Named")["name"], "Named")

    def test_refusals(self):
        cases = {
            "": 400, "last": 400, "last.prev": 400, ".hidden": 400, "a/b": 400, "a\\b": 400,
            "tab\there": 400, "x" * 201: 400,
        }
        for name, status in cases.items():
            with self.assertRaises(library.LibraryError) as caught:
                self.put(name)
            self.assertEqual(caught.exception.status, status, name)
        with self.assertRaises(library.LibraryError) as caught:
            self.lib.put("Clean", json.dumps(document("Other")).encode())
        self.assertEqual(caught.exception.status, 400)   # the document's name must match
        with self.assertRaises(library.LibraryError) as caught:
            self.lib.put("Clean", b"[1, 2]")
        self.assertEqual(caught.exception.status, 400)
        with self.assertRaises(library.LibraryError) as caught:
            self.lib.put("Clean", b'{"name": "Clean"}')
        self.assertEqual(caught.exception.status, 400)   # no chains, no nodes
        small = library.RigLibrary(self.root, max_bytes=10)
        with self.assertRaises(library.LibraryError) as caught:
            small.put("Clean", json.dumps(document("Clean")).encode())
        self.assertEqual(caught.exception.status, 413)

    def test_names_differing_only_in_case_are_one_name(self):
        self.put("Clean")
        with self.assertRaises(library.LibraryError) as caught:
            self.put("clean")
        self.assertEqual(caught.exception.status, 409)

    def test_delete(self):
        self.put("Clean")
        self.lib.delete("Clean")
        self.assertEqual(self.lib.names(), [])
        with self.assertRaises(library.LibraryError) as caught:
            self.lib.delete("Clean")
        self.assertEqual(caught.exception.status, 404)

    def test_rename_moves_the_file_and_the_documents_name(self):
        self.put("Clean")
        self.put("Lead")
        self.lib.rename("Clean", "Sparkle")
        self.assertEqual(self.lib.names(), ["Lead", "Sparkle"])
        self.assertEqual(self.lib.get("Sparkle")["name"], "Sparkle")
        with self.assertRaises(library.LibraryError) as caught:
            self.lib.rename("Sparkle", "Lead")
        self.assertEqual(caught.exception.status, 409)
        with self.assertRaises(library.LibraryError) as caught:
            self.lib.rename("Nope", "Other")
        self.assertEqual(caught.exception.status, 404)
        self.lib.rename("Sparkle", "sparkle")  # a change of case is a rename of the same rig
        self.assertEqual(self.lib.names(), ["Lead", "sparkle"])

    def test_nothing_is_left_staged(self):
        self.put("Clean")
        self.assertEqual([n for n in os.listdir(self.root) if n.startswith(".")], [])

    def test_preset_identity_survives_rename_but_not_replacement(self):
        path = pathlib.Path(self.root, "Clean.json")
        # Existing installations have files that predate identities.
        path.write_text(json.dumps(document("Clean", meta={"comment": "my settings"})))
        identity, visible = self.lib.identify("Clean")
        self.assertEqual(visible["meta"], {"comment": "my settings"})
        self.assertEqual(json.loads(path.read_text())["meta"][library.PRESET_ID_KEY], identity)
        self.lib.rename("Clean", "Sparkle")
        reopened = library.RigLibrary(self.root)
        self.assertEqual(reopened.identify("Sparkle")[0], identity)
        self.assertEqual(reopened.resolve_identity(identity), "Sparkle")
        # Uploading a document copied from the disk cannot claim its old identity.
        body = pathlib.Path(self.root, "Sparkle.json").read_bytes()
        reopened.put("Sparkle", body)
        newer, visible = reopened.identify("Sparkle")
        self.assertNotEqual(newer, identity)
        self.assertIsNone(reopened.resolve_identity(identity))
        self.assertNotIn(library.PRESET_ID_KEY, visible["meta"])
        reopened.delete("Sparkle")
        self.assertIsNone(reopened.resolve_identity(newer))


class PresetCommits(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.rigs = pathlib.Path(directory.name, "rigs")
        self.state = pathlib.Path(directory.name, "state")
        self.lib = self.open_library()
        self.lib.put("Clean", json.dumps(document("Clean", revision=1)).encode())
        self.version = self.lib.version("Clean")
        self.history = {"undo": [{"delta": {"fields": {"revision": [1, 2]}}}], "redo": []}
        self.path = self.state / "history" / "Clean.json"

    def open_library(self):
        return library.RigLibrary(self.rigs, state_root=self.state)

    def commit(self, revision=2):
        body = json.dumps(document("Clean", revision=revision)).encode()
        return self.lib.commit_preset("Clean", body, self.history, self.version)

    def test_failure_before_the_recovery_record_keeps_the_previous_pair(self):
        with patch.object(library, "write_atomic_plain", side_effect=OSError("storage unavailable")):
            with self.assertRaises(OSError):
                self.commit()
        restarted = self.open_library()
        restarted.recover()
        self.assertEqual(restarted.get("Clean")["revision"], 1)
        self.assertFalse(self.path.exists())

    def test_restart_finishes_a_commit_interrupted_between_the_two_files(self):
        identity, _ = self.lib.identify("Clean")
        self.history["edit_position"] = {"engine_run_id": "engine-A", "preset_id": identity, "position": 8}
        with patch.object(self.lib, "_write_history", side_effect=OSError("interrupted publication")):
            with self.assertRaises(OSError):
                self.commit()
        self.assertEqual(self.lib.get("Clean")["revision"], 2)
        self.assertFalse(self.path.exists())
        restarted = self.open_library()
        restarted.recover()
        restarted.recover()  # a clean startup has no effect on the committed pair
        self.assertEqual(restarted.get("Clean")["revision"], 2)
        self.assertEqual(restarted.identify("Clean")[0], identity)
        self.assertEqual(json.loads(self.path.read_text()), self.history)
        restored_history = history.History(self.path.parent)
        restored_history.use("Clean")
        self.assertEqual(restored_history.snapshot(), self.history)
        self.assertEqual(list((self.state / "preset-commits").iterdir()), [])

    def test_replay_commit_checks_identity_even_after_service_restart(self):
        old_identity, _ = self.lib.identify("Clean")
        self.lib.put("Clean", json.dumps(document("Clean", revision=5)).encode())
        restarted = self.open_library()
        body = json.dumps(document("Clean", revision=2)).encode()
        self.assertFalse(restarted.commit_preset("Clean", body, self.history, restarted.version("Clean"),
                                                 preset_id=old_identity))
        self.assertEqual(restarted.get("Clean")["revision"], 5)
        self.assertFalse(self.path.exists())

    def test_replay_commit_checks_a_concurrent_save_of_the_same_preset(self):
        identity, _ = self.lib.identify("Clean")
        _, version, baseline, _, _ = self.lib.replay_base(identity)
        self.assertTrue(self.commit(revision=9))
        candidate = json.dumps(document("Clean", revision=2)).encode()
        self.assertFalse(self.lib.commit_preset("Clean", candidate, self.history, version,
                                                preset_id=identity, baseline=baseline))
        self.assertEqual(self.lib.get("Clean")["revision"], 9)

    def test_rename_and_delete_own_the_durable_history(self):
        self.assertTrue(self.commit())
        self.lib.rename("Clean", "Sparkle")
        renamed = self.path.with_name("Sparkle.json")
        self.assertFalse(self.path.exists())
        self.assertEqual(json.loads(renamed.read_text()), self.history)
        self.lib.delete("Sparkle")
        self.assertFalse(renamed.exists())

    def test_recovery_after_both_projections_is_idempotent(self):
        with patch.object(library.os, "unlink", side_effect=OSError("interrupted commit cleanup")):
            with self.assertRaises(OSError):
                self.commit()
        self.assertEqual(json.loads(self.path.read_text()), self.history)
        self.open_library().recover()
        self.assertEqual(self.lib.get("Clean")["revision"], 2)
        self.assertEqual(json.loads(self.path.read_text()), self.history)
        self.assertEqual(list((self.state / "preset-commits").iterdir()), [])

    def test_replacement_invalidates_an_older_autosave(self):
        self.lib.put("Clean", json.dumps(document("Clean", revision=5)).encode())
        self.assertFalse(self.commit())
        self.assertEqual(self.lib.get("Clean")["revision"], 5)
        self.assertFalse(self.path.exists())

    def test_delete_cannot_be_undone_by_recovery_or_an_older_autosave(self):
        with patch.object(self.lib, "_write_history", side_effect=OSError("interrupted publication")):
            with self.assertRaises(OSError):
                self.commit()
        self.lib.delete("Clean")
        self.open_library().recover()
        self.assertFalse(self.commit())
        self.assertEqual(self.lib.names(), [])

    def test_equal_preset_content_can_commit_different_history(self):
        self.assertTrue(self.commit(revision=1))
        self.assertEqual(json.loads(self.path.read_text()), self.history)


class Bank(unittest.TestCase):
    def test_rename_and_delete_in_the_bank(self):
        bank = {"bank": 0, "rig": 1, "banks": [["Clean", "Lead"], ["Solo"]]}
        renamed, changed = library.rename_in_bank(bank, "Lead", "Lead 2")
        self.assertTrue(changed)
        self.assertEqual(renamed["banks"], [["Clean", "Lead 2"], ["Solo"]])
        deleted, changed = library.rename_in_bank(bank, "Solo", None)
        self.assertTrue(changed)
        self.assertEqual(deleted["banks"], [["Clean", "Lead"]])  # an emptied bank goes
        same, changed = library.rename_in_bank(bank, "Nope", "x")
        self.assertFalse(changed)


class BankShapes(unittest.TestCase):
    def test_a_bank_that_is_an_object_is_renamed_too(self):
        # mapping.Mapping reads both shapes, so a rename that missed this one left a hole in the bank.
        bank = {"banks": [{"name": "Live", "rigs": ["Clean", "Lead"]}, {"name": "Solo", "rigs": ["Solo"]}]}
        renamed, changed = library.rename_in_bank(bank, "Lead", "Lead 2")
        self.assertTrue(changed)
        self.assertEqual(renamed["banks"][0], {"name": "Live", "rigs": ["Clean", "Lead 2"]})
        deleted, changed = library.rename_in_bank(bank, "Solo", None)
        self.assertTrue(changed)
        self.assertEqual(len(deleted["banks"]), 1)      # an emptied bank goes, in this shape too


class AbsolutePaths(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.lib = library.RigLibrary(self.dir.name)

    def put(self, nodes, **document):
        body = dict({"chains": [{"id": "c", "nodes": nodes, "connections": []}]}, **document)
        return self.lib.put("Rig", json.dumps(body).encode())

    def test_a_node_may_not_name_an_absolute_path(self):
        for node in ({"id": "a", "type": "nc.nam", "model": "/etc/shadow"},
                     {"id": "a", "type": "nc.cab.ir", "params": {"ir": "/root/ir.wav"}}):
            with self.assertRaises(library.LibraryError) as caught:
                self.put([node])
            self.assertEqual(caught.exception.status, 400)
            self.assertIn("absolute path", caught.exception.message)
        self.assertEqual(self.lib.names(), [])

    def test_a_bare_graph_is_checked_too(self):
        with self.assertRaises(library.LibraryError):
            self.lib.put("Rig", json.dumps({"nodes": [{"id": "a", "model": "/x/y.nam"}]}).encode())

    def test_relative_paths_and_meta_are_fine(self):
        self.put([{"id": "a", "type": "nc.nam", "model": "amps/twin.nam",
                   "meta": {"note": "/not/a/file/anyone/opens"}}])
        self.assertEqual(self.lib.names(), ["Rig"])


class PrefixRoutes(unittest.TestCase):
    def setUp(self):
        self.seen = []
        routes = {
            "/status": lambda r: (200, {"exact": True}),
            "/library/rigs/*": lambda r: (self.seen.append((r.method, r.path)) or (200, {"path": r.path})),
            "GET /library/rigs": lambda r: (200, {"list": True}),
        }
        self.server = Server("127.0.0.1", 0, TOKEN, routes, log=lambda _m: None)
        self.server.start()

    def tearDown(self):
        self.server.stop()

    def request(self, method, path, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.server.port, timeout=5)
        headers = {"Authorization": f"Bearer {TOKEN}"}
        if body is not None:
            headers["Content-Length"] = str(len(body))
        conn.request(method, path, body=body, headers=headers)
        response = conn.getresponse()
        data = response.read()
        conn.close()
        return response.status, json.loads(data) if data else None

    def test_prefix_answers_below_itself_only(self):
        self.assertEqual(self.request("GET", "/library/rigs")[1], {"list": True})
        self.assertEqual(self.request("GET", "/library/rigs/Clean")[1], {"path": "/library/rigs/Clean"})
        self.assertEqual(self.request("DELETE", "/library/rigs/Clean")[0], 200)
        self.assertEqual(self.request("PUT", "/library/rigs/Clean", b"{}")[0], 200)
        self.assertEqual(self.request("GET", "/library/rigsx")[0], 404)
        self.assertEqual(self.request("GET", "/library/rigs/")[0], 404)  # nothing below it
        self.assertEqual([m for m, _ in self.seen], ["GET", "DELETE", "PUT"])


def library_service(root):
    """A Service with the library, the bank and the verdicts, and no engine or link."""
    logs = []
    service = object.__new__(daemon.Service)
    service.files = types.SimpleNamespace(counts=lambda: None)
    service.follow_scan = lambda *_a: None
    service.rig_state = running.Running(lambda _name: None)
    service.history = types.SimpleNamespace(use=lambda *_a: None, counts=lambda: {"undo": 0, "redo": 0},
                                            renamed=lambda *_a: None, deleted=lambda *_a: None)
    service.save_due = None
    service.params_pending = {}
    service.log = logs.append
    service.logs = logs
    service.cfg = config.Config()
    service.cfg.rigs_root, service.cfg.state_root = root, tempfile.mkdtemp()
    service.status = {}
    service.bank_at = 0.0
    service.library = library.RigLibrary(root, log=logs.append)
    service.library_changes = queue.SimpleQueue()
    service.mapping = mapping.Mapping(service._rig_names(), log=logs.append)
    service.cost = daemon.RigCost(types.SimpleNamespace(), log=logs.append)
    service.cost.note_rigs(service._rig_names(), time.monotonic())
    service.mapping.verdicts = service.cost.verdicts
    return service


def request(method, name, body=b"", suffix="", headers=None):
    path = "/library/rigs/" + name.replace(" ", "%20") + suffix
    return Request(method, path, {}, headers or {}, body)


class Routes(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        for name in ("Clean", "Lead"):
            pathlib.Path(self.root, name + ".json").write_text(json.dumps(document(name)))
        self.service = library_service(self.root)

    def test_listing_says_which_rig_runs(self):
        self.service.status = {"rig": os.path.join(self.root, "Lead.json"), "rig_name": "Lead"}
        status, body = self.service.handle_rigs(None)
        self.assertEqual(status, 200)
        self.assertEqual([r["name"] for r in body["rigs"]], ["Clean", "Lead"])
        self.assertEqual(body["running"], "Lead")
        # After a reboot the engine runs last.json; the document's name is the link (R3).
        self.service.status = {"rig": os.path.join(self.root, "last.json"), "rig_name": "Clean"}
        self.assertEqual(self.service.handle_rigs(None)[1]["running"], "Clean")
        # A document the library doesn't have isn't a library rig.
        self.service.status = {"rig": "", "rig_name": "From ljoss"}
        self.assertIsNone(self.service.handle_rigs(None)[1]["running"])

    def test_put_get_and_a_name_with_a_space(self):
        body = json.dumps(document("Big Hall")).encode()
        status, reply = self.service.handle_rig(request("PUT", "Big Hall", body))
        self.assertEqual((status, reply["replaced"]), (201, False))
        status, doc, headers = self.service.handle_rig(request("GET", "Big Hall"))
        self.assertEqual((status, doc["name"]), (200, "Big Hall"))
        revision = next(row["revision"] for row in self.service.library.listing() if row["name"] == "Big Hall")
        self.assertEqual(headers["ETag"], f'"{revision}"')
        self.assertEqual(self.service.handle_rig(request("GET", "Nope"))[0], 404)

    def test_old_revision_cannot_replace_rename_delete_or_copy_the_new_file(self):
        service = self.service
        old = next(row["revision"] for row in service.library.listing() if row["name"] == "Lead")
        body = json.dumps(document("Lead")).encode()
        replace = lambda revision: service.handle_rig(request("PUT", "Lead", body, headers={"if-match": f'"{revision}"'}))
        self.assertEqual(replace(old)[0], 201)
        new = next(row["revision"] for row in service.library.listing() if row["name"] == "Lead")
        self.assertNotEqual(new, old)  # even replacing with the same public document
        self.assertEqual(replace(old)[0], 412)
        self.assertEqual(service.handle_rig(request("POST", "Lead", json.dumps({"to": "Hot", "if_revision": old}).encode(),
                                                    "/rename"))[0], 412)
        self.assertEqual(service.handle_rig(request("DELETE", "Lead", json.dumps({"if_revision": old}).encode()))[0], 412)
        copy = {"name": "Copied", "from": "Lead", "from_revision": old}
        create = lambda fields: service.handle_new_rig(Request("POST", "/library/rigs", {}, {}, json.dumps(fields).encode()))
        self.assertEqual(create(copy)[0], 412)
        self.assertEqual(service.library.names(), ["Clean", "Lead"])
        self.assertEqual(create({**copy, "from_revision": new})[0], 201)

    def test_put_invalidates_that_rigs_verdict_only(self):
        self.service.cost.verdicts.update({"Clean": {"verdict": "fits"}, "Lead": {"verdict": "fits"}})
        self.service.handle_rig(request("PUT", "Clean", json.dumps(document("Clean")).encode()))
        self.service.apply_library_changes(time.monotonic())
        self.assertNotIn("Clean", self.service.cost.verdicts)
        self.assertIn("Lead", self.service.cost.verdicts)

    def test_a_new_rig_joins_the_bank(self):
        self.service.handle_rig(request("PUT", "Ambient", json.dumps(document("Ambient")).encode()))
        self.service.apply_library_changes(time.monotonic())
        self.assertEqual(self.service.cost.rigs, ["Ambient", "Clean", "Lead"])
        self.assertIn("Ambient", self.service.mapping.current_bank())

    def test_rename_rewrites_the_bank_and_keeps_the_position(self):
        bank_path = os.path.join(self.service.cfg.state_root, "bank.json")
        pathlib.Path(bank_path).write_text(json.dumps({"bank": 0, "rig": 1, "banks": [["Clean", "Lead"]]}))
        self.service.mapping = mapping.Mapping(["Clean", "Lead"], bank=mapping.load_json(bank_path))
        self.assertEqual(self.service.mapping.current_name(), "Lead")
        status, reply = self.service.handle_rig(request("POST", "Lead", json.dumps({"to": "Lead 2"}).encode(),
                                                        "/rename"))
        self.assertEqual((status, reply["name"]), (200, "Lead 2"))
        self.service.apply_library_changes(time.monotonic())
        self.assertEqual(json.loads(pathlib.Path(bank_path).read_text())["banks"], [["Clean", "Lead 2"]])
        self.assertEqual(self.service.mapping.current_name(), "Lead 2")
        self.assertTrue(pathlib.Path(self.root, "Lead 2.json").exists())

    def test_delete_takes_the_rig_out_of_the_bank(self):
        bank_path = os.path.join(self.service.cfg.state_root, "bank.json")
        pathlib.Path(bank_path).write_text(json.dumps({"bank": 0, "rig": 0, "banks": [["Clean", "Lead"]]}))
        self.assertEqual(self.service.handle_rig(request("DELETE", "Clean"))[0], 200)
        self.service.apply_library_changes(time.monotonic())
        self.assertEqual(json.loads(pathlib.Path(bank_path).read_text())["banks"], [["Lead"]])
        self.assertEqual(self.service.cost.rigs, ["Lead"])

    def test_refusals_come_back_as_their_status(self):
        self.assertEqual(self.service.handle_rig(request("PUT", "last", b"{}"))[0], 400)
        self.assertEqual(self.service.handle_rig(request("PUT", "Lead", json.dumps(document("Clean")).encode()))[0], 400)
        self.assertEqual(self.service.handle_rig(request("POST", "Lead", b'{"to": "Clean"}', "/rename"))[0], 409)
        self.assertEqual(self.service.handle_rig(request("GET", "Lead", b"", "/rename"))[0], 405)
        self.assertTrue(self.service.library_changes.empty())  # a refusal changes nothing


if __name__ == "__main__":
    unittest.main()

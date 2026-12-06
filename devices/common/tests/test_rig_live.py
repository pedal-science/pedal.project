"""The rig against a real namchaind on the null backend. Skipped if namchain hasn't been built here."""

import concurrent.futures
import http.client
import json
import os
import pathlib
import signal
import socket
import subprocess
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from benchtest.real import NotRun, RealBench
from pedald import config, daemon, edit_feed, library, protocol
from pedald.engine import EngineClient, EngineError

NAMCHAIN = pathlib.Path(__file__).resolve().parents[4] / "namchain" / "build-mac"
NAMCHAIND = pathlib.Path(os.environ.get("PEDAL_TEST_NAMCHAIND", NAMCHAIN / "namchaind"))
TOKEN = "t" * 32


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def rig(name, gain=-6.0):
    def chain(block="amp"):
        return {"id": "main", "name": "Guitar", "input_channel": 0, "output_channel": 0,
                "nodes": [{"id": "in", "element": "in", "type": "nc.input"},
                          {"id": "amp-gain", "element": "amp", "type": "nc.gain", "gain_db": gain},
                          {"id": "boost-gain", "element": "boost", "type": "nc.gain", "gain_db": 0.0},
                          {"id": "out", "element": "out", "type": "nc.output"}],
                "connections": [{"from": "in", "from_port": 0, "to": "amp-gain", "to_port": 0},
                                {"from": "amp-gain", "from_port": 0, "to": "boost-gain", "to_port": 0},
                                {"from": "boost-gain", "from_port": 0, "to": "out", "to_port": 0}]}
    return {"name": name, "chains": [chain()]}


@unittest.skipUnless(NAMCHAIND.exists(), "namchain isn't built here")
class Live(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.root = root = pathlib.Path(self.dir.name)
        (root / "lib" / "rigs").mkdir(parents=True)
        (root / "lib" / "models").mkdir()
        (root / "lib" / "irs").mkdir()
        self.rigs = root / "lib" / "rigs"
        for name, gain in (("Clean", -6.0), ("Lead", -3.0)):
            self.store(name, gain)
        (self.rigs / "last.json").write_text(json.dumps(rig("Clean", -6.0)))
        (root / "state").mkdir()
        (root / "state" / "midi-map.json").write_text(json.dumps({"cc": {
            "82": {"block": "boost"}, "90": {"param": {"element": "boost", "slot": "gain", "param": "gain_db"}}}}))
        (root / "token").write_text(TOKEN)
        self.engine_port = free_port()
        (root / "namchaind.json").write_text(json.dumps({
            "backend": "null", "sample_rate": 48000, "capture_channels": 2, "playback_channels": 2,
            "rig": "last.json", "rigs_root": str(self.rigs), "models_root": str(root / "lib" / "models"),
            "irs_root": str(root / "lib" / "irs"), "socket": str(root / "n.sock"), "lock_memory": False,
            "rt_priority": 0, "tcp_listen": True, "tcp_address": "127.0.0.1", "tcp_port": self.engine_port,
            "tcp_token_file": str(root / "token"), "tcp_max_connections": 8}))
        self.engine_process = None
        self.service = None
        self.lines = []
        self.addCleanup(self.stop_all)
        self.start_engine()
        self.start_service()

    def store(self, name, gain):
        (self.rigs / f"{name}.json").write_text(json.dumps(rig(name, gain)))

    def start_engine(self):
        log = open(self.root / "namchaind.log", "a")
        self.addCleanup(log.close)
        self.engine_process = subprocess.Popen([str(NAMCHAIND), "--config", str(self.root / "namchaind.json")],
                                               stdout=log, stderr=log, cwd=self.root)
        self.wait(lambda: self._port_open(), 10, "namchaind didn't start")

    def _port_open(self):
        try:
            socket.create_connection(("127.0.0.1", self.engine_port), 0.2).close()
            return True
        except OSError:
            return False

    def start_service(self, *, require_guarded_http=False):
        cfg = config.Config()
        cfg.uart_device = str(self.root / "no-uart")
        cfg.http_host, cfg.http_port = "127.0.0.1", 0
        cfg.engine_port = self.engine_port
        cfg.engine_token_file = str(self.root / "token")
        cfg.rigs_root, cfg.models_root, cfg.irs_root = str(self.rigs), str(self.root / "lib" / "models"), str(self.root / "lib" / "irs")
        cfg.state_root, cfg.cache_root = str(self.root / "state"), str(self.root / "cache")
        cfg.autosave = True
        cfg.require_guarded_http = require_guarded_http
        self.service = daemon.Service(cfg, self.lines.append)
        self.thread = threading.Thread(target=self.service.run, daemon=True)
        self.thread.start()
        self.wait(lambda: self.service.http.port and self.service.followed, 10, "pedald didn't follow the engine")

    def stop_service(self):
        if self.service is not None:
            self.service.stop()
            self.thread.join(10)
            self.service = None

    def stop_all(self):
        self.stop_service()
        if self.engine_process is not None:
            self.engine_process.send_signal(signal.SIGTERM)
            self.engine_process.wait(10)

    def wait(self, check, seconds=5, why="timed out"):
        deadline = time.monotonic() + seconds
        while time.monotonic() < deadline:
            if check():
                return
            time.sleep(0.02)
        self.fail(f"{why}\n" + "\n".join(self.lines[-12:]))

    def ask(self, method, path, body=None, *, headers=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.service.http.port, timeout=15)
        try:
            conn.request(method, path, body=None if body is None else json.dumps(body),
                         headers={"Authorization": "Bearer " + TOKEN, "Pedal-Client": "test", **(headers or {})})
            reply = conn.getresponse()
            return reply.status, json.loads(reply.read() or b"null")
        finally:
            conn.close()

    def client(self, name="ljoss"):
        client = EngineClient("127.0.0.1", self.engine_port, TOKEN, timeout=5.0, client=name)
        self.addCleanup(client.close)
        return client

    def filed(self, name, node="amp-gain"):
        document = json.loads((self.rigs / f"{name}.json").read_text())
        return next(n for n in document["chains"][0]["nodes"] if n["id"] == node)

    def set_gain(self, client, value, node="amp-gain", tag=None):
        client.rig_patch([{"op": "set_param", "node": node, "param": "gain_db", "value": value}], chain="main", tag=tag)

    def test_uart_selection_commits_position_from_the_engine_outcome(self):
        observer = self.client("reader")
        scope = observer.rig_get()
        _, bank = self.ask("GET", "/bank")

        def press_and_inspect():
            result = self.service.on_event({"kind": 1, "source": 1})
            return result, self.service.bank_public(), self.service.selection.identity

        result, before, identity = self.service.on_loop(press_and_inspect)
        self.assertEqual(result, {"ok": True, "status": "queued", "rig": "Lead"})
        self.assertEqual(before, bank)
        self.wait(lambda: self.ask("GET", "/bank")[1]["rig"] == 1)
        after = observer.selection_outcome(identity)
        self.assertEqual(after["status"], "applied")
        self.assertNotEqual(after["load_id"], scope["load_id"])
        self.wait(lambda: self.ask("GET", "/running")[1]["load_id"] == after["load_id"])
        self.assertEqual(self.ask("GET", "/bank")[1]["revision"], bank["revision"])
        self.assertEqual(observer.rig_get()["document"]["name"], "Lead")

    def test_expired_uart_selection_leaves_the_current_load_and_position(self):
        observer = self.client("reader")
        before = observer.rig_get()
        _, bank = self.ask("GET", "/bank")
        result = self.service.on_loop(lambda: self.service.on_event({
            "kind": 1, "source": 1, "rx_ns": daemon.monotonic_raw_ns(), "edge_age_us": 400_000}))
        self.assertEqual(result["code"], "expired")
        self.assertEqual(observer.rig_get()["load_id"], before["load_id"])
        self.assertEqual(self.ask("GET", "/bank")[1], bank)

    def test_uart_selection_lost_receipt_recovers_the_original_outcome(self):
        engine = self.service.engine
        attempt = engine._attempt
        submissions = []

        def lose_receipt(method, params, deadline):
            reply = attempt(method, params, deadline)
            if method == "rig.switch":
                submissions.append(params["live"]["request"])
                raise ConnectionResetError("the selection receipt was lost")
            return reply

        with patch.object(engine, "_attempt", new=lose_receipt):
            self.assertEqual(self.service.on_loop(lambda: self.service.on_event(
                {"kind": 1, "source": 1}))["status"], "queued")
            self.wait(lambda: self.ask("GET", "/bank")[1]["rig"] == 1)
            self.assertEqual(len(submissions), 1)
        self.assertEqual(self.client("reader").rig_get()["document"]["name"], "Lead")

    def selection_intent(self, name="Lead"):
        def snapshot():
            self.service.publish_selection_offer(time.monotonic())
            for token, offer in reversed(self.service.selection_offers.items()):
                if offer.context == self.service.selection_context():
                    return {"rig": name, "permit": token, "if_load": offer.context[0], "intent": "click"}
            return None

        self.wait(lambda: self.service.on_loop(snapshot))
        return self.service.on_loop(snapshot)

    def test_managed_app_selection_returns_the_renderer_load(self):
        observer = self.client("observer")
        intent = self.selection_intent()
        status, reply = self.ask("PUT", "/running", intent)
        self.assertEqual(status, 200, reply)
        self.assertNotEqual(reply["load_id"], intent["if_load"])
        self.assertEqual(observer.rig_get()["load_id"], reply["load_id"])
        self.assertEqual(observer.rig_get()["document"]["name"], "Lead")

    def test_guarded_http_refuses_legacy_writes_and_keeps_physical_selection(self):
        self.stop_service()
        self.start_service(require_guarded_http=True)
        self.assertTrue(self.ask("GET", "/pedal")[1]["require_guarded_http"])
        observer = self.client("observer")
        before = observer.rig_get()
        _, bank = self.ask("GET", "/bank")

        for method, path, body in (
                ("POST", "/event", {"kind": 1, "source": 1, "input_session": 123}),
                ("PUT", "/running", {"rig": "Lead"}),
                ("POST", "/undo", {"if_load": before["load_id"], "if_seq": before["seq"]}),
                ("POST", "/redo", {}),
                ("PUT", "/bank", {"banks": [["Lead", "Clean"]]})):
            status, reply = self.ask(method, path, body)
            self.assertEqual((status, reply["code"]), (409, "unsupported"), path)
        self.assertEqual(observer.rig_get()["load_id"], before["load_id"])
        self.assertEqual(self.ask("GET", "/bank")[1], bank)

        status, reply = self.ask("POST", "/library/rigs", {"name": "New", "load": True})
        self.assertEqual(status, 201, reply)
        self.assertEqual(reply["library"]["status"], "committed")
        self.assertEqual(reply["selection"]["code"], "unsupported")
        self.assertEqual(observer.rig_get()["load_id"], before["load_id"])

        _, bank = self.ask("GET", "/bank")
        status, reply = self.ask("PUT", "/bank", {"banks": [["Clean", "Lead", "New"]],
                                                 "if_bank_revision": bank["revision"]})
        self.assertEqual(status, 200, reply)
        status, lead = self.ask("PUT", "/running", self.selection_intent("Lead"))
        self.assertEqual(status, 200, lead)
        self.assertEqual(observer.rig_get()["load_id"], lead["load_id"])

        self.service.on_loop(lambda: self.service.on_message(
            {"type": protocol.EVENT, "kind": 2, "source": 1, "a": 0, "b": 0}))
        self.wait(lambda: observer.rig_get()["document"]["name"] == "Clean")

    def test_guarded_http_requires_library_preconditions(self):
        self.stop_service()
        self.start_service(require_guarded_http=True)
        path = "/library/rigs/Lead"
        bank = self.ask("GET", "/bank")[1]
        for method, target, body in (
                ("PUT", path, rig("Lead", -20)),
                ("POST", path + "/rename", {"to": "Moved"}),
                ("DELETE", path, {}),
                ("POST", "/library/rigs", {"name": "Copy", "from": "Lead"}),
                ("POST", "/library/rigs", {"name": "Copy", "from": ":running"})):
            status, reply = self.ask(method, target, body)
            self.assertEqual((status, reply["code"]), (409, "unsupported"), (method, target))
        self.assertEqual(self.filed("Lead")["gain_db"], -3)
        self.assertEqual(self.ask("GET", "/bank")[1], bank)

        absent = {"If-None-Match": "*"}
        self.assertEqual(self.ask("PUT", path, rig("Lead", -20), headers=absent)[0], 412)
        self.assertEqual(self.ask("PUT", "/library/rigs/Import", rig("Import", -18), headers=absent)[0], 201)
        listing = self.ask("GET", "/library/rigs")[1]
        revision = next(row["revision"] for row in listing["rigs"] if row["name"] == "Lead")
        self.assertEqual(self.ask("POST", "/library/rigs",
                                  {"name": "Copy", "from": "Lead", "from_revision": revision})[0], 201)
        self.assertEqual(self.filed("Copy")["gain_db"], -3)
        self.assertEqual(self.ask("PUT", path, rig("Lead", -20), headers={"If-Match": f'"{revision}"'})[0], 201)
        self.assertEqual(self.ask("POST", path + "/rename", {"to": "Moved", "if_revision": revision})[0], 412)
        self.assertEqual(self.ask("DELETE", path, {"if_revision": revision})[0], 412)
        self.assertEqual(self.filed("Lead")["gain_db"], -20)

    def test_delayed_app_selection_does_not_get_a_new_permit(self):
        observer = self.client("observer")
        intent = self.selection_intent()
        time.sleep(daemon.SELECTION_WINDOW_NS / 1e9)
        status, reply = self.ask("PUT", "/running", intent)
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["code"], "expired")
        self.assertEqual(observer.rig_get()["load_id"], intent["if_load"])

    def test_library_delete_races_preset_save(self):
        observer = self.client("observer")
        before = observer.rig_get()
        _, bank = self.ask("GET", "/bank")
        _, listing = self.ask("GET", "/library/rigs")
        revision = next(row["revision"] for row in listing["rigs"] if row["name"] == "Lead")
        locked = threading.Event()
        proceed = threading.Event()
        delete = self.service.library.delete

        def delay_delete(name, **precondition):
            locked.set()
            if not proceed.wait(5):
                raise TimeoutError("test did not release the library writer")
            return delete(name, **precondition)

        with patch.object(self.service.library, "delete", side_effect=delay_delete):
            with concurrent.futures.ThreadPoolExecutor(max_workers=1) as pool:
                pending = pool.submit(self.ask, "DELETE", "/library/rigs/Lead", {"if_revision": revision})
                try:
                    self.assertTrue(locked.wait(5))
                    lib = self.service.library
                    self.assertTrue(lib.commit_preset("Lead", json.dumps(rig("Lead", -19)).encode(),
                                                      {"undo": [], "redo": []}, lib.version("Lead")))
                finally:
                    proceed.set()
                self.assertEqual(pending.result()[0], 412)
        self.assertEqual(self.filed("Lead")["gain_db"], -19)
        self.assertEqual(self.ask("GET", "/bank")[1], bank)
        self.assertEqual(observer.rig_get()["load_id"], before["load_id"])

    def test_copy_of_playing_preset_refuses_the_previous_load(self):
        _, clean = self.ask("GET", "/running")
        status, lead = self.ask("PUT", "/running", self.selection_intent("Lead"))
        self.assertEqual(status, 200, lead)
        self.wait(lambda: self.ask("GET", "/running")[1]["load_id"] == lead["load_id"])
        command = {"name": "Wrong copy", "from": ":running",
                   "if_source_load": clean["load_id"], "if_source_seq": clean["seq"]}
        self.assertEqual(self.ask("POST", "/library/rigs", command)[0], 412)
        self.assertFalse((self.rigs / "Wrong copy.json").exists())
        self.assertEqual(self.ask("GET", "/running")[1]["rig"], "Lead")

    def test_app_selection_permit_is_bound_to_the_bank_order(self):
        intent = self.selection_intent()
        status, _ = self.ask("PUT", "/bank", {"banks": [["Lead", "Clean"]]})
        self.assertEqual(status, 200)
        status, reply = self.ask("PUT", "/running", intent)
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["code"], "stale_selection")
        self.assertEqual(self.client("observer").rig_get()["load_id"], intent["if_load"])

    def test_app_selection_intent_is_consumed_on_refusal(self):
        intent = self.selection_intent("Missing")
        self.assertEqual(self.ask("PUT", "/running", intent)[0], 404)
        intent["rig"] = "Lead"
        status, reply = self.ask("PUT", "/running", intent)
        self.assertEqual(status, 409, reply)
        self.assertEqual(reply["code"], "duplicate_intent")
        self.assertEqual(self.client("observer").rig_get()["load_id"], intent["if_load"])

    def test_scoped_create_and_delete_report_their_adopted_switches(self):
        intent = self.selection_intent()
        scope = {key: value for key, value in intent.items() if key != "rig"}
        status, created = self.ask("POST", "/library/rigs",
                                   {"name": "New", "load": True, "selection": scope})
        self.assertEqual(status, 201, created)
        self.assertEqual(created["library"]["status"], "committed")
        self.assertEqual(created["bank"]["status"], "committed")
        selected = created["selection"]
        self.assertEqual(selected["status"], "applied", created)
        self.assertEqual(selected["rig"], "New")
        self.assertNotEqual(selected["load_id"], intent["if_load"])

        intent = self.selection_intent()
        scope = {key: value for key, value in intent.items() if key != "rig"}
        self.assertEqual(scope["if_load"], selected["load_id"])
        status, deleted = self.ask("DELETE", "/library/rigs/New", {"selection": scope})
        self.assertEqual(status, 200, deleted)
        self.assertEqual(deleted["library"]["status"], "committed")
        self.assertEqual(deleted["bank"]["status"], "committed")
        self.assertEqual(deleted["selection"]["status"], "applied", deleted)
        self.assertEqual(deleted["selection"]["rig"], "Lead")
        self.assertEqual(self.client("observer").rig_get()["document"]["name"], "Lead")
        self.assertFalse((self.rigs / "New.json").exists())

    def test_slow_create_commits_without_switching_after_the_original_deadline(self):
        intent = self.selection_intent()
        scope = {key: value for key, value in intent.items() if key != "rig"}
        entered, release = threading.Event(), threading.Event()
        put = self.service.library.put

        def delayed_write(name, data, **precondition):
            entered.set()
            if not release.wait(5):
                raise OSError("fixture timed out")
            return put(name, data, **precondition)

        with patch.object(self.service.library, "put", new=delayed_write):
            with concurrent.futures.ThreadPoolExecutor() as executor:
                request = executor.submit(self.ask, "POST", "/library/rigs",
                                          {"name": "New", "load": True, "selection": scope})
                try:
                    self.assertTrue(entered.wait(2))
                    self.assertEqual(self.ask("GET", "/running")[1]["load_id"], intent["if_load"])
                    time.sleep(daemon.SELECTION_WINDOW_NS / 1e9)
                finally:
                    release.set()
                status, created = request.result(timeout=5)
        self.assertEqual(status, 201, created)
        self.assertEqual(created["library"]["status"], "committed")
        self.assertEqual(created["bank"]["status"], "committed")
        self.assertEqual(created["selection"]["status"], "refused")
        self.assertEqual(created["selection"]["code"], "expired")
        self.assertTrue((self.rigs / "New.json").exists())
        self.assertEqual(self.client("observer").rig_get()["load_id"], intent["if_load"])

    def test_preset_replacement_fences_only_its_target_during_storage(self):
        entered, release = threading.Event(), threading.Event()
        put = self.service.library.put

        def delayed_write(name, body, **precondition):
            entered.set()
            if not release.wait(5):
                raise OSError("fixture timed out")
            return put(name, body, **precondition)

        with patch.object(self.service.library, "put", new=delayed_write):
            with concurrent.futures.ThreadPoolExecutor() as executor:
                write = executor.submit(self.ask, "PUT", "/library/rigs/Lead", rig("Lead", -8.0))
                try:
                    self.assertTrue(entered.wait(2))
                    blocked = self.service.on_loop(lambda: self.service.on_event({"kind": 1, "source": 1}))
                    self.assertEqual(blocked["code"], "library_busy")
                    allowed = self.service.on_loop(lambda: self.service.on_event({"kind": 3, "a": 0, "source": 1}))
                    self.assertEqual(allowed["status"], "queued")
                    self.wait(lambda: self.ask("GET", "/running")[1]["selection_pending"] is False)
                finally:
                    release.set()
                self.assertEqual(write.result(timeout=5)[0], 201)
        self.assertEqual(self.filed("Lead")["gain_db"], -8.0)

    def test_bank_reorder_reconciles_an_already_adopted_step(self):
        observer = self.client("reader")
        previous_load = observer.rig_get()["load_id"]
        _, bank = self.ask("GET", "/bank")
        original = self.service.settle_selection

        def delay_readback(now, *, cancel=False):
            if cancel:
                return original(now, cancel=True)
            if self.service.selection is not None:
                self.service.selection.poll_at = now + daemon.SELECTION_POLL_S
            return False

        with patch.object(self.service, "settle_selection", new=delay_readback):
            self.assertEqual(self.service.on_loop(lambda: self.service.on_event(
                {"kind": 1, "source": 1}))["status"], "queued")
            self.wait(lambda: observer.rig_get()["document"]["name"] == "Lead")
            self.wait(lambda: self.ask("GET", "/running")[1]["load_id"] != previous_load)
            self.assertEqual(self.ask("GET", "/bank")[1], bank)
            feed = self.service.on_loop(self.service._running_now)
            self.assertEqual((feed["rig"], feed["load_id"], feed["position"]), ("Clean", previous_load, 0))
            status, reordered = self.ask("PUT", "/bank", {
                "banks": [["Lead", "Clean"]], "if_bank_revision": bank["revision"]})
        self.assertEqual(status, 200, reordered)
        self.assertEqual(reordered["rig"], 0)
        self.assertNotEqual(reordered["revision"], bank["revision"])
        self.assertEqual(self.ask("PUT", "/bank", {
            "banks": [["Clean", "Lead"]], "if_bank_revision": bank["revision"]})[1]["code"], "stale_bank")

    def test_bank_reorder_requires_a_definite_cancellation(self):
        _, bank = self.ask("GET", "/bank")
        service = self.service

        def race():
            # Keep the renderer's cancellation reply under test control on the service loop.
            # The engine tests exercise the actual cancellation on both sides of the claim.
            action = {"action": "load", "rig": "Lead"}
            now = time.monotonic()
            service.selection = daemon.PendingSelection(
                {"engine_run_id": "run", "connection": 3, "request": 1}, (0, 1, 1), "Clean",
                {"source": "footswitch"}, action, now, now + 1)
            reordered = [["Lead", "Clean"]]
            with patch.object(service.engine, "selection_outcome", side_effect=EngineError(
                    "engine_unreachable", "no cancellation reply yet")) as check:
                self.assertEqual(service.set_banks(reordered, bank["revision"])[0], 409)
                check.assert_called_once_with(service.selection.identity, cancel=True)
                self.assertEqual(service.bank_public(), bank)
            with patch.object(service.engine, "selection_outcome", return_value={"status": "superseded"}):
                return service.set_banks(reordered, bank["revision"])

        status, reordered = service.on_loop(race)
        self.assertEqual(status, 200, reordered)
        self.assertEqual(reordered["rig"], 1)
        self.assertEqual(self.client("observer").rig_get()["document"]["name"], "Clean")

    def test_bank_write_failure_preserves_the_previous_bank(self):
        _, bank = self.ask("GET", "/bank")
        with patch.object(daemon.resume_mod, "write_atomic_plain", side_effect=OSError("storage offline")):
            status, result = self.ask("PUT", "/bank", {"banks": [["Lead", "Clean"]]})
        self.assertEqual(status, 500, result)
        self.assertEqual(result["code"], "bank_storage_failed")
        self.assertEqual(self.ask("GET", "/bank")[1], bank)

    def test_bank_directory_sync_failure_reports_the_order_visible_on_disk(self):
        _, original = self.ask("GET", "/bank")
        write = daemon.resume_mod.write_atomic_plain

        def replace_then_report_failure(path, text):
            write(path, text)
            raise OSError("directory sync failed")

        with patch.object(daemon.resume_mod, "write_atomic_plain", side_effect=replace_then_report_failure):
            status, result = self.ask("PUT", "/bank", {"banks": [["Lead", "Clean"]]})
        self.assertEqual(status, 500, result)
        self.assertEqual(result["code"], "bank_storage_unknown")
        self.assertNotEqual(result["revision"], original["revision"])
        self.assertEqual(result["banks"], [["Lead", "Clean"]])
        self.assertEqual(self.ask("GET", "/bank")[1]["revision"], result["revision"])
        with patch.object(daemon.resume_mod, "write_atomic_plain", wraps=write) as retry:
            self.assertEqual(self.ask("PUT", "/bank", {"banks": result["banks"]})[0], 200)
            retry.assert_called_once()

    def playing(self, node="amp-gain"):
        reader = self.client("reader")
        try:
            document = reader.rig_get()["document"]
        finally:
            reader.close()
        return next(n for n in document["chains"][0]["nodes"] if n["id"] == node)

    def test_an_edit_reaches_the_file_within_a_second_or_so(self):
        started = time.monotonic()
        self.set_gain(self.client(), -12.0)
        self.wait(lambda: self.filed("Clean")["gain_db"] == -12.0, 3, "the edit wasn't saved")
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)

    def test_a_structural_edit_is_saved(self):
        self.client().rig_patch([{"op": "bypass", "node": "amp-gain", "bypass": True}], chain="main")
        self.wait(lambda: self.filed("Clean").get("bypass") is True, 3, "the bypass wasn't saved")

    def test_a_guarded_graph_edit_saves_without_the_current_expression_value(self):
        app = self.client("ljoss")
        hello = app.hello()
        if "live_documents" not in hello["features"]:
            self.skipTest("the engine does not advertise guarded document edits")
        self.service.on_loop(lambda: self.service.on_message(
            {"type": protocol.EVENT, "kind": 0x10, "source": 2, "a": 90, "b": 127}))
        self.wait(lambda: self.ask("GET", "/running")[1]["performance"])
        self.add_guarded_gain(app)

        def saved_new_node():
            document = json.loads((self.rigs / "Clean.json").read_text())
            return any(node["id"] == "new-gain" for node in document["chains"][0]["nodes"])

        self.wait(saved_new_node)
        self.assertEqual(self.filed("Clean", "new-gain")["gain_db"], -3)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)
        self.assertEqual(self.playing("boost-gain")["gain_db"], 24)
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
        self.assertEqual(self.ask("POST", "/undo")[0], 200)
        self.wait(lambda: not saved_new_node())
        self.assertEqual(self.playing("boost-gain")["gain_db"], 24)

    def test_whole_pedal_bypass_stays_dry_across_selections_and_keeps_undo_clear(self):
        def route():
            return self.ask("GET", "/bypass")[1]

        self.service.on_loop(lambda: self.service.on_message(
            {"type": protocol.EVENT, "kind": 0x08, "source": 1, "a": 0, "b": 0}))
        self.wait(lambda: route()["render_route"] == "dry")
        self.assertFalse(self.ask("GET", "/tuner")[1]["on"])
        self.assertEqual(self.ask("PUT", "/tuner", {"on": True})[0], 200)
        self.assertEqual(route()["render_route"], "dry")
        self.assertEqual(self.ask("PUT", "/tuner", {"on": False})[0], 200)
        self.assertEqual(self.ask("POST", "/event", {"kind": 0x10, "a": 82, "b": 127})[0], 200)
        self.wait(lambda: self.playing("boost-gain").get("bypass") is True)
        self.assertEqual(route()["render_route"], "dry")
        for name in ("Lead", "Clean", "Lead"):
            self.assertEqual(self.ask("PUT", "/running", {"rig": name})[0], 200)
            self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == name)
            self.assertEqual(route()["render_route"], "dry")
            self.assertEqual(self.ask("GET", "/running")[1]["undo"], 0)
            self.assertFalse(self.playing("boost-gain").get("bypass"))
        client = self.client()
        client.call("engine.mute", mute=True)
        self.wait(lambda: route()["render_route"] == "muted")
        self.assertTrue(route()["active"])
        client.call("engine.mute", mute=False)
        self.wait(lambda: route()["render_route"] == "dry")
        offer = route()
        reply, body = self.ask("PUT", "/bypass", {"on": False, "permit": offer["permit"]})
        self.assertEqual(reply, 202, body)
        self.wait(lambda: route()["render_route"] == "rig")
        self.assertEqual(self.playing()["gain_db"], -3.0)
        self.assertEqual(self.filed("Clean")["gain_db"], -6.0)
        self.assertEqual(self.filed("Lead")["gain_db"], -3.0)

    def test_remote_bypass_requires_a_fresh_single_use_offer_for_the_current_revision(self):
        status, offer = self.ask("GET", "/bypass")
        self.assertEqual(status, 200)
        self.service.on_loop(lambda: self.service.set_output_bypass(True))
        stale = {"on": False, "permit": offer["permit"]}
        self.assertEqual(self.ask("PUT", "/bypass", stale)[1]["code"], "conflict")
        self.assertEqual(self.ask("PUT", "/bypass", stale)[1]["code"], "expired")
        self.wait(lambda: self.ask("GET", "/bypass")[1]["render_route"] == "dry")
        offer = self.ask("GET", "/bypass")[1]
        time.sleep(0.51)
        self.assertEqual(self.ask("PUT", "/bypass", {"on": False, "permit": offer["permit"]})[1]["code"], "expired")
        result = self.ask("POST", "/event", {"kind": 0x08})[1]["result"]
        self.assertEqual(result["code"], "bypass_permit_required")
        self.assertEqual(self.ask("GET", "/bypass")[1]["render_route"], "dry")

    def test_momentary_route_spans_loads_and_releases_only_from_its_input_session(self):
        observer = self.client("observer")

        def deliver(data):
            def receive():
                messages = self.service.session.feed(data)
                self.service.expire_input_holds()
                for message in messages:
                    if message["type"] == protocol.EVENT:
                        message["rx_ns"] = daemon.monotonic_raw_ns()
                    self.service.on_message(message)
                return self.service.session._input_nonce.to_bytes(8, "little")
            return self.service.on_loop(receive)

        def edge(nonce, seq, value, source=2, age=0):
            return protocol.frame(protocol.EVENT,
                                  bytes((seq, source, 0x10, 81, value)) + min(age, 65535).to_bytes(2, "little")
                                  + age.to_bytes(4, "little") + nonce)

        def route():
            return observer.output_bypass()

        self.service.on_loop(lambda: self.service.mapping.map["cc"].update({"81": {"hold": "output_bypass"}}))
        hello = protocol.frame(protocol.HELLO, bytes((2, 1, 2, 0)) + protocol.str8("fixture", 12))
        first = deliver(hello)
        before = route()["revision"]
        deliver(edge(first, 1, 127, age=300000))
        self.assertEqual(route()["revision"], before)
        self.assertFalse(route()["held"])
        deliver(edge(first, 2, 127))
        self.wait(lambda: route()["held"])
        first_revision = route()["revision"]
        deliver(edge(first, 3, 127))
        deliver(edge(first, 4, 0, source=1))
        self.assertEqual(route()["revision"], first_revision)

        status, selected = self.ask("PUT", "/running", self.selection_intent("Lead"))
        self.assertEqual(status, 200, selected)
        self.assertTrue(route()["held"])
        deliver(edge(first, 5, 0))
        self.wait(lambda: route()["render_route"] == "rig")
        self.assertEqual(observer.rig_get()["document"]["name"], "Lead")

        deliver(edge(first, 6, 127))
        self.wait(lambda: route()["held"])
        second = deliver(hello)  # re-handshake clears the old hold
        self.wait(lambda: route()["render_route"] == "rig")
        self.service.on_loop(lambda: self.service.poll_engine(time.monotonic(), refresh=False))
        deliver(edge(second, 1, 127))
        self.wait(lambda: route()["held"])
        deliver(edge(first, 7, 0))
        self.assertTrue(route()["held"])
        # A latched change made while held should be heard when the new holder releases.
        self.assertTrue(observer.output_bypass(True)["requested"])
        deliver(edge(second, 2, 0))
        self.wait(lambda: not route()["held"])
        self.assertTrue(route()["latched"])
        self.assertEqual(route()["render_route"], "dry")
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 0)

    def test_momentary_route_unwinds_when_the_owner_connection_dies(self):
        observer, owner = self.client("observer"), self.client("owner")
        before = observer.output_bypass()
        owner.output_bypass(hold="press", engine_run_id=before["engine_run_id"],
                            if_revision=before["revision"], deadline_ns=daemon.monotonic_raw_ns() + 250_000_000)
        self.wait(lambda: observer.output_bypass()["held"])
        with self.assertRaisesRegex(EngineError, "another press"):
            observer.output_bypass(release="press")
        owner.close()
        self.wait(lambda: observer.output_bypass()["render_route"] == "rig")

    def test_momentary_effect_ends_on_switch_and_rejects_a_previous_release(self):
        observer = self.client("observer")

        def deliver(data):
            def receive():
                messages = self.service.session.feed(data)
                self.service.expire_input_holds()
                for message in messages:
                    if message["type"] == protocol.EVENT:
                        message["rx_ns"] = daemon.monotonic_raw_ns()
                    self.service.on_message(message)
                return self.service.session._input_nonce.to_bytes(8, "little")
            return self.service.on_loop(receive)

        def edge(nonce, seq, value):
            return protocol.frame(protocol.EVENT, bytes((seq, 2, 0x10, 83, value)) + bytes(6) + nonce)

        def hold():
            return observer.effect_hold()["effect_hold"] or {}

        self.service.on_loop(lambda: self.service.mapping.map["cc"].update({"83": {"hold": {"block": "boost"}}}))
        hello = protocol.frame(protocol.HELLO, bytes((2, 1, 2, 0)) + protocol.str8("fixture", 12))
        first = deliver(hello)
        original = observer.rig_get()
        deliver(edge(first, 1, 127))
        self.wait(lambda: hold().get("held"))
        self.wait(lambda: (self.ask("GET", "/running")[1].get("effect_hold") or {}).get("held"))
        self.assertEqual(observer.rig_get()["document"], original["document"])
        serial = hold()["serial"]

        status, selected = self.ask("PUT", "/running", self.selection_intent("Lead"))
        self.assertEqual(status, 200, selected)
        self.wait(lambda: hold().get("status") == "stale_target")
        self.wait(lambda: self.ask("GET", "/running")[1]["load_id"] == selected["load_id"])
        self.assertIsNone(self.ask("GET", "/running")[1]["effect_hold"])
        deliver(edge(first, 2, 127))  # a repeated high value does not start a fresh hold on Lead
        self.assertEqual(hold()["serial"], serial)
        second = deliver(hello)
        deliver(edge(second, 1, 127))
        self.wait(lambda: hold().get("held"))
        older_feedback = hold()
        self.assertEqual(hold()["load_id"], selected["load_id"])
        deliver(edge(first, 3, 0))  # an old release with the same input number
        self.assertTrue(hold()["held"])
        self.assertFalse(self.filed("Lead", "boost-gain").get("bypass", False))
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 0)
        deliver(edge(second, 2, 0))
        self.wait(lambda: hold().get("status") == "released")
        self.wait(lambda: (self.ask("GET", "/running")[1].get("effect_hold") or {}).get("status") == "released")
        self.service.on_loop(lambda: self.service.observe_effect_hold(older_feedback))
        self.assertFalse(self.ask("GET", "/running")[1]["effect_hold"]["held"])
        self.assertEqual(observer.output_bypass()["render_route"], "rig")

    def test_momentary_effect_unwinds_when_the_owner_connection_dies(self):
        observer, owner = self.client("observer"), self.client("owner")
        before = observer.rig_get()
        owner.effect_hold(hold="press", element="boost", if_load=before["load_id"], if_seq=before["seq"],
                          deadline_ns=daemon.monotonic_raw_ns() + 250_000_000)
        self.wait(lambda: observer.effect_hold()["effect_hold"]["held"])
        with self.assertRaisesRegex(EngineError, "different press or load"):
            observer.effect_hold(release="press", if_load=before["load_id"])
        owner.close()
        self.wait(lambda: observer.effect_hold()["effect_hold"]["status"] == "released")

        owner.effect_hold(hold="next", element="boost", if_load=before["load_id"], if_seq=before["seq"],
                          deadline_ns=daemon.monotonic_raw_ns() + 250_000_000)
        self.wait(lambda: observer.effect_hold()["effect_hold"]["held"])
        with self.assertRaisesRegex(EngineError, "different press or load"):
            owner.effect_hold(release="press", if_load=before["load_id"])
        self.assertTrue(observer.effect_hold()["effect_hold"]["held"])

    def test_return_to_unsaved_preset_selects_the_working_edit_and_history(self):
        client = self.client()
        initial_load = client.rig_get()["load_id"]
        with patch.object(self.service.library, "commit_preset", side_effect=OSError("storage offline")):
            self.set_gain(client, -12.0)
            self.wait(lambda: self.ask("GET", "/running")[1]["undo"] == 1)
            self.assertEqual(self.ask("PUT", "/running", {"rig": "Lead"})[0], 200)
            self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Lead")
            self.assertEqual(self.filed("Clean")["gain_db"], -6.0)
            status, result = self.ask("PUT", "/running", {"rig": "Clean"})
            self.assertEqual(status, 200, result)
            self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Clean")
            self.assertEqual(self.playing()["gain_db"], -12.0)
            state = self.ask("GET", "/running")[1]
            self.assertNotEqual(state["load_id"], initial_load)
            self.assertEqual(state["undo"], 1)
            self.assertTrue(state["save_pending"])
        self.wait(lambda: not self.ask("GET", "/running")[1]["save_pending"])
        self.assertEqual(self.filed("Clean")["gain_db"], -12.0)

    def test_rapid_recall_waits_for_the_named_presets_latest_working_edit(self):
        allow_reads = threading.Event()
        read = edit_feed.EditFeed._read

        def read_if_ready(feed, run):
            return read(feed, run) if allow_reads.is_set() else None

        with patch.object(edit_feed.EditFeed, "_read", read_if_ready):
            observer = self.enable_retained_edits()
            if "edit_recall" not in observer.hello()["features"]:
                self.skipTest("the engine does not advertise guarded recall")
            self.retained_gesture(observer, [-12])
            self.service.on_loop(lambda: self.service.on_message(
                {"type": protocol.EVENT, "kind": 0x10, "source": 2, "a": 90, "b": 127}))
            self.wait(lambda: self.playing("boost-gain")["gain_db"] == 24)
            self.assertEqual(self.ask("PUT", "/running", {"rig": "Lead"})[0], 200)
            self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Lead")
            lead = observer.rig_get()
            selection = self.service.on_loop(lambda: self.service.mapping.position_state())
            status, result = self.ask("PUT", "/running", {"rig": "Clean"})
            self.assertEqual((status, result.get("code")), (409, "edit_recovery_pending"))
            self.assertIn("catching up", result["error"])
            self.assertEqual(observer.rig_get()["load_id"], lead["load_id"])

            # A local selection uses the same check and does not move the bank cursor on refusal.
            index = self.service.on_loop(lambda: self.service.mapping.index_of("Clean"))
            self.assertGreaterEqual(index, 0)
            self.service.on_loop(lambda: self.service.on_message(
                {"type": protocol.EVENT, "kind": 0x03, "source": 1, "a": index, "b": 0}))
            self.assertEqual(self.service.on_loop(lambda: self.service.mapping.position_state()), selection)
            self.assertEqual(observer.rig_get()["load_id"], lead["load_id"])
            self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)

            with patch.object(self.service.library, "commit_preset", side_effect=OSError("storage offline")):
                allow_reads.set()
                self.service.edit_feed.changed.set()
                self.wait(lambda: self.service.preset_writer.pending("Clean")[0])
                status, result = self.ask("PUT", "/running", {"rig": "Clean"})
                self.assertEqual(status, 200, result)
                self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Clean")
                self.assertEqual(self.playing("boost-gain")["gain_db"], -12)
                self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)
                self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
                self.assertEqual(observer.rig_get()["edit_feed"]["acknowledged"], 0)

                # This new load can accept edits, but a candidate covering only the first
                # outcome is no longer current when the player returns a second time.
                self.retained_gesture(observer, [-9])
                self.assertEqual(self.ask("PUT", "/running", {"rig": "Lead"})[0], 200)
                self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Lead")
                status, result = self.ask("PUT", "/running", {"rig": "Clean"})
                self.assertEqual((status, result.get("code")), (409, "edit_recovery_pending"))

            self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 2)
            self.assertEqual(self.ask("PUT", "/running", {"rig": "Clean"})[0], 200)
            self.assertEqual(self.playing("boost-gain")["gain_db"], -9)

    def test_restarted_service_checks_recall_before_its_edit_reader_starts(self):
        observer = self.enable_retained_edits()
        if "edit_recall" not in observer.hello()["features"]:
            self.skipTest("the engine does not advertise guarded recall")
        self.stop_service()
        self.retained_gesture(observer, [-12])
        with patch.object(edit_feed.EditFeed, "start", return_value=None):
            self.start_service()
            self.assertIsNone(self.service.edit_feed.thread)
            self.assertEqual(self.ask("PUT", "/running", {"rig": "Lead"})[0], 200)
            before = observer.rig_get()["load_id"]
            status, result = self.ask("PUT", "/running", {"rig": "Clean"})
            self.assertEqual((status, result.get("code")), (409, "edit_recovery_pending"))
            self.assertEqual(observer.rig_get()["load_id"], before)

    def test_a_mapped_press_is_a_performance_and_isnt_saved(self):
        status, reply = self.ask("POST", "/event", {"kind": 0x10, "a": 82, "b": 127})
        self.assertEqual(status, 200, reply)
        self.assertEqual(reply["result"]["bypass"], True)
        self.wait(lambda: self.ask("GET", "/running")[1]["performance"], 3, "it isn't listed")
        self.assertEqual(self.ask("GET", "/running")[1]["performance"][0]["element"], "boost")
        self.assertTrue(self.playing("boost-gain").get("bypass"))
        self.set_gain(self.client(), -9.0)          # an edit beside it is saved, without the performance
        self.wait(lambda: self.filed("Clean")["gain_db"] == -9.0, 3, "the edit wasn't saved")
        self.assertFalse(self.filed("Clean", "boost-gain").get("bypass"))
        self.assertTrue(self.playing("boost-gain").get("bypass"))

    def test_a_press_again_ends_the_performance(self):
        self.ask("POST", "/event", {"kind": 0x10, "a": 82, "b": 127})
        self.wait(lambda: self.ask("GET", "/running")[1]["performance"], 3)
        self.ask("POST", "/event", {"kind": 0x10, "a": 82, "b": 127})
        self.wait(lambda: not self.ask("GET", "/running")[1]["performance"], 3)

    def test_a_mapped_cc_drives_a_parameter_and_isnt_saved(self):
        for value in (10, 60, 127):
            self.ask("POST", "/event", {"kind": 0x10, "a": 90, "b": value})
        self.wait(lambda: self.playing("boost-gain")["gain_db"] == 24.0, 3, "the value didn't arrive")
        self.wait(lambda: self.ask("GET", "/running")[1]["performance"], 3, "it isn't listed")
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0.0)

    def test_uart_expression_reaches_the_guarded_renderer_as_performance(self):
        client = self.client("reader")
        hello = client.hello()
        if "live_params" not in hello.get("features", []):
            self.skipTest("engine does not advertise guarded live parameter handoff")
        self.wait(lambda: self.ask("GET", "/running")[1].get("load_id"), 3)

        self.service.on_loop(lambda: self.service.on_message(
            {"type": protocol.EVENT, "kind": 0x10, "source": 2, "a": 90, "b": 127}))
        self.wait(lambda: self.playing("boost-gain")["gain_db"] == 24.0, 3)
        outcomes = client.call("rig.live.outcomes", engine_run_id=hello["engine_run_id"], after=0)["results"]
        self.assertEqual(len(outcomes), 1, outcomes)
        outcome = outcomes[0]
        self.assertEqual((outcome["status"], outcome["class"]), ("applied", "performance"))
        self.assertEqual(outcome["change"]["origin"]["client"], "pedald")
        self.assertEqual(outcome["change"]["origin"]["class"], "performance")
        self.wait(lambda: self.ask("GET", "/running")[1]["performance"], 3)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0.0)

    def test_applied_guarded_edit_is_saved_even_when_expression_then_takes_over(self):
        app = self.client("rigpa")
        hello = app.hello()
        if "live_params" not in hello.get("features", []):
            self.skipTest("engine does not advertise guarded live parameter handoff")
        rig = app.rig_get()
        permit = app.call("rig.live.permit", if_load=rig["load_id"], if_seq=rig["seq"], ttl_ms=500)["permit"]
        op = {"op": "set_param", "node": "boost-gain", "param": "gain_db", "value": 6}
        live = {"request": 1, "permit": permit, "gesture": 1, "sample": 1, "begin": True}
        receipt = app.call("rig.patch", ops=[op], chain="main", if_load=rig["load_id"], live=live)
        self.assertEqual(receipt["status"], "queued")
        self.wait(lambda: app.call("rig.live.outcomes", engine_run_id=hello["engine_run_id"],
                                   connection=hello["connection"], request=1)["status"] == "applied", 3)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0.0)

        self.service.on_loop(lambda: self.service.on_message(
            {"type": protocol.EVENT, "kind": 0x10, "source": 2, "a": 90, "b": 127}))
        self.wait(lambda: self.playing("boost-gain")["gain_db"] == 24.0, 3)
        self.wait(lambda: self.filed("Clean", "boost-gain")["gain_db"] == 6.0, 3)
        self.assertEqual(self.playing("boost-gain")["gain_db"], 24.0)
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)

    def enable_retained_edits(self, *, require_guarded_http=False, require_guarded_rig_writes=False):
        self.stop_service()
        self.engine_process.send_signal(signal.SIGTERM)
        self.engine_process.wait(10)
        path = self.root / "namchaind.json"
        settings = json.loads(path.read_text())
        settings["retain_edit_outcomes"] = True
        settings["require_guarded_rig_writes"] = require_guarded_rig_writes
        path.write_text(json.dumps(settings))
        self.start_engine()
        self.start_service(require_guarded_http=require_guarded_http)
        observer = self.client("observer")
        self.wait(lambda: (observer.rig_get().get("edit_feed") or {}).get("preset_id"),
                  7, "pedald did not bind the preset")
        return observer

    def test_bench_mute_restores_only_while_its_receipt_is_current(self):
        observer = self.enable_retained_edits(require_guarded_rig_writes=True)
        messages = []
        bench = RealBench(token_path=self.root / "token", engine_port=self.engine_port, log=messages.append)

        class Context:
            def sleep(self, seconds):
                return True

        with bench.muted(Context()):
            self.assertTrue(observer.status()["status"]["mute"])
        self.assertFalse(observer.status()["status"]["mute"])

        with self.assertRaisesRegex(NotRun, "continuous measurement mute"):
            with bench.muted(Context()):
                # A second operator explicitly requires silence while the measurement is running.
                observer.guarded_master_mute(True)
        self.assertTrue(observer.status()["status"]["mute"])
        self.assertTrue(any("master mute has moved on" in message for message in messages), messages)

    def test_guarded_engine_rejects_legacy_loads_and_edits_and_keeps_local_controls(self):
        observer = self.enable_retained_edits(require_guarded_http=True, require_guarded_rig_writes=True)
        self.assertIn("require_guarded_rig_writes", observer.hello()["features"])
        original = observer.rig_get()
        load, seq = original["load_id"], original["seq"]
        change = {"op": "set_param", "node": "boost-gain", "param": "gain_db", "value": 6}
        for method, payload in (
                ("rig.patch", {"chain": "main", "ops": [change]}),
                ("rig.apply", {"document": original["document"]}),
                ("rig.apply", {"document": original["document"], "activate": True}),
                ("rig.load", {"rig": "Lead.json"}),
                ("rig.switch", {"rig": "Lead.json"})):
            with self.assertRaises(EngineError) as refused:
                observer.call(method, if_load=load, if_seq=seq, **payload)
            self.assertEqual(refused.exception.code, "unsupported", method)
        permit = observer.call("rig.live.permit", if_load=load, if_seq=seq, ttl_ms=500)["permit"]
        with self.assertRaises(EngineError) as refused:
            observer.call("rig.load", rig="Lead.json", if_load=load, live={"request": 1, "permit": permit})
        self.assertEqual(refused.exception.code, "unsupported")
        self.assertEqual(observer.rig_get()["document"], original["document"])

        self.retained_gesture(observer, [6])
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        self.wait(lambda: self.service.timed_effect_toggle)
        event = {"type": protocol.EVENT, "kind": 0x10, "source": 1, "a": 82, "b": 127}
        stale = {**event, "rx_ns": daemon.monotonic_raw_ns() - 2 * daemon.SELECTION_WINDOW_NS}
        self.service.on_loop(lambda: self.service.on_message(stale))
        self.assertFalse(self.playing("boost-gain").get("bypass", False))
        cursor = self.service.hub.current()
        self.service.on_loop(lambda: self.service.on_message(event))
        self.wait(lambda: self.playing("boost-gain").get("bypass") is True)
        self.wait(lambda: self.service.on_loop(lambda: self.service.effect_toggle_pending is None))
        frames, _, _, _ = self.service.hub.after(cursor, 0)
        results = [json.loads(frame.split(b"\ndata: ", 1)[1])["result"] for frame in frames
                   if b"\nevent: action\n" in frame]
        self.assertEqual([result["status"] for result in results], ["queued", "applied"])
        self.assertFalse(self.filed("Clean", "boost-gain").get("bypass", False))
        self.assertEqual(observer.rig_get()["edit_feed"]["head"], 1)

        self.service.on_loop(lambda: self.service.on_message(
            {"type": protocol.EVENT, "kind": 0x10, "source": 2, "a": 90, "b": 127}))
        self.wait(lambda: self.playing("boost-gain")["gain_db"] == 24)
        self.wait(lambda: self.ask("GET", "/running")[1]["seq"] == observer.rig_get()["seq"])
        before_rename = observer.rig_get()
        _, listing = self.ask("GET", "/library/rigs")
        revision = next(row["revision"] for row in listing["rigs"] if row["name"] == "Clean")
        status, reply = self.ask("POST", "/library/rigs/Clean/rename", {"to": "Bright", "if_revision": revision})
        self.assertEqual(status, 200, reply)
        self.assertNotIn("selection", reply)
        after_rename = observer.rig_get()
        self.assertEqual(after_rename["load_id"], load)
        self.assertEqual(after_rename["generation"], before_rename["generation"])
        self.assertEqual(after_rename["document"]["name"], "Bright")
        self.assertEqual(self.playing("boost-gain")["gain_db"], 24)
        self.assertEqual(self.filed("Bright", "boost-gain")["gain_db"], 6)

        mute_permit = observer.call("rig.live.permit", if_load=load, if_seq=after_rename["seq"],
                                    ttl_ms=1000)["permit"]
        status, reply = self.ask("PUT", "/running", self.selection_intent("Lead"))
        self.assertEqual(status, 200, reply)
        self.assertEqual(observer.rig_get()["load_id"], reply["load_id"])
        self.assertNotEqual(reply["load_id"], load)
        with self.assertRaises(EngineError) as stale_mute:
            observer.call("engine.mute", chain="main", mute=True, if_load=load,
                          live={"request": 2, "permit": mute_permit})
        self.assertEqual(stale_mute.exception.code, "stale_load")
        scan = observer.assets()["scan"]
        self.engine_process.send_signal(signal.SIGHUP)
        self.wait(lambda: observer.assets()["scan"] > scan)
        self.assertEqual(observer.rig_get()["load_id"], reply["load_id"])

    def test_pedal_tuner_survives_selection_and_foot_switch_closes_it(self):
        observer = self.enable_retained_edits(require_guarded_http=True, require_guarded_rig_writes=True)
        app = self.client("tuner-view")
        self.assertIn("pedal_tuner", app.hello()["features"])
        before = observer.rig_get()
        permit = app.call("rig.live.permit", if_load=before["load_id"], if_seq=before["seq"], ttl_ms=1000)
        receipt = app.call("engine.tuner", on=True, muted=True, live={"request": 1, "permit": permit["permit"]})
        self.assertEqual(receipt["status"], "queued")
        self.wait(lambda: self.ask("GET", "/tuner")[1]["on"] is True)
        self.assertFalse(observer.status()["status"]["mute"])
        self.assertEqual(observer.rig_get()["document"], before["document"])
        self.assertEqual(self.ask("PUT", "/tuner", {"on": False})[1]["code"], "unsupported")

        status, selected = self.ask("PUT", "/running", self.selection_intent("Lead"))
        self.assertEqual(status, 200, selected)
        self.assertTrue(observer.call("engine.tuner")["tuner"]["on"])
        playing = observer.rig_get()
        permit = app.call("rig.live.permit", if_load=playing["load_id"], if_seq=playing["seq"], ttl_ms=1000)
        self.service.on_loop(lambda: self.service.on_message(
            {"type": protocol.EVENT, "kind": 0x10, "source": 1, "a": 82, "b": 127}))
        self.wait(lambda: self.ask("GET", "/tuner")[1]["on"] is False)
        with self.assertRaises(EngineError) as stale:
            app.call("engine.tuner", on=True, muted=False, live={"request": 2, "permit": permit["permit"]})
        self.assertEqual(stale.exception.code, "conflict")
        self.assertEqual(observer.rig_get()["document"], playing["document"])
        self.assertEqual(observer.rig_get()["edit_feed"]["head"], 0)

    def test_tuner_dismissal_follows_its_open_without_a_new_permit(self):
        observer = self.enable_retained_edits(require_guarded_http=True, require_guarded_rig_writes=True)
        app = self.client("tuner-panel")
        hello = app.hello()
        self.assertIn("tuner_dismiss_open", hello["features"])
        playing = observer.rig_get()
        permit = app.call("rig.live.permit", if_load=playing["load_id"], if_seq=playing["seq"], ttl_ms=1000)["permit"]
        opened = app.call("engine.tuner", on=True, muted=True, live={"request": 1, "permit": permit})
        self.assertEqual(opened["status"], "queued")

        def try_dismiss():
            try:
                return app.call("engine.tuner", on=False, muted=True,
                                live={"request": 2, "permit": permit, "dismiss": 1})
            except EngineError as exc:
                if exc.code == "busy":
                    return False
                raise

        self.wait(try_dismiss, seconds=0.5)
        def outcome(request):
            return app.call("rig.live.outcomes", engine_run_id=hello["engine_run_id"],
                            connection=hello["connection"], request=request)["status"]
        self.wait(lambda: outcome(2) == "applied")
        self.assertIn(outcome(1), ("applied", "superseded"))
        self.assertFalse(observer.call("engine.tuner")["tuner"]["on"])
        with self.assertRaises(EngineError) as stale:
            app.call("engine.tuner", on=False, muted=True,
                     live={"request": 3, "permit": permit, "dismiss": 1})
        self.assertEqual(stale.exception.code, "conflict")

        permit = app.call("rig.live.permit", if_load=playing["load_id"], if_seq=playing["seq"], ttl_ms=1000)["permit"]
        app.call("engine.tuner", on=True, muted=True, live={"request": 4, "permit": permit})
        self.wait(lambda: outcome(4) == "applied")
        app.call("engine.tuner", on=False, muted=True, live={"request": 5, "permit": permit, "dismiss": 4})
        self.wait(lambda: outcome(5) == "applied")
        self.assertFalse(observer.call("engine.tuner")["tuner"]["on"])

        permit = app.call("rig.live.permit", if_load=playing["load_id"], if_seq=playing["seq"], ttl_ms=1000)["permit"]
        app.call("engine.tuner", on=True, muted=True, live={"request": 6, "permit": permit})
        self.wait(lambda: outcome(6) == "applied")
        peer = observer.call("rig.live.permit", if_load=playing["load_id"], if_seq=playing["seq"], ttl_ms=1000)["permit"]
        observer.call("engine.tuner", on=True, muted=False, live={"request": 1, "permit": peer})
        self.wait(lambda: not observer.call("engine.tuner")["tuner"]["muted"])
        with self.assertRaises(EngineError) as replaced:
            app.call("engine.tuner", on=False, muted=True,
                     live={"request": 7, "permit": permit, "dismiss": 6})
        self.assertEqual(replaced.exception.code, "conflict")
        self.assertTrue(observer.call("engine.tuner")["tuner"]["on"])

    def add_guarded_gain(self, app):
        snapshot = app.rig_get()
        chain = snapshot["document"]["chains"][0]
        chain["nodes"].append({"id": "new-gain", "type": "nc.gain", "gain_db": -3})
        for edge in chain["connections"]:
            if edge["to"] == "out":
                edge["to"] = "new-gain"
        chain["connections"].append({"from": "new-gain", "to": "out"})
        load, seq = snapshot["load_id"], snapshot["seq"]
        permit = app.call("rig.live.permit", if_load=load, if_seq=seq, ttl_ms=1000)["permit"]
        receipt = app.call("rig.apply", document=snapshot["document"], if_load=load, if_seq=seq,
                           live={"request": 1, "permit": permit})
        self.assertEqual(receipt["status"], "queued")

    def retained_gesture(self, observer, values, node="boost-gain"):
        app = self.client("ljoss")
        snapshot = app.rig_get()
        load = snapshot["load_id"]
        permit = app.call("rig.live.permit", if_load=load, if_seq=snapshot["seq"], ttl_ms=1000)["permit"]
        position = snapshot["edit_feed"]["head"]
        for request, value in enumerate(values, 1):
            op = {"op": "set_param", "node": node, "param": "gain_db", "value": value}
            live = {"request": request, "permit": permit, "gesture": 1,
                    "sample": request, "begin": request == 1}
            self.assertEqual(app.call("rig.patch", ops=[op], chain="main", if_load=load, live=live)["status"], "queued")
            self.wait(lambda: observer.rig_get()["edit_feed"]["head"] == position + request)
        app.close()
        return load

    def history_intent(self, intent="undo"):
        scope = self.selection_intent()
        _, state = self.ask("GET", "/running")
        self.assertEqual(scope["if_load"], state["load_id"])
        return {"if_load": scope["if_load"], "if_seq": state["seq"], "if_history": state["history_head"],
                "permit": scope["permit"], "intent": intent}

    def test_guarded_history_moves_once_and_preserves_physical_expression(self):
        observer = self.enable_retained_edits(require_guarded_http=True)
        load = self.retained_gesture(observer, [6])
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        physical = self.client("mapped-expression")
        physical.physical_params([{"op": "set_param", "node": "boost-gain", "param": "gain_db", "value": 18}],
                                 chain="main", if_load=load)
        self.wait(lambda: self.playing("boost-gain")["gain_db"] == 18)
        self.wait(lambda: self.ask("GET", "/running")[1]["seq"] == observer.rig_get()["seq"])
        intent = self.history_intent()
        with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
            peers = [pool.submit(self.ask, "POST", "/undo", {**intent, "intent": peer})
                     for peer in ("ljoss", "rigpa")]
            results = sorted((peer.result() for peer in peers), key=lambda reply: reply[0])
        self.assertEqual([status for status, _ in results], [200, 409], results)
        result, competing = results[0][1], results[1][1]
        self.assertIn(competing["code"], ("busy", "stale_history"))
        self.assertEqual((result["status"], result["undo"], result["redo"]), ("applied", 0, 1))
        self.assertEqual(self.playing("boost-gain")["gain_db"], 18)
        self.assertEqual(self.ask("POST", "/undo", {**intent, "intent": "other-player"})[1]["code"],
                         "stale_history")
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 2)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)
        status, result = self.ask("POST", "/redo", self.history_intent("redo"))
        self.assertEqual(status, 200, result)
        self.assertEqual((result["undo"], result["redo"]), (1, 0))
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 3)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 6)
        self.assertEqual(self.playing("boost-gain")["gain_db"], 18)

    def test_guarded_history_expires_without_advancing_the_head(self):
        observer = self.enable_retained_edits()
        self.retained_gesture(observer, [6])
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        intent = self.history_intent()
        time.sleep(daemon.SELECTION_WINDOW_NS / 1e9)
        status, refused = self.ask("POST", "/undo", intent)
        self.assertEqual(status, 409, refused)
        self.assertEqual(refused["code"], "expired")
        self.assertEqual(self.ask("GET", "/running")[1]["history_head"], intent["if_history"])
        self.assertEqual(self.playing("boost-gain")["gain_db"], 6)

    def test_retained_guarded_undo_recovers_the_stack_move_after_service_restart(self):
        observer = self.enable_retained_edits()
        load = self.retained_gesture(observer, [6])
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        history = json.loads((self.root / "state/history/Clean.json").read_text())
        self.stop_service()
        snapshot = observer.rig_get()
        target = snapshot["document"]
        for node in target["chains"][0]["nodes"]:
            if node["id"] == "boost-gain":
                node["gain_db"] = 0
        request = observer.start_history(target, load=load, seq=snapshot["seq"],
                                         deadline_ns=daemon.monotonic_raw_ns() + 500_000_000,
                                         remaining=0.5, head=history["revision"], direction="undo")
        self.wait(lambda: observer.live_outcome(request)["status"] == "applied")
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 6)
        adopted = observer.rig_get()
        with patch.object(library.RigLibrary, "commit_preset", side_effect=OSError("storage offline")):
            self.start_service()
            self.wait(lambda: self.ask("GET", "/running")[1]["redo"] == 1)
            self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 6)
            self.assertEqual(observer.rig_get()["edit_feed"]["acknowledged"], 1)
            self.stop_service()
        self.start_service()
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 2)
        state = self.ask("GET", "/running")[1]
        self.assertEqual((state["undo"], state["redo"]), (0, 1))
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)
        recovered = observer.rig_get()
        self.assertEqual((recovered["load_id"], recovered["seq"]), (adopted["load_id"], adopted["seq"]))
        self.stop_service()
        self.start_service()
        state = self.ask("GET", "/running")[1]
        self.assertEqual((state["undo"], state["redo"]), (0, 1))

    def test_retained_graph_replays_in_order_without_saving_expression(self):
        observer = self.enable_retained_edits()
        self.assertIn("live_documents", observer.hello()["features"])
        self.stop_service()
        load = self.retained_gesture(observer, [6])
        physical = self.client("mapped-expression")
        physical.physical_params([{"op": "set_param", "node": "boost-gain", "param": "gain_db", "value": 18}],
                                 chain="main", if_load=load)
        self.wait(lambda: self.playing("boost-gain")["gain_db"] == 18)
        self.add_guarded_gain(self.client("rigpa"))
        self.wait(lambda: observer.rig_get()["edit_feed"]["head"] == 2)
        self.retained_gesture(observer, [-9], node="new-gain")
        scope = observer.rig_get()["edit_feed"]
        records = observer.call("rig.edit.read", engine_run_id=scope["engine_run_id"])["records"]
        self.assertEqual([record["position"] for record in records], [1, 2, 3])
        self.assertIn("document_edit", records[1])
        self.assertEqual(records[2]["graph_position"], 2)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)

        call = EngineClient.call

        def without_ack(client, method, **kwargs):
            if client.client == "pedald-edits" and method == "rig.edit.ack":
                raise EngineError("engine_unreachable", "injected acknowledgement loss")
            return call(client, method, **kwargs)

        with patch.object(EngineClient, "call", without_ack):
            self.start_service()
            self.wait(lambda: any("injected acknowledgement loss" in line for line in self.lines))
            self.assertEqual(observer.rig_get()["edit_feed"]["acknowledged"], 0)
            self.assertEqual(self.filed("Clean", "new-gain")["gain_db"], -9)
            self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 6)
            self.assertEqual(self.playing("boost-gain")["gain_db"], 18)
            self.assertEqual(self.ask("GET", "/running")[1]["undo"], 3)
            self.stop_service()

        self.start_service()
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 3)
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 3)
        self.assertEqual(self.playing("boost-gain")["gain_db"], 18)
        self.assertEqual(self.ask("PUT", "/running", {"rig": "Lead"})[0], 200)
        self.assertEqual(self.ask("PUT", "/running", {"rig": "Clean"})[0], 200)
        self.wait(lambda: self.playing("boost-gain")["gain_db"] == 6)
        self.assertEqual(self.playing("new-gain")["gain_db"], -9)

    def test_panel_block_bypass_uses_the_retained_document_path(self):
        observer = self.enable_retained_edits()
        self.assertIn("live_document_patches", observer.hello()["features"])
        panel = self.client("rigpa")
        snapshot = panel.rig_get()
        load, seq = snapshot["load_id"], snapshot["seq"]
        permit = panel.call("rig.live.permit", if_load=load, if_seq=seq, ttl_ms=1000)["permit"]
        op = {"op": "bypass", "node": "amp-gain", "bypass": True}
        reply = panel.call("rig.patch", chain="main", ops=[op], if_load=load, if_seq=seq,
                           live={"document": True, "request": 1, "permit": permit})
        self.assertEqual(reply["status"], "queued")
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        self.assertTrue(self.playing()["bypass"])
        self.assertTrue(self.filed("Clean")["bypass"])
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
        self.assertIs(self.ask("GET", "/bypass")[1]["active"], False)

    def test_retained_graph_recall_uses_working_revision_during_storage_failure(self):
        allow_reads = threading.Event()
        read = edit_feed.EditFeed._read

        def read_if_ready(feed, run):
            return read(feed, run) if allow_reads.is_set() else None

        with patch.object(edit_feed.EditFeed, "_read", read_if_ready):
            observer = self.enable_retained_edits()
            self.service.on_loop(lambda: self.service.on_message(
                {"type": protocol.EVENT, "kind": 0x10, "source": 2, "a": 90, "b": 127}))
            self.wait(lambda: self.ask("GET", "/running")[1]["performance"])
            self.add_guarded_gain(self.client())
            self.wait(lambda: observer.rig_get()["edit_feed"]["head"] == 1)
            self.wait(lambda: self.ask("GET", "/running")[1]["save_pending"])
            self.assertEqual(self.ask("GET", "/running")[1]["undo"], 0)
            self.assertEqual(self.ask("PUT", "/running", {"rig": "Lead"})[0], 200)
            self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Lead")
            status, result = self.ask("PUT", "/running", {"rig": "Clean"})
            self.assertEqual((status, result.get("code")), (409, "edit_recovery_pending"))

            with patch.object(self.service.library, "commit_preset", side_effect=OSError("storage offline")):
                allow_reads.set()
                self.service.edit_feed.changed.set()
                self.wait(lambda: self.service.preset_writer.pending("Clean")[0])
                self.assertEqual(self.ask("PUT", "/running", {"rig": "Clean"})[0], 200)
                self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Clean")
                self.assertEqual(self.playing("new-gain")["gain_db"], -3)
                self.assertEqual(self.playing("boost-gain")["gain_db"], 0)
                self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
                self.assertEqual(observer.rig_get()["edit_feed"]["acknowledged"], 0)

        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        self.assertEqual(self.filed("Clean", "new-gain")["gain_db"], -3)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)

    def test_retained_edit_recovery_does_not_save_expression_or_repeat_the_undo_step(self):
        observer = self.enable_retained_edits()

        def playing_gain():
            nodes = observer.rig_get()["document"]["chains"][0]["nodes"]
            return next(node["gain_db"] for node in nodes if node["id"] == "boost-gain")

        self.stop_service()
        load = self.retained_gesture(observer, [4, 6])
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)

        local = self.client("mapped-expression")
        local.physical_params([{"op": "set_param", "node": "boost-gain", "param": "gain_db", "value": 18}],
                              chain="main", if_load=load)
        self.wait(lambda: playing_gain() == 18)
        local.close()

        call = EngineClient.call

        def without_ack(client, method, **kwargs):
            if client.client == "pedald-edits" and method == "rig.edit.ack":
                raise EngineError("engine_unreachable", "injected acknowledgement loss")
            return call(client, method, **kwargs)

        with patch.object(EngineClient, "call", without_ack):
            self.start_service()
            self.wait(lambda: self.filed("Clean", "boost-gain")["gain_db"] == 6)
            self.wait(lambda: any("injected acknowledgement loss" in line for line in self.lines))
            self.assertEqual(observer.rig_get()["edit_feed"]["acknowledged"], 0)
            self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
            self.assertEqual(playing_gain(), 18)
            self.stop_service()

        self.start_service()
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 2)
        history = json.loads((self.root / "state/history/Clean.json").read_text())
        self.assertEqual(len(history["undo"]), 1)
        self.assertEqual(history["edit_position"]["position"], 2)
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
        self.assertEqual(playing_gain(), 18)
        self.assertEqual(self.ask("PUT", "/running", {"rig": "Lead"})[0], 200)
        self.assertEqual(self.ask("PUT", "/running", {"rig": "Clean"})[0], 200)
        self.wait(lambda: playing_gain() == 6)

    def test_retained_edit_stays_pending_on_storage_failure_while_uart_expression_applies(self):
        observer = self.enable_retained_edits()
        try:
            with patch.object(self.service.library, "commit_preset", side_effect=OSError("storage offline")):
                self.retained_gesture(observer, range(1, 11))
                self.wait(lambda: self.ask("GET", "/running")[1]["save_failed"])
                self.assertEqual(observer.rig_get()["edit_feed"]["acknowledged"], 0)
                self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)
                self.service.on_loop(lambda: self.service.on_message(
                    {"type": protocol.EVENT, "kind": 0x10, "source": 2, "a": 90, "b": 127}))
                self.wait(lambda: self.ask("GET", "/running")[1]["performance"])
                nodes = observer.rig_get()["document"]["chains"][0]["nodes"]
                self.assertEqual(next(node["gain_db"] for node in nodes if node["id"] == "boost-gain"), 24)
            self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 10)
            self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 10)
            self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
            self.assertEqual(self.ask("GET", "/running")[1]["performance"][0]["node"], "boost-gain")
        finally:
            observer.close()

    def test_retained_edit_is_classified_when_the_named_preset_has_been_replaced(self):
        observer = self.enable_retained_edits()
        self.stop_service()
        self.retained_gesture(observer, [6])
        cupboard = library.RigLibrary(self.rigs, state_root=str(self.root / "state"))
        cupboard.put("Clean", json.dumps(rig("Clean", -8)).encode())
        self.start_service()
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        self.assertEqual(self.filed("Clean")["gain_db"], -8)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 0)
        self.assertEqual(self.ask("GET", "/running")[1]["recovery"], "unverified")
        record = json.loads((self.root / "state/unresolved-edits.json").read_text())[0]
        self.assertEqual((record["position"], record["rig"]), (1, "Clean"))

    def test_retained_edit_reaches_an_inactive_preset_under_its_new_name(self):
        observer = self.enable_retained_edits()
        self.retained_gesture(observer, [2])
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        self.stop_service()
        self.retained_gesture(observer, [6])
        library.RigLibrary(self.rigs, state_root=str(self.root / "state")).rename("Clean", "Sparkle")
        observer.rig_load("Lead.json")
        self.start_service()
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 2)
        self.assertEqual(observer.rig_get()["document"]["name"], "Lead")
        self.assertEqual(self.filed("Sparkle", "boost-gain")["gain_db"], 6)
        self.assertEqual(self.filed("Lead", "boost-gain")["gain_db"], 0)
        history = json.loads((self.root / "state/history/Sparkle.json").read_text())
        self.assertEqual(len(history["undo"]), 2)
        self.assertEqual(history["edit_position"]["positions"], [1, 2])

    def test_retained_batch_recovers_every_value_as_one_undo_step(self):
        observer = self.enable_retained_edits()
        self.stop_service()
        app = self.client("ljoss")
        snapshot = app.rig_get()
        load = snapshot["load_id"]
        permit = app.call("rig.live.permit", if_load=load, if_seq=snapshot["seq"], ttl_ms=1000)["permit"]
        ops = [{"op": "set_param", "node": node, "param": "gain_db", "value": value}
               for node, value in (("amp-gain", -12), ("boost-gain", 6))]
        staged = app.call("rig.patch", ops=ops, chain="main", if_load=load,
                          live={"request": 1, "permit": permit, "gesture": 1, "sample": 1, "begin": True})
        self.assertEqual(staged["status"], "queued")
        self.wait(lambda: observer.rig_get()["edit_feed"]["head"] == 1)
        app.close()
        self.start_service()
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        self.assertEqual(self.filed("Clean")["gain_db"], -12)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 6)
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
        self.assertEqual(self.ask("POST", "/undo")[0], 200)
        self.wait(lambda: self.filed("Clean", "boost-gain")["gain_db"] == 0)
        self.assertEqual(self.filed("Clean")["gain_db"], -6)

    def test_retained_cross_chain_batch_replays_and_undoes_both_chains(self):
        document = rig("Duo")
        voice = rig("Duo", -3)["chains"][0]
        voice.update(id="voice", name="Voice", input_channel=1, output_channel=1)
        document["chains"].append(voice)
        path = self.rigs / "Duo.json"
        path.write_text(json.dumps(document))
        observer = self.enable_retained_edits()
        if "live_cross_chain" not in observer.hello()["features"]:
            self.skipTest("engine does not advertise guarded cross-chain batches")
        status, result = self.ask("PUT", "/running", {"rig": "Duo"})
        self.assertEqual(status, 200, result)
        self.wait(lambda: (observer.rig_get().get("edit_feed") or {}).get("preset_id"))
        self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Duo")

        self.stop_service()
        app = self.client("ljoss")
        snapshot = app.rig_get()
        load = snapshot["load_id"]
        position = snapshot["edit_feed"]["head"] + 1
        permit = app.call("rig.live.permit", if_load=load, if_seq=snapshot["seq"], ttl_ms=1000)["permit"]
        ops = [{"op": "set_param", "chain": chain, "node": "amp-gain", "param": "gain_db", "value": value}
               for chain, value in (("main", -12), ("voice", 6))]
        staged = app.call("rig.patch", ops=ops, if_load=load,
                          live={"request": 1, "permit": permit, "gesture": 1, "sample": 1, "begin": True})
        self.assertEqual(staged["status"], "queued")
        self.wait(lambda: observer.rig_get()["edit_feed"]["head"] == position)
        self.start_service()
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == position)

        def saved_gains():
            return {chain["id"]: next(node["gain_db"] for node in chain["nodes"] if node["id"] == "amp-gain")
                    for chain in json.loads(path.read_text())["chains"]}

        self.assertEqual(saved_gains(), {"main": -12, "voice": 6})
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
        self.assertEqual(self.ask("POST", "/undo")[0], 200)
        self.wait(lambda: saved_gains() == {"main": -6, "voice": -3})

    def test_engine_restart_preserves_checkpoint_sound_with_an_unrecovered_edit(self):
        observer = self.enable_retained_edits()
        service = self.service
        path = self.root / "state/resume.json"

        def captured(seq):
            if not path.exists():
                return False
            record = json.loads(path.read_text())
            return record["seq"] == seq and not record["provenance_complete"]

        with patch.object(service.edit_feed, "_read", return_value=None):
            self.retained_gesture(observer, [6])
            before = observer.rig_get()
            self.wait(lambda: captured(before["seq"]), 8, "playback checkpoint did not describe the unresolved edit")
            self.assertEqual(before["edit_feed"]["acknowledged"], 0)
            self.stop_service()
        observer.close()
        self.engine_process.send_signal(signal.SIGTERM)
        self.engine_process.wait(10)
        self.assertEqual(service.resume.seed(), 0)
        self.start_engine()
        self.start_service()
        observer = self.client("observer")
        fresh = observer.rig_get()
        self.assertNotEqual(fresh["edit_feed"]["engine_run_id"], before["edit_feed"]["engine_run_id"])
        self.assertEqual(fresh["edit_feed"]["head"], 0)
        nodes = fresh["document"]["chains"][0]["nodes"]
        self.assertEqual(next(node["gain_db"] for node in nodes if node["id"] == "boost-gain"), 6)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0)
        state = self.ask("GET", "/running")[1]
        self.assertEqual((state["undo"], state["recovery"]), (0, "unverified"))
        self.wait(lambda: observer.rig_get()["edit_feed"].get("preset_id") == before["edit_feed"]["preset_id"])
        self.assertEqual(self.ask("PUT", "/running", {"rig": "Clean"})[0], 200)
        self.wait(lambda: observer.rig_get()["edit_feed"].get("preset_id"))
        self.retained_gesture(observer, [5])
        self.wait(lambda: observer.rig_get()["edit_feed"]["acknowledged"] == 1)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 5)

    def test_an_expression_sample_from_an_earlier_load_is_rejected_at_the_engine(self):
        client = self.client()
        if not client.rig_get().get("load_id"):
            self.skipTest("engine does not advertise load IDs")
        self.wait(lambda: self.ask("GET", "/running")[1].get("load_id"), 3)

        def cross_loads():
            result = self.service.drive_param({"element": "boost", "slot": "gain", "param": "gain_db",
                                               "value": 127}, from_uart=True)
            self.assertTrue(result["ok"])
            # Keep pedald's view on the first load while the independent engine client switches twice.
            client.rig_load("Lead.json")
            client.rig_load("Clean.json")
            self.service.send_params(time.monotonic() + daemon.PARAM_INTERVAL_S)

        self.service.on_loop(cross_loads)
        self.assertEqual(self.playing("boost-gain")["gain_db"], 0.0)
        self.assertTrue(any("stale_load" in line for line in self.lines), self.lines)

    def test_undo_requested_for_an_earlier_load_is_rejected(self):
        old_load = self.ask("GET", "/running")[1].get("load_id")
        if not old_load:
            self.skipTest("engine does not advertise load IDs")
        self.set_gain(self.client(), -9.0)
        self.wait(lambda: self.filed("Clean")["gain_db"] == -9.0, 3)
        for name in ("Lead", "Clean"):
            status, reply = self.ask("PUT", "/running", {"rig": name})
            self.assertEqual(status, 200, reply)
            self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == name, 3)
        status, reply = self.ask("POST", "/undo", {"if_load": old_load})
        self.assertEqual((status, reply["code"]), (409, "stale_load"))
        self.assertEqual(self.playing()["gain_db"], -9.0)

    def test_undo_and_redo(self):
        client = self.client()
        self.set_gain(client, -12.0)
        self.wait(lambda: self.filed("Clean")["gain_db"] == -12.0, 3)
        self.ask("POST", "/event", {"kind": 0x10, "a": 82, "b": 127})   # a performance stays on top
        self.wait(lambda: self.ask("GET", "/running")[1]["performance"], 3)
        status, reply = self.ask("POST", "/undo")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.playing()["gain_db"], -6.0)
        self.assertTrue(self.playing("boost-gain").get("bypass"))
        self.wait(lambda: not self.ask("GET", "/running")[1]["save_pending"])
        self.assertEqual(self.filed("Clean")["gain_db"], -6.0)
        self.assertFalse(self.filed("Clean", "boost-gain").get("bypass"))
        status, reply = self.ask("POST", "/redo")
        self.assertEqual(status, 200, reply)
        self.assertEqual(self.playing()["gain_db"], -12.0)
        self.wait(lambda: not self.ask("GET", "/running")[1]["save_pending"])
        self.assertEqual(self.filed("Clean")["gain_db"], -12.0)
        self.assertEqual(self.ask("POST", "/redo")[0], 409)

    def test_a_run_on_one_knob_is_one_step_and_another_knob_is_another(self):
        client = self.client()
        for value in (-7.0, -8.0, -9.0):
            self.set_gain(client, value)
            time.sleep(0.15)
        self.wait(lambda: self.ask("GET", "/running")[1]["undo"] == 1 and self.playing()["gain_db"] == -9.0, 3)
        self.set_gain(client, 3.0, node="boost-gain")
        self.wait(lambda: self.ask("GET", "/running")[1]["undo"] == 2, 3, "a second control is a second step")
        self.ask("POST", "/undo")
        self.assertEqual(self.playing("boost-gain")["gain_db"], 0.0)
        self.assertEqual(self.playing()["gain_db"], -9.0)
        self.ask("POST", "/undo")
        self.assertEqual(self.playing()["gain_db"], -6.0)

    def test_a_gesture_is_one_step(self):
        client = self.client()
        self.set_gain(client, -7.0, tag="gesture:1")
        self.set_gain(client, 2.0, node="boost-gain", tag="gesture:1")
        self.wait(lambda: self.playing("boost-gain")["gain_db"] == 2.0, 3)
        self.wait(lambda: self.ask("GET", "/running")[1]["undo"] == 1, 3)
        time.sleep(0.2)
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)

    def test_after_both_restart_the_document_and_the_overlay_are_kept(self):
        self.ask("POST", "/event", {"kind": 0x10, "a": 82, "b": 127})
        self.wait(lambda: self.ask("GET", "/running")[1]["performance"], 3)
        self.wait(lambda: (self.root / "state" / "resume.json").exists()
                  and json.loads((self.root / "state" / "resume.json").read_text())["overlay"], 8, "no record")
        startup = self.service.resume
        self.stop_service()
        self.engine_process.send_signal(signal.SIGTERM)
        self.engine_process.wait(10)
        # The boot projection can lag or be absent after interruption. Use the real seed path.
        (self.rigs / "last.json").write_text(json.dumps(rig("Clean", -6.0)))
        self.assertEqual(startup.seed(), 0)
        self.start_engine()
        self.start_service()
        self.assertTrue(self.playing("boost-gain").get("bypass"))
        self.wait(lambda: self.ask("GET", "/running")[1]["performance"], 3, "the overlay wasn't kept")
        self.set_gain(self.client(), -9.0)
        self.wait(lambda: self.filed("Clean")["gain_db"] == -9.0, 3)
        self.assertFalse(self.filed("Clean", "boost-gain").get("bypass"))

    def test_playback_checkpoint_restarts_with_an_unsaved_edit_without_changing_undo(self):
        # Runtime counterpart to independent-playback-restart.
        service = self.service
        path = self.root / "state" / "resume.json"

        def checkpointed():
            if not path.exists():
                return False
            record = json.loads(path.read_text())
            return record["overlay"] and any(
                node.get("gain_db") == -18.0 for node in record["document"]["chains"][0]["nodes"])

        with patch.object(service.library, "commit_preset", side_effect=OSError("preset storage failed")):
            self.set_gain(self.client(), -18.0)
            self.wait(lambda: self.ask("GET", "/running")[1]["undo"] == 1)
            service.on_loop(lambda: service.on_message(
                {"type": protocol.EVENT, "kind": 0x10, "source": 2, "a": 90, "b": 127}))
            self.wait(checkpointed, 8, "no checkpoint with the edit and the expression overlay")
            self.stop_service()
        self.engine_process.send_signal(signal.SIGTERM)
        self.engine_process.wait(10)
        (self.rigs / "last.json").unlink()
        self.assertEqual(service.resume.seed(), 0)
        self.start_engine()
        self.start_service()
        self.assertEqual(self.playing()["gain_db"], -18.0)
        self.assertEqual(self.playing("boost-gain")["gain_db"], 24.0)
        state = self.ask("GET", "/running")[1]
        self.assertEqual((state["undo"], state["recovery"], state["save_pending"]), (0, "unverified", False))
        self.assertEqual([item["node"] for item in state["performance"]], ["boost-gain"])
        self.assertEqual(self.filed("Clean")["gain_db"], -6.0)
        self.assertEqual(self.filed("Clean", "boost-gain")["gain_db"], 0.0)
        self.assertEqual(self.ask("PUT", "/running", {"rig": "Clean"})[0], 200)
        self.wait(lambda: self.playing()["gain_db"] == -6.0)
        self.assertEqual(self.playing("boost-gain")["gain_db"], 0.0)

    def test_switching_away_and_back_restores_the_stored_values(self):
        self.ask("POST", "/event", {"kind": 0x10, "a": 82, "b": 127})
        self.wait(lambda: self.playing("boost-gain").get("bypass"), 3)
        self.assertEqual(self.ask("PUT", "/running", {"rig": "Lead"})[0], 200)
        self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Lead", 3)
        self.assertEqual(self.ask("GET", "/running")[1]["performance"], [])
        self.assertEqual(self.ask("PUT", "/running", {"rig": "Clean"})[0], 200)
        self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Clean", 3)
        self.assertFalse(self.playing("boost-gain").get("bypass"))

    def test_an_edit_made_just_before_a_switch_is_saved_to_its_own_rig(self):
        self.set_gain(self.client(), -14.0)
        self.wait(lambda: self.ask("GET", "/running")[1]["undo"] == 1, 3)
        self.ask("PUT", "/running", {"rig": "Lead"})
        self.wait(lambda: self.filed("Clean")["gain_db"] == -14.0, 3)
        self.assertEqual(self.filed("Lead")["gain_db"], -3.0)

    def test_an_unnamed_client_is_shown_and_never_saved(self):
        self.client(None).rig_patch([{"op": "set_param", "node": "amp-gain", "param": "gain_db", "value": -20.0}], chain="main")
        self.wait(lambda: self.service.rig_state.overlay, 3, "it wasn't seen")
        time.sleep(1.5)
        self.assertEqual(self.filed("Clean")["gain_db"], -6.0)

    def test_a_whole_document_from_an_app_is_merged_key_by_key(self):
        self.ask("POST", "/event", {"kind": 0x10, "a": 82, "b": 127})
        self.wait(lambda: self.service.rig_state.overlay, 3)
        client = self.client()
        document = client.rig_get()["document"]
        document["chains"][0]["nodes"][1]["gain_db"] = -15.0      # the bypass is left as it saw it
        client.rig_apply(document)
        self.wait(lambda: self.filed("Clean")["gain_db"] == -15.0, 3, "the edit wasn't saved")
        self.assertFalse(self.filed("Clean", "boost-gain").get("bypass"))
        self.assertTrue(self.service.rig_state.overlay)

    def test_a_tuners_mount_is_nothing(self):
        client = self.client()
        document = client.rig_get()["document"]
        chain = document["chains"][0]
        chain["nodes"].insert(1, {"id": "tuner", "type": "nc.tuner", "meta": {"ephemeral": "tuner"}})
        for connection in chain["connections"]:
            if connection["from"] == "in":
                connection["from"] = "tuner"
        chain["connections"].append({"from": "in", "from_port": 0, "to": "tuner", "to_port": 0})
        client.rig_apply(document)
        self.wait(lambda: any(n["type"] == "nc.tuner" for n in client.rig_get()["document"]["chains"][0]["nodes"]), 3)
        time.sleep(1.5)
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 0)
        self.assertNotIn("nc.tuner", (self.rigs / "Clean.json").read_text())

    def test_a_stale_undo_is_409(self):
        self.set_gain(self.client(), -12.0)
        self.wait(lambda: self.ask("GET", "/running")[1]["undo"] == 1, 3)
        state = self.service.rig_state
        state.seq -= 1
        self.assertEqual(self.ask("POST", "/undo")[0], 409)
        state.seq += 1

    def test_new_duplicate_and_from_running(self):
        status, reply = self.ask("POST", "/library/rigs", {"name": "Blank", "from": None})
        self.assertEqual(status, 201, reply)
        self.assertEqual(self.ask("GET", "/bank")[1]["banks"], [["Clean", "Blank", "Lead"]])
        status, reply = self.ask("POST", "/library/rigs", {"name": "Blank", "from": None})
        self.assertEqual(status, 409)
        status, reply = self.ask("POST", "/library/rigs", {"name": "Dup", "from": "Lead"})
        self.assertEqual(status, 201)
        self.assertEqual(self.filed("Dup")["gain_db"], -3.0)
        self.ask("POST", "/event", {"kind": 0x10, "a": 82, "b": 127})
        self.wait(lambda: self.service.rig_state.overlay, 3)
        status, reply = self.ask("POST", "/library/rigs", {"name": "Copy", "from": ":running", "load": True})
        self.assertEqual(status, 201, reply)
        self.assertFalse(self.filed("Copy", "boost-gain").get("bypass"))
        self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Copy", 3)
        status, reply = self.ask("PUT", "/running", {"rig": "Blank"})
        self.assertEqual(status, 200, reply)                      # the blank rig plays

    def test_renaming_the_running_rig(self):
        self.set_gain(self.client(), -12.0)
        self.wait(lambda: self.filed("Clean")["gain_db"] == -12.0, 3)
        status, reply = self.ask("POST", "/library/rigs/Clean/rename", {"to": "Sparkle"})
        self.assertEqual(status, 200, reply)
        self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Sparkle", 3, "it wasn't renamed")
        self.wait(lambda: self.client("reader").rig_get()["document"]["name"] == "Sparkle", 3)
        self.assertEqual(self.ask("GET", "/bank")[1]["banks"], [["Lead", "Sparkle"]] )
        self.assertEqual(self.ask("GET", "/running")[1]["undo"], 1)
        self.assertEqual(self.ask("POST", "/undo")[0], 200)
        self.wait(lambda: not self.ask("GET", "/running")[1]["save_pending"])
        self.assertEqual(self.filed("Sparkle")["gain_db"], -6.0)
        self.assertTrue((self.root / "state" / "history" / "Sparkle.json").exists())

    def test_deleting_the_playing_rig_moves_to_its_neighbour(self):
        self.set_gain(self.client(), -12.0)
        self.wait(lambda: (self.root / "state" / "history" / "Clean.json").exists(), 3)
        self.assertEqual(self.ask("DELETE", "/library/rigs/Clean")[0], 200)
        self.wait(lambda: self.ask("GET", "/running")[1]["rig"] == "Lead", 3, "the pedal didn't move")
        self.assertFalse((self.root / "state" / "history" / "Clean.json").exists())

    def test_the_bank_routes(self):
        status, revised = self.ask("PUT", "/bank", {"banks": [["Lead"], ["Clean"]]})
        self.assertEqual(status, 200)
        self.assertTrue(revised["revision"])
        self.assertEqual(self.ask("GET", "/bank")[1],
                         {"banks": [["Lead"], ["Clean"]], "bank": 1, "rig": 0, "revision": revised["revision"]})
        self.assertEqual(self.ask("PUT", "/bank", {"banks": [["Nope"]]})[0], 400)
        self.assertEqual(self.ask("PUT", "/bank", {"banks": [[]]})[0], 400)
        self.assertEqual(self.ask("PUT", "/bank", {"banks": [["Lead"] * 9]})[0], 400)

    def test_playing_a_rig_that_doesnt_exist_is_404(self):
        self.assertEqual(self.ask("PUT", "/running", {"rig": "Nope"})[0], 404)

    def test_an_edit_while_pedald_is_down_is_kept_separate_from_the_preset(self):
        self.wait(lambda: (self.root / "state" / "resume.json").exists(), 8, "no record")
        self.stop_service()
        self.set_gain(self.client(), -18.0)
        self.start_service()
        self.assertEqual(self.playing()["gain_db"], -18.0)
        state = self.ask("GET", "/running")[1]
        self.assertEqual(state["recovery"], "unverified")
        self.assertEqual(state["undo"], 0)
        self.assertFalse(state["save_pending"])
        self.assertEqual(self.filed("Clean")["gain_db"], -6.0)


if __name__ == "__main__":
    unittest.main()


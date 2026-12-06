"""Fault tests for the independent playback checkpoint and boot projection."""
import json
import pathlib
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1] / "rootfs/usr/local/lib"))

from pedald import resume  # noqa: E402
from pedald.engine import EngineError  # noqa: E402


class FakeEngine:
    def __init__(self):
        self.document = {"name": "Clean", "chains": []}
        self.seq = 1
        self.load = "run:1"
        self.calls = 0

    def playback_checkpoint(self):
        self.calls += 1
        return {"document": self.document, "seq": self.seq, "load_id": self.load}

    def close(self):
        pass


class Checkpoints(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)
        self.default = self.root / "default.json"
        self.default.write_text(json.dumps({"name": "Default", "chains": []}))
        self.state = self.root / "state"
        self.last = self.root / "last.json"
        self.engine = FakeEngine()
        self.r = resume.Resume(self.engine, self.root, default_rig=self.default,
                               state_root=self.state, owner="does-not-exist")
        self.r.start()
        self.addCleanup(self.r.stop)

    def source(self, overlay=()):
        return resume.PlaybackSource(self.engine.document["name"], self.engine.load, self.engine.seq, overlay)

    def capture(self, overlay=(), start=0):
        self.r.tick(start, self.source(overlay))
        self.r.tick(start + 2000, self.source(overlay))
        return self.r.future.result(timeout=2)

    def record(self):
        return json.loads((self.state / "resume.json").read_text())

    def test_seed_writes_the_default_if_no_checkpoint_exists(self):
        self.assertEqual(self.r.seed(), 0)
        self.assertEqual(json.loads(self.last.read_text())["name"], "Default")

    def test_seed_preserves_a_valid_legacy_file(self):
        self.last.write_text(json.dumps(self.engine.document))
        self.assertEqual(self.r.seed(), 0)
        self.assertEqual(json.loads(self.last.read_text()), self.engine.document)

    def test_matching_legacy_metadata_is_read_for_migration(self):
        self.last.write_text(json.dumps(self.engine.document))
        self.state.mkdir()
        (self.state / "resume.json").write_text(json.dumps({
            "rig": "Clean", "hash": resume.checksum(self.engine.document), "overlay": []}))
        document, record, mode = self.r.read()
        self.assertEqual(document, self.engine.document)
        self.assertEqual((record["rig"], mode), ("Clean", "legacy"))

    def test_quiet_capture_is_coherent_and_does_not_repeat(self):
        self.r.tick(0, self.source())
        self.r.tick(1000, self.source())
        self.assertIsNone(self.r.future)
        self.capture(overlay=(("main", "gain", "gain_db", "perf"),), start=1000)
        self.assertEqual(self.record()["overlay"], [["main", "gain", "gain_db", "perf"]])
        self.assertEqual(self.record()["document"], self.engine.document)
        self.r.tick(7000, self.source((("main", "gain", "gain_db", "perf"),)))
        self.assertEqual(self.engine.calls, 1)

    def test_sustained_motion_cannot_keep_deferring_checkpoint(self):
        for second in range(6):
            self.engine.seq = second + 1
            self.r.tick(second * 1000, self.source())
        self.r.future.result(timeout=2)
        self.assertEqual(self.record()["seq"], 6)

    def test_new_rig_with_same_sequence_is_captured_by_load(self):
        self.capture()
        self.engine.document = {"name": "Lead", "chains": []}
        self.engine.load = "run:2"
        self.capture(start=3000)
        self.assertEqual(self.record()["rig"], "Lead")
        self.assertEqual(json.loads((self.root / "last.prev.json").read_text())["name"], "Clean")

    def test_interrupted_projection_is_regenerated_at_boot(self):
        self.capture()
        self.engine.document = {"name": "Lead", "chains": []}
        self.engine.load = "run:2"
        with patch.object(self.r, "_project", side_effect=OSError("power off after durable record")):
            self.assertIsNone(self.capture(start=3000))
        self.assertEqual(self.record()["rig"], "Lead")
        self.assertEqual(json.loads(self.last.read_text())["name"], "Clean")
        self.assertEqual(self.r.seed(), 0)
        self.assertEqual(json.loads(self.last.read_text())["name"], "Lead")

    def test_interrupted_checkpoint_write_preserves_the_last_pair(self):
        self.capture()
        old = self.record()
        self.engine.document = {"name": "Lead", "chains": []}
        self.engine.load = "run:2"
        with patch.object(resume, "write_atomic_plain", side_effect=OSError("storage offline")):
            self.assertIsNone(self.capture(start=3000))
        self.assertEqual(self.record(), old)
        self.assertEqual(json.loads(self.last.read_text())["name"], "Clean")

    def test_corrupt_checkpoint_falls_back_to_a_saved_preset(self):
        self.capture()
        record = self.record()
        record["document"]["chains"].append({"incomplete": True})
        (self.state / "resume.json").write_text(json.dumps(record))
        saved = {"name": "Clean", "chains": [{"id": "main", "nodes": []}]}
        self.assertEqual(self.r.seed(lambda name: saved if name == "Clean" else None), 0)
        self.assertEqual(json.loads(self.last.read_text()), saved)
        self.assertEqual(self.r.read()[2], "stored_preset")

    def test_racing_revision_is_only_checkpointed_without_provenance_at_the_limit(self):
        source = self.source((("main", "gain", "gain_db", "perf"),))
        self.r.tick(0, source)
        self.engine.seq += 1
        self.r.tick(2000, source)
        self.assertIsNone(self.r.future.result(timeout=2))
        self.assertFalse(self.last.exists())
        self.r.tick(5000, source)
        self.r.future.result(timeout=2)
        record = self.record()
        self.assertEqual(record["seq"], self.engine.seq)
        self.assertEqual(record["overlay"], [])
        self.assertFalse(record["provenance_complete"])

    def test_engine_failure_retains_last_good_checkpoint(self):
        self.capture()
        self.engine.seq += 1
        with patch.object(self.engine, "playback_checkpoint", side_effect=EngineError("offline", "connection lost")):
            self.assertIsNone(self.capture(start=3000))
        self.assertEqual(self.record()["seq"], 1)

    def test_a_clients_view_node_is_never_saved(self):
        # The tuner's node is mounted by a client while its view is up, and its output is silence
        # (namchain docs/tuner.md). Saved as it stands, a power cycle would bring the pedal back
        # muted, playing a node no editor draws -- so the record keeps the chain it had without it.
        self.engine.document = {
            "name": "Crunch Lead",
            "chains": [{
                "id": "main",
                "nodes": [
                    {"id": "in", "type": "nc.input"},
                    {"id": "tuner", "type": "nc.tuner", "meta": {"ephemeral": "tuner"}},
                    {"id": "amp", "type": "nc.nam", "model": "A2-Lite"},
                    {"id": "out", "type": "nc.output"},
                ],
                "connections": [
                    {"from": "in", "to": "tuner"},
                    {"from": "tuner", "to": "amp"},
                    {"from": "amp", "to": "out"},
                ],
            }],
        }
        self.capture()
        saved = self.record()["document"]
        chain = saved["chains"][0]
        self.assertEqual([n["id"] for n in chain["nodes"]], ["in", "amp", "out"])
        self.assertEqual(chain["connections"],
                         [{"from": "in", "to": "amp"}, {"from": "amp", "to": "out"}])


if __name__ == "__main__":
    unittest.main()

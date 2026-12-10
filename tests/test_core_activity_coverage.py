"""Check that an empty-room calibration cannot stand in for a formal trial."""
import ast
import csv
import hashlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tools"))
from validate_session import CORE_ACTIONS, FALL_ACTIONS


class CoreActivityCoverageTest(unittest.TestCase):
    def test_formal_empty_room_selection_is_distinct_from_reference(self):
        tree = ast.parse((ROOT / "tools" / "esp_csi_tool.py").read_text(encoding="utf-8"))
        assignment = next(node for node in tree.body if isinstance(node, ast.Assign)
                          and any(isinstance(target, ast.Name) and target.id == "COLLECTION_ITEMS"
                                  for target in node.targets))
        selectors = {key: (action, role) for key, action, role, *_ in ast.literal_eval(assignment.value)}
        self.assertEqual(selectors["activity_none"], ("none", "activity"))
        self.assertEqual(selectors["empty_room_reference"], ("none", "empty_room_reference"))

    def test_strict_cli_rejects_reference_only_none_then_accepts_formal_none(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rows = []

            def add(action, role="activity", quality="pass"):
                rid = str(len(rows))
                csv_path = root / f"{rid}.csv"
                csv_path.write_text("synthetic fixture\n", encoding="utf-8")
                sha = hashlib.sha256(csv_path.read_bytes()).hexdigest()
                sidecar = root / f"{rid}.json"
                sidecar.write_text(json.dumps({"recording": {"recording_id": rid, "sha256": sha}}),
                                   encoding="utf-8")
                rows.append(dict(recording_id=rid, relative_csv_path=csv_path.name,
                                 sidecar_path=sidecar.name, sha256=sha, participant_id="p",
                                 session_id="s", room_id="r", receiver_id="rx", action=action,
                                 status="complete", calibration_role=role, quality_status=quality,
                                 frame_count=500, sequence_gap_count=0, device_telemetry_samples=4,
                                 fall_type="demonstrated_fall" if action in FALL_ACTIONS else ""))

            def strict_run():
                with (root / "session_manifest.csv").open("w", encoding="utf-8", newline="") as handle:
                    writer = csv.DictWriter(handle, fieldnames=list(rows[0]))
                    writer.writeheader()
                    writer.writerows(rows)
                return subprocess.run([sys.executable, str(ROOT / "tools" / "validate_session.py"),
                                       str(root), "--require-core-actions"], capture_output=True, text=True)

            for action in sorted(CORE_ACTIONS - {"none"}):
                add(action)
            add("none", "empty_room_reference")
            add("none", quality="warn")
            failed = strict_run()
            self.assertEqual(failed.returncode, 1)
            self.assertIn("Session is missing required actions: ['none']", failed.stdout)
            add("none")
            passed = strict_run()
            self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
            self.assertEqual(json.loads(passed.stdout)["recordings"], 16)


if __name__ == "__main__":
    unittest.main()

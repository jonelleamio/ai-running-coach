"""Palier D — quarantaine persistante des activités (`activities/quarantine.json`).

Une activité en quarantaine ne doit jamais revenir par une synchronisation : `--validate` la refuse,
l'index ne la compte pas, et `arc_quarantine.py check` le dit avant toute écriture.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import arc_index as I  # noqa: E402
import arc_quarantine as Q  # noqa: E402


def activity(gid=None, sid=None, day="2026-06-01"):
    blk = {"arc": 1, "kind": "activity", "date": day, "sport": "running", "duration_s": 3600, "distance_m": 10000}
    if gid:
        blk["garmin_activity_id"] = gid
    if sid:
        blk["strava_activity_id"] = sid
    return f"# Séance\n\n```arc\n{json.dumps(blk)}\n```\n"


class QuarantineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ws = Path(self.tmp.name)
        (self.ws / "activities").mkdir()

    def tearDown(self):
        self.tmp.cleanup()

    def test_add_is_idempotent_and_prefix_insensitive(self):
        self.assertTrue(Q.add(self.ws, "strava", "s123", "doublon"))
        self.assertFalse(Q.add(self.ws, "strava", "123", "doublon"))
        self.assertIn("strava:123", Q.load(self.ws))

    def test_missing_reason_is_refused(self):
        (self.ws / Q.QUARANTINE_FILE).write_text(json.dumps({"version": 1, "entries": [{"source": "garmin", "id": "1"}]}))
        with self.assertRaises(Q.QuarantineError):
            Q.load(self.ws)

    def test_unreadable_file_is_an_error_not_an_empty_list(self):
        (self.ws / Q.QUARANTINE_FILE).write_text("{")
        with self.assertRaises(Q.QuarantineError):
            Q.load(self.ws)

    def test_check_exit_code(self):
        Q.add(self.ws, "garmin", "42", "import mal daté")
        run = lambda gid: subprocess.run([sys.executable, str(REPO / "scripts/arc_quarantine.py"), "check",
                                          "--workspace", str(self.ws), "--garmin-id", gid], capture_output=True, text=True)
        self.assertEqual(run("42").returncode, Q.EXIT_QUARANTINED)
        self.assertEqual(run("43").returncode, 0)

    def test_validate_refuses_quarantined_activity(self):
        Q.add(self.ws, "garmin", "42", "import mal daté")
        path = self.ws / "activities/2026-06-01_running.md"
        path.write_text(activity(gid=42))
        ok, errors, _ = I.validate_file(path)
        self.assertFalse(ok)
        self.assertTrue(any("quarantaine" in e for e in errors))
        path.write_text(activity(gid=43))
        self.assertTrue(I.validate_file(path)[0])

    def test_validate_refuses_merge_into_another_session_file(self):
        """Une sync qui fusionne l'id en quarantaine dans le fichier d'une autre séance du même jour est arrêtée."""
        Q.add(self.ws, "garmin", "42", "trace corrompue")
        path = self.ws / "activities/2026-10-14_trail.md"
        path.write_text(activity(gid=42, day="2026-10-14").replace('"duration_s"', '"name": "x", "duration_s"'))
        self.assertFalse(I.validate_file(path)[0])

    def test_index_does_not_count_and_reacts_to_list_changes(self):
        (self.ws / "activities/2026-06-01_running.md").write_text(activity(gid=42))
        conn = I.open_db(self.ws, memory=True)
        I.index_workspace(conn, self.ws)
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM activity").fetchone()[0], 1)
        Q.add(self.ws, "garmin", "42", "import mal daté")
        I.index_workspace(conn, self.ws)  # fichier inchangé, liste changée : relu quand même
        self.assertEqual(conn.execute("SELECT COUNT(*) FROM activity").fetchone()[0], 0)
        issues = conn.execute("SELECT issues FROM source_file WHERE path = 'activities/2026-06-01_running.md'").fetchone()[0]
        self.assertIn("quarantaine", issues)


if __name__ == "__main__":
    unittest.main()

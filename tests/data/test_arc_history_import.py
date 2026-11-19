"""Palier D — reconstruction d'historique depuis l'export Strava (`scripts/arc_history_import.py`).

Données synthétiques uniquement : un export Strava minimal (activities.csv + TCX/GPX) est fabriqué
dans un dossier temporaire. Vérifie : une séance canonique par sortie réelle, aucune séance comptée
deux fois, quarantaine respectée, import idempotent et conforme au contrat.
"""

from __future__ import annotations

import csv
import datetime as dt
import gzip
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "scripts"))
import arc_history_import as H  # noqa: E402
import arc_quarantine as Q  # noqa: E402

UTC = dt.timezone.utc
DECISIONS = {
    "fragment_max_m": 500, "duplicate_overlap_ratio": 0.5,
    "source_priority": ["garmin", "samsung_health", "amazfit", "Kiprun"],
    "gps_corrections": {"104": {"distance_m": 10030, "reason": "saut GPS"}},
    "manual_entries": {"103": "saisie sans GPS"},
    "declared_entries": {"107": "saisie sans fichier, non confirmée",
                         "108": {"reason": "course confirmée", "confirmed": True}}, "garmin_only_kept": {"9002": "séance Garmin seule"},
    "garmin_quarantine": {"9003": "import mal daté"}, "garmin_mixed_provisional": {}, "garmin_fragments": {},
    "timezone_boxes": [[-135, -125, "Pacific/Pitcairn"]],
    "gear": {"777": {"gear_id": "paire-a", "confirmed_from": None}},
}


def tcx(creator, start, lat=-40.0, lon=-140.0):
    t = start.strftime("%Y-%m-%dT%H:%M:%SZ")
    return (f'<?xml version="1.0"?><TrainingCenterDatabase><Activities><Activity Sport="Run"><Id>{t}</Id><Lap><Track>'
            f"<Trackpoint><Time>{t}</Time><Position><LatitudeDegrees>{lat}</LatitudeDegrees>"
            f"<LongitudeDegrees>{lon}</LongitudeDegrees></Position></Trackpoint></Track></Lap>"
            f'<Creator xsi:type="Device_t"><Name>{creator}</Name></Creator></Activity></Activities></TrainingCenterDatabase>').encode()


def strava_row(sid, start, km, minutes, file="", hr="", gear="", name="Course à pied"):
    row = [""] * 104
    mois = {v: k for k, v in H.MOIS.items()}[start.month]
    row[H.COL["id"]] = sid
    row[H.COL["date"]] = f"{start.day} {mois} {start.year}, {start:%H:%M:%S}"
    row[H.COL["name"]], row[H.COL["type"]], row[H.COL["file"]] = name, H.RUN_TYPE, file
    row[H.COL["elapsed"]] = row[H.COL["moving"]] = f"{minutes * 60:.1f}"
    row[H.COL["distance"]] = f"{km * 1000:.1f}"
    row[H.COL["hr_avg"]], row[H.COL["gear"]] = hr, gear
    return row


class HistoryImportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.export, self.ws = root / "export", root / "ws"
        (self.export / "activities").mkdir(parents=True)
        (self.ws / "activities").mkdir(parents=True)
        t0 = dt.datetime(2026, 9, 23, 10, 0, tzinfo=UTC)
        files = {"a.tcx.gz": tcx("Samsung Health", t0), "b.tcx.gz": tcx("Kiprun", t0),
                 "e.tcx.gz": tcx("Samsung Health", t0 + dt.timedelta(days=2)),
                 "f.tcx.gz": tcx("Samsung Health", t0 + dt.timedelta(days=4), lon=-130.0)}
        for name, data in files.items():
            (self.export / "activities" / name).write_bytes(gzip.compress(data))
        rows = [
            strava_row("101", t0, 5.0, 40, "activities/a.tcx.gz", hr="150.0", gear="777.0"),
            strava_row("102", t0 + dt.timedelta(minutes=1), 5.2, 39, "activities/b.tcx.gz"),  # même sortie, autre app
            strava_row("103", t0 + dt.timedelta(days=1), 10.0, 65),                            # saisie manuelle
            strava_row("104", t0 + dt.timedelta(days=2), 479.9, 62, "activities/e.tcx.gz", hr="160.0"),  # saut GPS
            strava_row("105", t0 + dt.timedelta(days=3), 0.2, 2),                              # fragment
            strava_row("106", t0 + dt.timedelta(days=4), 8.0, 60, "activities/f.tcx.gz", hr="155.0"),  # en voyage
            strava_row("107", t0 + dt.timedelta(days=5), 5.0, 30),                            # déclarée, non confirmée
            strava_row("108", t0 + dt.timedelta(days=6), 5.0, 30),                            # déclarée, confirmée
        ]
        with open(self.export / "activities.csv", "w", newline="", encoding="utf-8") as f:
            csv.writer(f).writerows([["x"] * 104] + rows)
        self.garmin = [
            {"id": 9002, "type": "running", "start": "2026-10-01 12:57:34", "tz": "Europe/Paris", "d": 6205.6, "t": 2955.4, "hr": 158},
            {"id": 9003, "type": "running", "start": "2026-06-01 10:00:42", "tz": "Europe/Paris", "d": 21760.0, "t": 9878.0},
        ]
        base = self.ws / H.DEFAULT_DIR
        base.mkdir(parents=True)
        (base / "decisions.json").write_text(json.dumps(DECISIONS), encoding="utf-8")
        (base / "garmin_connect.json").write_text(json.dumps(self.garmin), encoding="utf-8")

    def tearDown(self):
        self.tmp.cleanup()

    def manifest(self):
        H.main(["manifest", "--workspace", str(self.ws), "--export", str(self.export)])
        return json.loads((self.ws / H.DEFAULT_DIR / "out/canonical.json").read_text(encoding="utf-8"))

    def test_one_canonical_session_per_real_run(self):
        canon = self.manifest()
        keys = sorted(c["canonical"] for c in canon)
        self.assertEqual(keys, ["garmin:9002", "strava:101", "strava:104", "strava:106", "strava:108"])
        first = next(c for c in canon if c["canonical"] == "strava:101")
        self.assertEqual(first["linked_strava_ids"], ["102"])
        self.assertEqual(next(c for c in canon if c["canonical"] == "strava:104")["distance_m_kept"], 10030)

    def test_manifest_total_equals_canonical_total(self):
        canon = self.manifest()
        rows = list(csv.DictReader(open(self.ws / H.DEFAULT_DIR / "out/manifest.csv", encoding="utf-8")))
        self.assertAlmostEqual(sum(float(r["distance_m_retenue"]) for r in rows),
                               sum(c["distance_m_kept"] for c in canon), places=1)
        statuses = {r["strava_id"] or r["garmin_id"]: r["statut"] for r in rows}
        self.assertEqual(statuses["102"], "doublon")
        self.assertEqual(statuses["103"], "exclue")
        self.assertEqual(statuses["105"], "exclue")
        self.assertEqual(statuses["9003"], "quarantaine")
        self.assertEqual(statuses["107"], "déclarée")
        self.assertEqual(statuses["108"], "déclarée_confirmée")

    def test_travel_timezone_from_gps(self):
        canon = self.manifest()
        self.assertEqual(next(c for c in canon if c["canonical"] == "strava:106")["tz"], "Pacific/Pitcairn")

    def test_unconfirmed_gear_is_never_assigned(self):
        self.manifest()
        H.main(["apply", "--workspace", str(self.ws)])
        text = next(p for p in (self.ws / "activities").glob("*.md") if "101" in p.read_text()).read_text()
        self.assertNotIn('"gear_id"', text)
        self.assertIn("non confirmée", text)

    def test_per_session_override_assigns_declared_gear(self):
        canon = self.manifest()
        todo, _ = H.plan(self.ws, canon, {}, {}, {"garmin:9002": {"gear_id": "paire-b", "reason": "déclarée"}})
        text = next(t for n, t in todo if n.startswith("2026-10-01"))
        self.assertIn('"gear_id": "paire-b"', text)

    def test_declared_entry_has_no_invented_measure(self):
        canon = self.manifest()
        text = next(t for n, t in H.plan(self.ws, canon, {}, {})[0] if "108" in t)
        self.assertNotIn("elevation_gain_m", text)
        self.assertNotIn("calories_kcal", text)

    def test_apply_is_idempotent_and_conforms(self):
        self.manifest()
        H.main(["apply", "--workspace", str(self.ws)])
        first = sorted(p.name for p in (self.ws / "activities").glob("*.md"))
        self.assertEqual(len(first), 5)
        H.main(["apply", "--workspace", str(self.ws)])
        self.assertEqual(sorted(p.name for p in (self.ws / "activities").glob("*.md")), first)
        r = subprocess.run([sys.executable, str(REPO / "scripts/arc_index.py"), "--validate",
                            *[str(self.ws / "activities" / n) for n in first]], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stdout)

    def test_session_already_synced_or_linked_is_skipped(self):
        canon = self.manifest()
        (self.ws / "activities/2026-10-01_running.md").write_text(
            '# x\n\n```arc\n{"arc": 1, "kind": "activity", "date": "2026-10-01", "sport": "running", '
            '"duration_s": 2955, "garmin_activity_id": 9002}\n```\n')
        (self.ws / "activities/2026-09-23_running.md").write_text(
            '# x\n\n```arc\n{"arc": 1, "kind": "activity", "date": "2026-09-23", "sport": "running", '
            '"duration_s": 2400, "strava_activity_id": "s102"}\n```\n')  # le doublon écarté, déjà importé ailleurs
        todo, skipped = H.plan(self.ws, canon, {}, {})
        self.assertEqual(sorted(skipped), ["garmin:9002", "strava:101"])
        self.assertEqual(len(todo), 3)

    def test_quarantine_command_protects_sync(self):
        self.manifest()
        H.main(["quarantine", "--workspace", str(self.ws)])
        self.assertIn("garmin:9003", Q.load(self.ws))
        H.main(["quarantine", "--workspace", str(self.ws)])  # relancé : rien de plus
        self.assertEqual(len(Q.load(self.ws)), 1)

    def test_quarantine_command_keeps_ignored_status(self):
        D = dict(DECISIONS, garmin_quarantine={"9003": {"reason": "écartée", "status": "ignored"}})
        (self.ws / H.DEFAULT_DIR / "decisions.json").write_text(json.dumps(D), encoding="utf-8")
        H.main(["quarantine", "--workspace", str(self.ws)])
        self.assertEqual(Q.load(self.ws)["garmin:9003"]["status"], "ignored")


if __name__ == "__main__":
    unittest.main()

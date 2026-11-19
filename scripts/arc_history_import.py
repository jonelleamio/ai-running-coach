#!/usr/bin/env python3
"""Reconstruction d'un historique de course depuis l'export officiel Strava, sans double comptage.

Un export Strava (`activities.csv` + fichiers FIT/TCX/GPX d'origine) mélange les enregistrements de
plusieurs appareils et applications : la même sortie peut y figurer deux fois (montre + application
téléphone), des saisies manuelles s'y glissent, une trace peut contenir un saut GPS. Ce module en
tire UNE séance canonique par sortie réelle, avec sa provenance, puis l'importe au contrat dans
`activities/` — en simulation tant que `--apply` n'est pas donné.

Rien n'est jamais modifié dans l'export ni chez la source. Toutes les décisions propres à un athlète
(saisies à exclure, corrections GPS, quarantaine Garmin, matériel confirmé) vivent dans un fichier
de données du workspace, `imports/strava/decisions.json` (gitignoré), jamais dans ce code.

    python3 scripts/arc_history_import.py manifest --export export_<id>/ [--garmin imports/strava/garmin_connect.json]
    python3 scripts/arc_history_import.py plan                # simulation : ce qui serait écrit
    python3 scripts/arc_history_import.py apply               # écrit, jamais par-dessus un fichier
    python3 scripts/arc_history_import.py quarantine          # reporte la quarantaine Garmin dans activities/quarantine.json

`fitparse` (pour reconnaître l'appareil d'un FIT) est pris dans l'environnement garmin-mcp :
`~/.local/share/uv/tools/garmin-mcp/bin/python3 scripts/arc_history_import.py manifest …`.
Sans lui, un FIT est classé `fit_unknown` (le manifeste le dit, rien n'est deviné).

Sorties de `manifest` (dans `imports/strava/out/`, données personnelles) :
  manifest.csv     une ligne par activité source (course Strava + course Garmin) : statut, raison
  duplicates.csv   doublons détectés par chevauchement, séance gardée et séance écartée
  id_map.csv       une ligne par séance canonique : ids Strava / Garmin / Samsung liés
  canonical.json   séances canoniques, entrée de `plan` et `apply`

Règles (`ASSUMPTIONS`) : un doublon est un chevauchement temporel de plus de la moitié de la plus
courte des deux séances ; la séance gardée suit `source_priority` ; une séance de moins de
`fragment_max_m` est un fragment ; une séance identifiée dans Garmin Connect prend
`garmin_activity_id`, les autres `strava_activity_id` (une seule clé par fichier, contrat) ; une
séance est sautée à l'import si un fichier porte déjà sa clé ou l'un de ses ids liés ; aucune
chaussure n'est attribuée sans confirmation (`gear[…].confirmed_from`).
"""
from __future__ import annotations

import argparse
import csv
import datetime as dt
import gzip
import io
import json
import math
import re
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent))
import arc_quarantine as Q  # noqa: E402
from coach_setup import workspace_root  # noqa: E402

ASSUMPTIONS = {
    "duplicate": "chevauchement > duplicate_overlap_ratio × durée de la plus courte ; séance gardée selon source_priority",
    "fragment": "distance < fragment_max_m : démarrage involontaire, exclu",
    "identity": "garmin_activity_id si la séance existe dans Garmin Connect, sinon strava_activity_id ; ids liés sous le bloc",
    "timezone": "fuseau du lieu de la séance (premier point GPS) ; Europe/Paris par défaut",
    "gear": "matériel Strava recopié seulement entre confirmed_from et confirmed_until ; sinon aucune chaussure",
}
DEFAULT_DIR = "imports/strava"
RUN_TYPE = "Course à pied"
MOIS = {"janv.": 1, "févr.": 2, "mars": 3, "avr.": 4, "mai": 5, "juin": 6, "juil.": 7,
        "août": 8, "sept.": 9, "oct.": 10, "nov.": 11, "déc.": 12}
# Colonnes de activities.csv (export Strava, libellés localisés et dupliqués : lus par position).
COL = dict(id=0, date=1, name=2, type=3, file=12, elapsed=15, moving=16, distance=17, gain=20,
           hr_max=30, hr_avg=31, calories=34, gear=69)
UTC = dt.timezone.utc
COUNTED = ("valide", "corrigée", "déclarée_confirmée")
CREATORS = {"Samsung Health": "samsung_health", "Amazfit Pace": "amazfit", "Huami Amazfit Pace": "amazfit"}
ARC_RE = re.compile(r"```arc\s*\n(.*?)\n```", re.S)
LINKED_RE = re.compile(r"^- (Strava|Garmin|Doublons écartés \(Strava\)) : (.+)$", re.M)


def _num(x):
    try:
        return float(x.replace(",", ".")) if x else None
    except ValueError:
        return None


def parse_strava_date(s: str) -> dt.datetime:
    """`17 nov. 2026, 11:25:12` (UTC dans l'export)."""
    d, mo, y, H, M, S = re.match(r"(\d+) (\S+) (\d{4}), (\d+):(\d+):(\d+)", s).groups()
    return dt.datetime(int(y), MOIS[mo], int(d), int(H), int(M), int(S), tzinfo=UTC)


def describe_file(export: Path, rel: str):
    """(source, samsung_tcx_id, premier point GPS) lus dans le fichier d'origine."""
    if not rel:
        return "manual", None, None
    p = export / rel
    raw = gzip.open(p).read() if p.suffix == ".gz" else p.read_bytes()
    if ".fit" in rel:
        try:
            import fitparse
        except ImportError:
            return "fit_unknown", None, None
        ff = fitparse.FitFile(io.BytesIO(raw))
        man = next((m.get_values().get("manufacturer") for m in ff.get_messages("file_id")), None)
        first = None
        for m in ff.get_messages("record"):
            v = m.get_values()
            if v.get("position_lat") is not None:
                first = (v["position_lat"] * 180 / 2**31, v["position_long"] * 180 / 2**31)
                break
        return ("garmin" if man == "garmin" else f"fit_{man}"), None, first
    t = raw.decode("utf-8", "replace")
    m = re.search(r"<Creator[^>]*>\s*<Name>([^<]+)</Name>", t) or re.search(r'creator="([^"]+)"', t)
    name = m.group(1).strip() if m else ""
    src = CREATORS.get(name) or ("strava_gpx" if name.startswith("StravaGPX") else name or "unknown")
    tcx_id = re.search(r"<Id>([^<]+)</Id>", t)
    pt = (re.search(r"<LatitudeDegrees>([-\d.]+)</LatitudeDegrees>\s*<LongitudeDegrees>([-\d.]+)", t)
          or re.search(r'lat="([-\d.]+)" lon="([-\d.]+)"', t))
    return (src, tcx_id.group(1) if tcx_id and src == "samsung_health" else None,
            (float(pt.group(1)), float(pt.group(2))) if pt else None)


def local_tz(first_point, zones) -> str:
    """Fuseau du lieu : première boîte `zones` (lon_min, lon_max, fuseau) qui contient le point."""
    if first_point:
        for lon_min, lon_max, tz in zones:
            if lon_min <= first_point[1] <= lon_max:
                return tz
    return "Europe/Paris"


def load_strava(export: Path, zones) -> list:
    with open(export / "activities.csv", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    out = []
    for x in rows[1:]:
        if x[COL["type"]] != RUN_TYPE:
            continue
        src, tcx_id, first = describe_file(export, x[COL["file"]])
        out.append(dict(origin="strava", strava_id=x[COL["id"]], garmin_id=None, name=x[COL["name"]],
                        start=parse_strava_date(x[COL["date"]]), tz=local_tz(first, zones),
                        elapsed_s=_num(x[COL["elapsed"]]), moving_s=_num(x[COL["moving"]]),
                        distance_m=_num(x[COL["distance"]]), gain_m=_num(x[COL["gain"]]),
                        hr_avg=_num(x[COL["hr_avg"]]), hr_max=_num(x[COL["hr_max"]]),
                        calories=_num(x[COL["calories"]]), gear_strava=(x[COL["gear"]] or "").replace(".0", ""),
                        source=src, samsung_tcx_id=tcx_id, trail="trail" in x[COL["name"]].lower()))
    return out


def load_garmin(path: Path) -> list:
    """Instantané Garmin Connect (liste `get_activities_by_date` recopiée, fuseau local par entrée)."""
    if not path.is_file():
        return []
    out = []
    for g in json.loads(path.read_text(encoding="utf-8")):
        if g.get("type") != "running":
            continue
        start = dt.datetime.fromisoformat(g["start"]).replace(tzinfo=ZoneInfo(g.get("tz", "Europe/Paris")))
        out.append(dict(origin="garmin", strava_id=None, garmin_id=str(g["id"]), name=g.get("name", ""),
                        start=start.astimezone(UTC), tz=g.get("tz", "Europe/Paris"), elapsed_s=g["t"], moving_s=None,
                        distance_m=g["d"], gain_m=None, hr_avg=g.get("hr"), hr_max=g.get("mx"), calories=None,
                        gear_strava="", source="garmin", samsung_tcx_id=None, trail=False))
    return out


def _end(a):
    return a["start"] + dt.timedelta(seconds=a["elapsed_s"] or 0)


def _overlap_s(a, b):
    return (min(_end(a), _end(b)) - max(a["start"], b["start"])).total_seconds()


def reconcile(strava: list, garmin: list, D: dict):
    """Statut de chaque activité source + séances canoniques + doublons. Pur, sans E/S."""
    prio = {s: i for i, s in enumerate(D["source_priority"])}
    for a in strava + garmin:
        a.update(status="valide", reason="", links=[], canonical="")
        a["distance_m_kept"] = a["distance_m"]
    for g in garmin:
        gid = g["garmin_id"]
        for table, status in (("garmin_quarantine", "quarantaine"), ("garmin_fragments", "exclue"),
                              ("garmin_mixed_provisional", "mixte_provisoire")):
            if gid in D.get(table, {}):
                entry = D[table][gid]
                g["status"], g["reason"] = status, entry["reason"] if isinstance(entry, dict) else entry
                break
    for s in strava:
        if s["source"] != "garmin":
            continue
        cands = [g for g in garmin if g["status"] == "valide"
                 and abs((g["start"] - s["start"]).total_seconds()) <= 120
                 and abs(g["distance_m"] - s["distance_m"]) <= 0.03 * max(g["distance_m"], 1)]
        if len(cands) == 1:
            s["garmin_id"] = cands[0]["garmin_id"]
            cands[0]["status"], cands[0]["reason"] = "lien", f"même enregistrement que Strava {s['strava_id']}"
            cands[0]["canonical"] = f"garmin:{s['garmin_id']}"
    for g in garmin:
        if g["status"] == "valide":
            if g["garmin_id"] in D.get("garmin_only_kept", {}):
                g["reason"] = D["garmin_only_kept"][g["garmin_id"]]
            else:
                g["status"], g["reason"] = "à_examiner", "séance Garmin sans équivalent Strava, absente des décisions"
    for s in strava:
        sid = s["strava_id"]
        if sid in D.get("gps_corrections", {}):
            s["status"], s["reason"] = "corrigée", D["gps_corrections"][sid]["reason"]
            s["distance_m_kept"] = D["gps_corrections"][sid]["distance_m"]
        elif sid in D.get("manual_entries", {}):
            s["status"], s["reason"] = "exclue", D["manual_entries"][sid]
        elif sid in D.get("declared_entries", {}):
            # Saisie sans fichier : hors volume tant que l'athlète ne l'a pas confirmée
            # (`{"reason": …, "confirmed": true}`), comptée ensuite comme séance déclarée.
            entry = D["declared_entries"][sid]
            confirmed = isinstance(entry, dict) and entry.get("confirmed")
            s["status"] = "déclarée_confirmée" if confirmed else "déclarée"
            s["reason"] = entry["reason"] if isinstance(entry, dict) else entry
        elif (s["distance_m"] or 0) < D["fragment_max_m"]:
            s["status"], s["reason"] = "exclue", f"fragment < {D['fragment_max_m']:g} m (démarrage involontaire ou arrêt immédiat)"
    pool = sorted([a for a in strava if a["status"] in COUNTED]
                  + [g for g in garmin if g["status"] == "valide"], key=lambda a: a["start"])
    dups = []
    for i, a in enumerate(pool):
        for b in pool[i + 1:]:
            if "doublon" in (a["status"], b["status"]):
                continue
            ov = _overlap_s(a, b)
            if ov > D["duplicate_overlap_ratio"] * min(a["elapsed_s"], b["elapsed_s"]):
                keep, drop = sorted((a, b), key=lambda x: prio.get(x["source"], len(prio)))
                drop["status"] = "doublon"
                drop["reason"] = (f"même sortie que {keep['strava_id'] or keep['garmin_id']} ({keep['source']}), "
                                  f"chevauchement {ov/60:.0f} min")
                keep["links"].append(drop)
                dups.append((keep, drop, ov))
    canon = [a for a in pool if a["status"] != "doublon"]
    for a in canon:
        a["canonical"] = f"garmin:{a['garmin_id']}" if a["garmin_id"] else f"strava:{a['strava_id']}"
    return canon, dups


def _iso(v):
    return v.isoformat() if isinstance(v, dt.datetime) else v


def write_manifest(out: Path, strava, garmin, canon, dups) -> dict:
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "manifest.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["origine", "strava_id", "garmin_id", "samsung_tcx_id", "source", "debut_local", "fuseau",
                    "distance_m_brute", "distance_m_retenue", "duree_s", "statut", "cle_canonique", "raison"])
        for x in sorted(strava + garmin, key=lambda x: x["start"]):
            counted = x["status"] in COUNTED and x["canonical"]
            w.writerow([x["origin"], x["strava_id"] or "", x["garmin_id"] or "", x["samsung_tcx_id"] or "", x["source"],
                        x["start"].astimezone(ZoneInfo(x["tz"])).isoformat(), x["tz"], round(x["distance_m"] or 0, 1),
                        round(x["distance_m_kept"], 1) if counted else 0, round(x["elapsed_s"] or 0),
                        x["status"], x["canonical"], x["reason"]])
    with open(out / "duplicates.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["gardee_id", "gardee_source", "gardee_debut_local", "gardee_m", "gardee_s",
                    "ecartee_id", "ecartee_source", "ecartee_debut_local", "ecartee_m", "ecartee_s", "chevauchement_s"])
        for k, d, ov in dups:
            w.writerow([k["strava_id"] or k["garmin_id"], k["source"], k["start"].astimezone(ZoneInfo(k["tz"])).isoformat(),
                        k["distance_m"], k["elapsed_s"], d["strava_id"] or d["garmin_id"], d["source"],
                        d["start"].astimezone(ZoneInfo(d["tz"])).isoformat(), d["distance_m"], d["elapsed_s"], round(ov)])
    with open(out / "id_map.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["cle_canonique", "strava_id", "garmin_id", "samsung_tcx_id", "strava_ids_doublons", "samsung_tcx_ids_doublons"])
        for c in canon:
            w.writerow([c["canonical"], c["strava_id"] or "", c["garmin_id"] or "", c["samsung_tcx_id"] or "",
                        ";".join(l["strava_id"] for l in c["links"] if l["strava_id"]),
                        ";".join(l["samsung_tcx_id"] for l in c["links"] if l["samsung_tcx_id"])])
    rows = []
    for c in canon:
        row = {k: _iso(v) for k, v in c.items() if k != "links"}
        row["linked_strava_ids"] = [l["strava_id"] for l in c["links"] if l["strava_id"]]
        row["linked_samsung_tcx_ids"] = [l["samsung_tcx_id"] for l in c["links"] if l["samsung_tcx_id"]]
        row["linked_hr"] = next(({"strava_id": l["strava_id"], "hr_avg": l["hr_avg"], "hr_max": l["hr_max"]}
                                 for l in c["links"] if l["hr_avg"]), None)
        rows.append(row)
    (out / "canonical.json").write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    with open(out / "manifest.csv", encoding="utf-8") as f:
        kept = [float(r[8]) for r in list(csv.reader(f))[1:]]
    return {"strava_runs": len(strava), "garmin_runs": len(garmin), "canonical": len(canon), "duplicates": len(dups),
            "kept_m": round(sum(kept), 1), "to_review": [g["garmin_id"] for g in garmin if g["status"] == "à_examiner"]}


# ---------------------------------------------------------------------------
# Import au contrat
# ---------------------------------------------------------------------------


def existing_identities(workspace: Path):
    """Identités déjà présentes dans activities/ : clé du bloc ET ids liés listés sous le bloc."""
    seen, names = set(), set()
    adir = workspace / "activities"
    for p in sorted(adir.glob("*.md")) if adir.is_dir() else []:
        names.add(p.name)
        text = p.read_text(encoding="utf-8", errors="replace")
        m = ARC_RE.search(text)
        blk = {}
        if m:
            try:
                blk = json.loads(m.group(1))
            except json.JSONDecodeError:
                pass
        for field, source in Q.BLOCK_KEYS.items():
            if blk.get(field) not in (None, ""):
                seen.add(Q.key(source, blk[field]))
        for label, value in LINKED_RE.findall(text):
            source = "garmin" if label == "Garmin" else "strava"
            seen |= {Q.key(source, v.strip()) for v in value.split(",") if v.strip().isdigit()}
    return seen, names


def identities(c: dict) -> set:
    ids = {Q.key("strava", c["strava_id"])} if c.get("strava_id") else set()
    if c.get("garmin_id"):
        ids.add(Q.key("garmin", c["garmin_id"]))
    return ids | {Q.key("strava", s) for s in c.get("linked_strava_ids", [])}


def gear_for(c: dict, day: str, gear_rules: dict, overrides: dict = None):
    """Chaussure confirmée de la séance : déclaration de l'athlète pour CETTE séance (`gear_overrides`,
    clé canonique), sinon matériel Strava dans sa période confirmée, sinon aucune."""
    if overrides and c["canonical"] in overrides:
        return overrides[c["canonical"]]["gear_id"]
    rule = gear_rules.get(c.get("gear_strava") or "")
    if not rule or not rule.get("confirmed_from"):
        return None
    if day < rule["confirmed_from"] or (rule.get("confirmed_until") and day > rule["confirmed_until"]):
        return None
    return rule["gear_id"]


def render(c: dict, gear_rules: dict, overrides: dict = None):
    start = dt.datetime.fromisoformat(c["start"]).astimezone(ZoneInfo(c["tz"]))
    day = start.date().isoformat()
    sport = "trail" if c.get("trail") else "running"
    blk = {"arc": 1, "kind": "activity", "date": day, "sport": sport, "duration_s": round(c["elapsed_s"])}
    if c["canonical"].startswith("garmin:"):
        blk["garmin_activity_id"] = int(c["garmin_id"])
    else:
        blk["strava_activity_id"] = f"s{c['strava_id']}"
    if c.get("name"):
        blk["name"] = c["name"]
    blk["start_time"] = start.isoformat()
    blk["distance_m"] = round(c["distance_m_kept"], 1)
    if c.get("moving_s") and c["moving_s"] <= c["elapsed_s"]:
        blk["moving_duration_s"] = round(c["moving_s"])
    # Une saisie manuelle n'a rien mesuré : Strava y met D+ 0 et une estimation de calories, jamais
    # recopiées (contrat : une mesure absente est absente). Un D+ exactement nul vient d'un
    # enregistrement sans altitude, pas d'un parcours plat.
    measured = c["source"] != "manual"
    if measured and c.get("gain_m"):
        blk["elevation_gain_m"] = round(c["gain_m"], 1)
    if c.get("hr_avg"):
        blk["avg_hr_bpm"] = round(c["hr_avg"])
    if c.get("hr_max"):
        blk["max_hr_bpm"] = round(c["hr_max"])
    if measured and c.get("calories"):
        blk["calories_kcal"] = round(c["calories"])
    gear = gear_for(c, day, gear_rules, overrides)
    if gear:
        blk["gear_id"] = gear
    if "avg_hr_bpm" not in blk:
        twin = c.get("linked_hr")
        blk["missing_reason"] = {"avg_hr_bpm": (f"FC seulement dans le doublon écarté Strava {twin['strava_id']}" if twin
                                                else "saisie manuelle sans fichier" if c["source"] == "manual"
                                                else "aucune FC dans l'enregistrement source")}
    lines = [f"# Séance du {day} — {c.get('name') or sport}", "", "```arc", json.dumps(blk, ensure_ascii=False), "```", "",
             "Importée de l'historique réconcilié (`scripts/arc_history_import.py`).", "",
             f"- Source de l'enregistrement : {c['source']}",
             f"- Strava : {c.get('strava_id') or '—'}",
             f"- Garmin : {c.get('garmin_id') or '—'}"]
    if c.get("samsung_tcx_id"):
        lines.append(f"- Samsung Health (TCX Id) : {c['samsung_tcx_id']}")
    if c.get("linked_strava_ids"):
        lines.append(f"- Doublons écartés (Strava) : {', '.join(c['linked_strava_ids'])}")
    if c.get("status") == "déclarée_confirmée":
        lines.append(f"- Séance déclarée, confirmée par l'athlète (aucun fichier source) : {c['reason']}")
    if c.get("status") == "corrigée":
        lines.append(f"- Distance corrigée : {c['reason']}")
    if gear and overrides and c["canonical"] in overrides:
        lines.append(f"- Chaussures : {overrides[c['canonical']]['reason']}")
    elif c.get("gear_strava") and not gear:
        lines.append(f"- Matériel Strava {c['gear_strava']} non repris : attribution non confirmée")
    return day, sport, "\n".join(lines) + "\n"


def plan(workspace: Path, canonical: list, gear_rules: dict, quarantine: dict, overrides: dict = None):
    seen, names = existing_identities(workspace)
    todo, skipped = [], []
    for c in canonical:
        ids = identities(c)
        if ids & seen or any(i in quarantine for i in ids):
            skipped.append(c["canonical"])
            continue
        day, sport, text = render(c, gear_rules, overrides)
        n, name = 1, f"{day}_{sport}.md"
        while name in names:
            n += 1
            name = f"{day}_{sport}-{n}.md"
        names.add(name)
        seen |= ids
        todo.append((name, text))
    return todo, skipped


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=("manifest", "plan", "apply", "quarantine"))
    ap.add_argument("--workspace")
    ap.add_argument("--dir", default=DEFAULT_DIR, help="dossier des décisions et sorties, relatif au workspace")
    ap.add_argument("--export", help="dossier de l'export Strava décompressé (manifest)")
    ap.add_argument("--garmin", help="instantané Garmin Connect (défaut : <dir>/garmin_connect.json)")
    args = ap.parse_args(argv)
    ws = workspace_root(args.workspace)
    base = ws / args.dir
    D = json.loads((base / "decisions.json").read_text(encoding="utf-8"))
    out = base / "out"
    if args.command == "manifest":
        if not args.export:
            ap.error("manifest : --export est obligatoire")
        zones = [tuple(z) for z in D.get("timezone_boxes", [])]
        strava = load_strava(Path(args.export), zones)
        garmin = load_garmin(Path(args.garmin) if args.garmin else base / "garmin_connect.json")
        canon, dups = reconcile(strava, garmin, D)
        print(json.dumps(write_manifest(out, strava, garmin, canon, dups), ensure_ascii=False))
        return 0
    if args.command == "quarantine":
        added = sum(Q.add(ws, "garmin", gid, entry["reason"] if isinstance(entry, dict) else entry,
                          entry.get("status", "quarantine") if isinstance(entry, dict) else "quarantine")
                    for table in ("garmin_quarantine", "garmin_mixed_provisional")
                    for gid, entry in D.get(table, {}).items())
        print(f"{added} entrée(s) ajoutée(s) à {Q.QUARANTINE_FILE}")
        return 0
    canonical = json.loads((out / "canonical.json").read_text(encoding="utf-8"))
    todo, skipped = plan(ws, canonical, D.get("gear", {}), Q.load(ws), D.get("gear_overrides", {}))
    print(f"{'écriture' if args.command == 'apply' else 'simulation'} : {len(todo)} fichier(s) à écrire, "
          f"{len(skipped)} sauté(s) (déjà présents ou en quarantaine), "
          f"{sum(c['distance_m_kept'] for c in canonical if c['canonical'] not in skipped) / 1000:.1f} km")
    if args.command == "apply":
        (ws / "activities").mkdir(exist_ok=True)
        for name, text in todo:
            with open(ws / "activities" / name, "x", encoding="utf-8") as f:  # jamais d'écrasement
                f.write(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())

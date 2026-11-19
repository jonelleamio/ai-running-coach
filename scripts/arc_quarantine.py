#!/usr/bin/env python3
"""Activités ignorées ou en quarantaine — liste persistante du workspace, stdlib seule.

Une activité source peut être fausse sans qu'on veuille la supprimer chez Garmin, Strava,
Intervals.icu ou COROS : import mal daté, doublon, trace corrompue. La consigne « ne jamais
resynchroniser telle date » ne tient pas dans la durée. Ce module la remplace par une liste
persistante, `activities/quarantine.json` (dossier gitignoré : données personnelles), appliquée
à trois endroits :

  - `scripts/arc_index.py --validate` REFUSE un fichier d'activité dont l'identifiant y figure.
    Toute synchronisation valide chaque fichier écrit : une activité en quarantaine ne passe pas,
    même réécrite par erreur, même fusionnée dans le fichier d'une autre séance du même jour ;
  - l'indexation (`index_workspace`) ne compte jamais un tel fichier (ni charge, ni kilométrage) ;
  - `python3 scripts/arc_quarantine.py check --garmin-id ID` répond AVANT toute écriture
    (code 3 = en quarantaine : ne rien écrire, ne rien fusionner).

Format :

    {"version": 1, "entries": [
      {"source": "garmin", "id": "23090975017", "status": "quarantine",
       "reason": "copie mal datée de la course du 2025-09-21", "added": "2026-11-19"}
    ]}

`source` : garmin | strava | intervals | coros ; `id` : identifiant natif SANS préfixe de projet
(`s`/`i`/`c` sont retirés à la lecture) ; `status` : `quarantine` (à revoir, conservée) ou
`ignored` (écartée pour de bon) — les deux ont le même effet, seule la lecture humaine change ;
`reason` obligatoire. Rien n'est jamais supprimé à la source.

    python3 scripts/arc_quarantine.py list [--json]
    python3 scripts/arc_quarantine.py check --garmin-id 23090975017
    python3 scripts/arc_quarantine.py add --garmin-id 23090975017 --reason "…" [--status ignored]
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import date
from pathlib import Path
from typing import Dict, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
from coach_setup import workspace_root  # noqa: E402

QUARANTINE_FILE = "activities/quarantine.json"
SOURCES = ("garmin", "strava", "intervals", "coros")
STATUSES = ("quarantine", "ignored")
# Clé du bloc `activity` → source ; préfixe de projet retiré (contrat : `s`, `i`, `c`).
BLOCK_KEYS = {"garmin_activity_id": "garmin", "strava_activity_id": "strava",
              "intervals_activity_id": "intervals", "coros_activity_id": "coros"}
PREFIX = {"strava": "s", "intervals": "i", "coros": "c"}
EXIT_QUARANTINED = 3


class QuarantineError(ValueError):
    pass


def normalize_id(source: str, value) -> str:
    text = str(value).strip()
    prefix = PREFIX.get(source)
    if prefix and text.startswith(prefix):
        text = text[len(prefix):]
    return text


def key(source: str, value) -> str:
    return f"{source}:{normalize_id(source, value)}"


def path_for(workspace: Path) -> Path:
    return Path(workspace) / QUARANTINE_FILE


def load(workspace: Path) -> Dict[str, dict]:
    """`{"garmin:123": entrée}` ; fichier absent = liste vide. Fichier illisible = erreur explicite,
    jamais une liste vide silencieuse (ce serait désactiver la protection sans le dire)."""
    p = path_for(workspace)
    if not p.is_file():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise QuarantineError(f"{QUARANTINE_FILE} illisible : {exc}")
    out = {}
    for i, e in enumerate(data.get("entries", [])):
        if e.get("source") not in SOURCES or not str(e.get("id", "")).strip():
            raise QuarantineError(f"{QUARANTINE_FILE} : entrée {i} sans source valide ({'/'.join(SOURCES)}) ni id")
        if e.get("status", "quarantine") not in STATUSES:
            raise QuarantineError(f"{QUARANTINE_FILE} : entrée {i}, statut « {e.get('status')} » inconnu")
        if not str(e.get("reason", "")).strip():
            raise QuarantineError(f"{QUARANTINE_FILE} : entrée {i} sans raison")
        out[key(e["source"], e["id"])] = e
    return out


def fingerprint(workspace: Path) -> str:
    p = path_for(workspace)
    return hashlib.sha256(p.read_bytes()).hexdigest() if p.is_file() else ""


def match_block(entries: Dict[str, dict], block: dict) -> Optional[dict]:
    """Entrée de quarantaine qui vise ce bloc `activity`, ou None."""
    for field, source in BLOCK_KEYS.items():
        if block.get(field) not in (None, ""):
            hit = entries.get(key(source, block[field]))
            if hit:
                return hit
    return None


def add(workspace: Path, source: str, ident: str, reason: str, status: str = "quarantine",
        today: Optional[str] = None) -> bool:
    """Ajoute une entrée ; rend False si elle existe déjà (jamais de doublon, jamais d'écrasement)."""
    if source not in SOURCES or status not in STATUSES or not reason.strip():
        raise QuarantineError("source, statut ou raison invalide")
    entries = load(workspace)
    k = key(source, ident)
    if k in entries:
        return False
    p = path_for(workspace)
    data = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {"version": 1, "entries": []}
    data["entries"].append({"source": source, "id": normalize_id(source, ident), "status": status,
                            "reason": reason.strip(), "added": today or date.today().isoformat()})
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
    tmp.replace(p)
    return True


def _ident(args):
    given = [(s, getattr(args, f"{s}_id")) for s in SOURCES if getattr(args, f"{s}_id")]
    if len(given) != 1:
        raise QuarantineError("un seul identifiant attendu : --garmin-id, --strava-id, --intervals-id ou --coros-id")
    return given[0]


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("command", choices=("list", "check", "add"))
    ap.add_argument("--workspace")
    ap.add_argument("--garmin-id")
    ap.add_argument("--strava-id")
    ap.add_argument("--intervals-id")
    ap.add_argument("--coros-id")
    ap.add_argument("--reason", default="")
    ap.add_argument("--status", default="quarantine", choices=STATUSES)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    try:
        ws = workspace_root(args.workspace)
        if args.command == "list":
            entries = load(ws)
            if args.json:
                print(json.dumps(list(entries.values()), ensure_ascii=False, indent=1))
            else:
                for k, e in entries.items():
                    print(f"{k}\t{e.get('status', 'quarantine')}\t{e['reason']}")
            return 0
        source, ident = _ident(args)
        if args.command == "check":
            hit = load(ws).get(key(source, ident))
            if hit:
                print(f"{source} {normalize_id(source, ident)} : {hit.get('status', 'quarantine')} — {hit['reason']}. Ne rien écrire.")
                return EXIT_QUARANTINED
            print(f"{source} {normalize_id(source, ident)} : ok")
            return 0
        added = add(ws, source, ident, args.reason, args.status)
        print("ajoutée" if added else "déjà présente")
        return 0
    except QuarantineError as exc:
        print(f"erreur : {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

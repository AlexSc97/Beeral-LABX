#!/usr/bin/env python3
"""retention-auditor: ingesta de metricas propias (puro Python, cero LLM, cero red).

Lee un .json (objeto o lista) o un .csv conforme a schemas/own_video_metric.json, valida TODOS
los registros de forma atomica ANTES de tocar SQLite y, si todos pasan, los inserta de forma
idempotente por (platform, own_video_id, captured_at). Despues genera runs/<run_id>/audit.json
con un resumen determinista (totales por verdict y agregados por niche/hook) e imprime una tabla.

Uso:
    .venv/bin/python scripts/ingest_own_metrics.py --input datos.json
    .venv/bin/python scripts/ingest_own_metrics.py --input datos.csv --dry-run
"""
from __future__ import annotations

import argparse
import csv
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402
import schema_utils  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = PROJECT_ROOT / "schemas" / "own_video_metric.json"
SOURCE = "retention-auditor/1.0"

VERDICTS = ("pendiente", "confirmada", "refutada", "inconclusa")

# Columnas y su tipo de casteo para la via CSV.
STRING_FIELDS = ("schema_version", "captured_at", "source", "own_video_id", "platform",
                 "published_at", "niche_tag", "hook_variant", "hypothesis_tested", "verdict")
INT_NULLABLE_FIELDS = ("views_24h", "views_72h")
FLOAT_NULLABLE_FIELDS = ("viewed_vs_swiped_pct", "apv_pct", "avg_view_duration_sec")
FLOAT_REQUIRED_FIELDS = ("duration_sec",)


class SchemaValidationError(Exception):
    """Uno o mas registros no cumplen schemas/own_video_metric.json."""


class ParseError(Exception):
    """El archivo de entrada no se pudo parsear."""


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------------------- carga
def _empty_to_none(v):
    v = None if v is None else str(v).strip()
    return None if v == "" else v


def parse_ref_ids(v) -> list[str]:
    v = (v or "").strip()
    if not v:
        return []
    if v.startswith("["):
        try:
            data = json.loads(v)
        except json.JSONDecodeError as e:
            raise ParseError(f"reference_video_ids no es JSON valido: {v!r}") from e
        if not isinstance(data, list):
            raise ParseError(f"reference_video_ids JSON no es una lista: {v!r}")
        return [str(x) for x in data]
    return [x.strip() for x in v.split(";") if x.strip()]


def parse_csv_record(row: dict) -> dict:
    rec = {k: row.get(k, "") for k in STRING_FIELDS}
    for k in INT_NULLABLE_FIELDS:
        v = _empty_to_none(row.get(k))
        try:
            rec[k] = None if v is None else int(v)
        except ValueError as e:
            raise ParseError(f"campo {k!r} no es entero: {row.get(k)!r}") from e
    for k in (*FLOAT_NULLABLE_FIELDS, *FLOAT_REQUIRED_FIELDS):
        v = _empty_to_none(row.get(k))
        try:
            rec[k] = None if v is None else float(v)
        except ValueError as e:
            raise ParseError(f"campo {k!r} no es numerico: {row.get(k)!r}") from e
    rec["reference_video_ids"] = parse_ref_ids(row.get("reference_video_ids", ""))
    return rec


def load_csv(path: Path) -> list[dict]:
    with path.open(newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames:
            raise ParseError(f"CSV sin cabecera: {path}")
        return [parse_csv_record(row) for row in reader]


def load_json(path: Path) -> list[dict]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ParseError(f"JSON malformado en {path}: {e}") from e
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        return [data]
    raise ParseError("el JSON debe ser un objeto o una lista de objetos")


def load_records(input_path: str) -> list[dict]:
    path = Path(input_path)
    if not path.is_file():
        raise ParseError(f"archivo de entrada no encontrado: {input_path}")
    suffix = path.suffix.lower()
    if suffix == ".csv":
        return load_csv(path)
    if suffix == ".json":
        return load_json(path)
    raise ParseError(f"formato no soportado (use .json o .csv): {input_path}")


# ----------------------------------------------------------------------------- validacion
def load_validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=schema_utils.make_format_checker())


def validate_all(validator, records: list[dict]) -> None:
    """Valida TODOS los registros; lanza SchemaValidationError con el primer fallo."""
    for idx, rec in enumerate(records):
        errors = sorted(validator.iter_errors(rec), key=lambda e: list(e.path))
        if errors:
            detail = "; ".join(f"{'/'.join(map(str, e.path)) or '<raiz>'}: {e.message}"
                               for e in errors[:5])
            vid = rec.get("own_video_id")
            raise SchemaValidationError(f"registro #{idx + 1} (own_video_id={vid!r}): {detail}")


# ----------------------------------------------------------------------------- agregados
def median(values: list) -> float | None:
    s = sorted(values)
    n = len(s)
    if n == 0:
        return None
    if n % 2 == 1:
        return float(s[n // 2])
    return (s[n // 2 - 1] + s[n // 2]) / 2.0


def read_latest(conn) -> dict:
    rows = conn.execute("SELECT * FROM own_video_metrics ORDER BY captured_at DESC, id DESC").fetchall()
    latest: dict = {}
    for r in rows:
        d = dict(r)
        key = (d["platform"], d["own_video_id"])
        if key not in latest:
            latest[key] = d
    return latest


def build_audit(latest: dict) -> dict:
    totals = {v: 0 for v in VERDICTS}
    for d in latest.values():
        totals[d["verdict"]] += 1

    groups: dict[tuple, list[dict]] = {}
    for d in latest.values():
        groups.setdefault((d["niche_tag"], d["hook_variant"]), []).append(d)

    aggregates = []
    for (niche, hook), vids in sorted(groups.items()):
        def med(field):
            vals = [d[field] for d in vids if d[field] is not None]
            return median(vals)
        aggregates.append({
            "niche_tag": niche,
            "hook_variant": hook,
            "video_count": len(vids),
            "sample_sufficient": len(vids) >= 3,
            "median_viewed_vs_swiped_pct": med("viewed_vs_swiped_pct"),
            "median_apv_pct": med("apv_pct"),
            "median_views_24h": med("views_24h"),
        })
    return {"totals_by_verdict": totals, "aggregates": aggregates}


def print_table(audit: dict) -> None:
    print("\nTotales por verdict:")
    for v in VERDICTS:
        print(f"  {v:<12} {audit['totals_by_verdict'][v]}")
    print("\nAgregados por (niche_tag, hook_variant):")
    print(f"{'niche':<16} {'hook_variant':<22} {'n':>3} {'sufic.':>6} "
          f"{'med_vswiped':>12} {'med_apv':>9} {'med_views24h':>13}")
    for a in audit["aggregates"]:
        def fmt(x):
            return "None" if x is None else f"{x:.2f}"
        print(f"{a['niche_tag']:<16} {a['hook_variant']:<22} {a['video_count']:>3} "
              f"{str(a['sample_sufficient']):>6} {fmt(a['median_viewed_vs_swiped_pct']):>12} "
              f"{fmt(a['median_apv_pct']):>9} {fmt(a['median_views_24h']):>13}")


# ----------------------------------------------------------------------------- orquestacion
def run(args, *, now_fn=lambda: datetime.now(timezone.utc), root: Path = PROJECT_ROOT,
        db_path: Path | None = None) -> int:
    records = load_records(args.input)
    if not records:
        print("ERROR: no hay registros en la entrada", file=sys.stderr)
        return 2

    # atomicidad: validar TODO antes de tocar SQLite
    validator = load_validator()
    try:
        validate_all(validator, records)
    except SchemaValidationError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2

    if args.dry_run:
        print(f"[dry-run] {len(records)} registros validos contra own_video_metric.json")
        print("[dry-run] sin insercion en SQLite ni escritura de runs/")
        return 0

    dbp = db_path or (Path(args.db) if Path(args.db).is_absolute() else root / args.db)
    conn = db.connect(dbp)
    db.init_db(conn)

    inserted = 0
    for rec in records:
        if db.insert_own_video_metric(conn, rec):
            inserted += 1

    latest = read_latest(conn)
    conn.close()

    started = now_fn()
    run_id = "audit_" + started.strftime("%Y%m%dT%H%M%SZ")
    audit = build_audit(latest)
    payload = {
        "run_id": run_id,
        "generated_at": utc_iso(started),
        "source": SOURCE,
        "records_in_input": len(records),
        "records_inserted": inserted,
        "totals_by_verdict": audit["totals_by_verdict"],
        "aggregates": audit["aggregates"],
    }

    runs_dir = root / "runs" / run_id
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / "audit.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print_table(audit)
    print(f"\n[resumen] entrada={len(records)} insertados={inserted} (idempotente)")
    print(f"[salida] runs/{run_id}/audit.json")
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ingesta de metricas propias (puro Python, cero LLM).")
    p.add_argument("--input", required=True, help="path a .json o .csv con own_video_metric")
    p.add_argument("--db", default="data/db/radar.sqlite", help="ruta a radar.sqlite")
    p.add_argument("--dry-run", action="store_true", help="valida sin insertar ni escribir runs/")
    return p.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except ParseError as e:
        print(f"ERROR de parseo: {e}", file=sys.stderr)
        return 2
    except SchemaValidationError as e:
        print(f"ERROR de validacion de esquema: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

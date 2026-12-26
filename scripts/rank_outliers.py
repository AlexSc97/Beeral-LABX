#!/usr/bin/env python3
"""outlier-ranker: ranking determinista de outliers (puro Python, cero LLM, cero red).

Lee video_snapshots de SQLite, calcula metricas por video contra la mediana de su canal,
y produce un ranking determinista validado contra schemas/outlier_opportunity.json.

Uso:
    .venv/bin/python scripts/rank_outliers.py --dry-run
    .venv/bin/python scripts/rank_outliers.py --top 15
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402
from schema_utils import make_format_checker  # noqa: E402

try:  # telemetria de fabrica (opcional): jamas debe romper el pipeline
    from factory_events import emit_event  # noqa: E402
except Exception:  # pragma: no cover
    def emit_event(*a, **k):  # type: ignore[misc]
        return None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = PROJECT_ROOT / "schemas" / "outlier_opportunity.json"
SCHEMA_VERSION = "1.0"
SOURCE = "rank_outliers/1.0"
WEIGHT_KEYS = ("outlier", "velocity", "engagement")


class ConfigError(Exception):
    """scoring.yaml invalido."""


class SchemaValidationError(Exception):
    """Un registro no cumple schemas/outlier_opportunity.json."""


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00"))


REQUIRED_KEYS = ("scoring_config_version", "min_channel_sample_size", "min_age_hours",
                 "age_buffer_hours", "min_views_for_ranking")


def validate_weights(weights: dict) -> None:
    missing = [k for k in WEIGHT_KEYS if k not in weights]
    if missing:
        raise ConfigError(f"faltan pesos en scoring.yaml: {missing}")
    for k in WEIGHT_KEYS:
        if weights[k] < 0:
            raise ConfigError(f"peso negativo no permitido: {k}={weights[k]}")
    total = sum(float(weights[k]) for k in WEIGHT_KEYS)
    if abs(total - 1.0) > 1e-6:
        raise ConfigError(f"pesos no suman 1.0 (suman {total}): {weights}")


def load_scoring_config(path: Path) -> dict:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ConfigError("scoring.yaml debe ser un mapa")
    missing = [k for k in REQUIRED_KEYS if k not in data]
    if missing:
        raise ConfigError(f"faltan claves en scoring.yaml: {missing}")
    validate_weights(data.get("weights", {}))
    return data


def load_snapshots(conn):
    """(latest, history). latest: (platform, video_id) -> ultimo snapshot.
    history: (platform, video_id) -> lista de snapshots ordenados por captured_at asc."""
    rows = conn.execute("SELECT * FROM video_snapshots ORDER BY captured_at ASC, id ASC").fetchall()
    latest: dict = {}
    history: dict = {}
    for r in rows:
        d = dict(r)
        key = (d["platform"], d["video_id"])
        latest[key] = d
        history.setdefault(key, []).append(d)
    return latest, history


def load_niche(conn) -> dict:
    return {(r["platform"], r["channel_id"]): r["niche_tag"]
            for r in conn.execute("SELECT platform, channel_id, niche_tag FROM channels")}


def median(values: list[float]) -> float:
    s = sorted(values)
    n = len(s)
    if n == 0:
        return 0.0
    if n % 2 == 1:
        return float(s[n // 2])
    return (s[n // 2 - 1] + s[n // 2]) / 2.0


def percentile_rank(values: list[float], v: float) -> float:
    """Percentil con metodo promedio para empates, escala 0..1."""
    n = len(values)
    if n == 0:
        return 0.0
    less = sum(1 for x in values if x < v)
    equal = sum(1 for x in values if x == v)
    return (less + 0.5 * equal) / n


def compute_acceleration(snaps: list[dict], published: datetime, age_buffer: float) -> float | None:
    """Aceleracion entre los dos ultimos snapshots separados >= 1h. None si hay < 2 snapshots."""
    if len(snaps) < 2:
        return None
    prev, curr = snaps[-2], snaps[-1]
    dt_hours = (parse_iso(curr["captured_at"]) - parse_iso(prev["captured_at"])).total_seconds() / 3600.0
    if dt_hours < 1.0:
        return None
    prev_age_hours = (parse_iso(prev["captured_at"]) - published).total_seconds() / 3600.0
    denom = prev_age_hours + age_buffer
    if denom <= 0:
        return None
    v_prev = prev["views"] / denom
    if v_prev <= 0:
        return None
    v_interval = max(0.0, curr["views"] - prev["views"]) / dt_hours
    return v_interval / v_prev


def compute_ranking(conn, cfg, niche: str | None = None, max_age_days: float | None = None):
    """Devuelve (ranked, excluded, total_videos). ranked: lista de dicts con rank asignado."""
    latest, history = load_snapshots(conn)
    niche_map = load_niche(conn)

    # mediana y tamano de muestra por canal, sobre TODOS los videos (antes de filtrar)
    channel_videos: dict[tuple, list[dict]] = {}
    for d in latest.values():
        channel_videos.setdefault((d["platform"], d["channel_id"]), []).append(d)
    channel_median = {k: median([v["views"] for v in vids]) for k, vids in channel_videos.items()}
    channel_sample = {k: len(vids) for k, vids in channel_videos.items()}

    min_sample = cfg["min_channel_sample_size"]
    min_age = cfg["min_age_hours"]
    age_buffer = cfg["age_buffer_hours"]
    min_views = cfg["min_views_for_ranking"]

    excluded = {"channel_sample_size": 0, "channel_median_views_zero": 0,
                "unknown_published_at": 0, "too_young": 0, "too_old": 0, "below_min_views": 0}

    eligible: list[dict] = []
    for d in latest.values():
        key = (d["platform"], d["channel_id"])
        if niche is not None and niche_map.get(key) != niche:
            continue
        if channel_sample[key] < min_sample:
            excluded["channel_sample_size"] += 1
            continue
        if channel_median[key] <= 0:
            excluded["channel_median_views_zero"] += 1
            continue
        if d["published_at_precision"] == "unknown":
            excluded["unknown_published_at"] += 1
            continue
        published = parse_iso(d["published_at"])
        captured = parse_iso(d["captured_at"])
        age_hours = (captured - published).total_seconds() / 3600.0
        if age_hours < min_age:
            excluded["too_young"] += 1
            continue
        if max_age_days is not None and age_hours / 24.0 > max_age_days:
            excluded["too_old"] += 1
            continue
        if d["views"] < min_views:
            excluded["below_min_views"] += 1
            continue

        median_views = channel_median[key]
        outlier_ratio = d["views"] / median_views
        velocity = d["views"] / (age_hours + age_buffer)
        likes, comments = d["likes"], d["comments"]
        if likes is not None and comments is not None and d["views"] > 0:
            engagement = (likes + comments) / d["views"]
        else:
            engagement = None
        acceleration = compute_acceleration(history[(d["platform"], d["video_id"])], published, age_buffer)

        eligible.append({
            "video_id": d["video_id"],
            "platform": d["platform"],
            "channel_id": d["channel_id"],
            "channel_handle": d["channel_handle"],
            "niche_tag": niche_map.get(key),
            "title": d["title"],
            "url": d["url"],
            "views": d["views"],
            "duration_sec": d["duration_sec"],
            "age_hours": age_hours,
            "channel_median_views": median_views,
            "channel_sample_size": channel_sample[key],
            "outlier_ratio": outlier_ratio,
            "velocity_per_hour": velocity,
            "engagement_rate": engagement,
            "acceleration": acceleration,
        })

    # composite score (percentiles + pesos; renormaliza si engagement es None)
    weights = cfg["weights"]
    w_o, w_v, w_e = weights["outlier"], weights["velocity"], weights["engagement"]
    outlier_vals = [e["outlier_ratio"] for e in eligible]
    velocity_vals = [e["velocity_per_hour"] for e in eligible]
    engagement_vals = [e["engagement_rate"] for e in eligible if e["engagement_rate"] is not None]
    for e in eligible:
        p_o = percentile_rank(outlier_vals, e["outlier_ratio"])
        p_v = percentile_rank(velocity_vals, e["velocity_per_hour"])
        if e["engagement_rate"] is not None:
            p_e = percentile_rank(engagement_vals, e["engagement_rate"])
            e["composite_score"] = w_o * p_o + w_v * p_v + w_e * p_e
        else:
            denom = w_o + w_v
            e["composite_score"] = (w_o * p_o + w_v * p_v) / denom if denom > 0 else 0.0

    eligible.sort(key=lambda e: (-e["composite_score"], -e["outlier_ratio"], e["video_id"]))
    for i, e in enumerate(eligible, start=1):
        e["rank"] = i

    return eligible, excluded, len(latest)


def build_schema_record(e: dict, captured_at: str, scoring_version: str) -> dict:
    return {
        "schema_version": SCHEMA_VERSION,
        "captured_at": captured_at,
        "source": SOURCE,
        "video_id": e["video_id"],
        "platform": e["platform"],
        "url": e["url"],
        "channel_sample_size": e["channel_sample_size"],
        "channel_median_views": e["channel_median_views"],
        "outlier_ratio": e["outlier_ratio"],
        "velocity_per_hour": e["velocity_per_hour"],
        "engagement_rate": e["engagement_rate"],
        "acceleration": e["acceleration"],
        "composite_score": e["composite_score"],
        "rank": e["rank"],
        "scoring_config_version": scoring_version,
    }


def load_validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=make_format_checker())


def validate_record(validator, record) -> None:
    errors = sorted(validator.iter_errors(record), key=lambda e: list(e.path))
    if errors:
        detail = "; ".join(f"{'/'.join(map(str, e.path)) or '<raiz>'}: {e.message}" for e in errors[:5])
        raise SchemaValidationError(f"video_id={record.get('video_id')!r}: {detail}")


def print_table(ranked: list[dict], top: int) -> None:
    print(f"\nTop {min(top, len(ranked))} outliers (de {len(ranked)} elegibles):")
    print(f"{'rank':>4} {'niche':<18} {'handle':<18} {'video_id':<12} {'views':>8} {'median':>9} "
          f"{'outlier':>8} {'vel/h':>8} {'eng':>8} {'age_d':>7} {'score':>6}  title")
    for e in ranked[:top]:
        eng = f"{e['engagement_rate']:.4f}" if e["engagement_rate"] is not None else "None"
        age_d = e["age_hours"] / 24.0
        title = (e["title"] or "")[:40]
        print(f"{e['rank']:>4} {(e['niche_tag'] or ''):<18} {(e['channel_handle'] or ''):<18} "
              f"{e['video_id']:<12} {e['views']:>8} {e['channel_median_views']:>9.1f} "
              f"{e['outlier_ratio']:>8.2f} {e['velocity_per_hour']:>8.2f} {eng:>8} "
              f"{age_d:>7.1f} {e['composite_score']:>6.3f}  {title}")


def run(args, *, now_fn=lambda: datetime.now(timezone.utc), root: Path = PROJECT_ROOT,
        db_path: Path | None = None) -> int:
    cfg = load_scoring_config(Path(args.config))
    started = now_fn()
    run_id = "rank_" + started.strftime("%Y%m%dT%H%M%SZ")
    captured_at = utc_iso(started)
    emit_event("vigia", "rank_outliers", "WORKING", "Ranking determinista de outliers",
               run_id=run_id, meta={"niche": args.niche})

    dbp = db_path or (Path(args.db) if Path(args.db).is_absolute() else root / args.db)
    conn = db.connect(dbp)

    ranked, excluded, total_videos = compute_ranking(conn, cfg, niche=args.niche,
                                                     max_age_days=args.max_age_days)

    if args.dry_run:
        print_table(ranked, args.top)
        print(f"\n[excluidos] total_videos={total_videos} elegibles={len(ranked)} excluidos={excluded}")
        conn.close()
        emit_event("vigia", "rank_outliers", "DONE", "dry-run: ranking calculado sin escribir",
                   run_id=run_id, meta={"dry_run": True, "eligible": len(ranked)})
        return 0

    # validacion atomica: construir y validar TODO antes de tocar SQLite o runs/
    validator = load_validator()
    records = [build_schema_record(e, captured_at, cfg["scoring_config_version"]) for e in ranked]
    for rec in records:
        validate_record(validator, rec)

    for rec in records:
        db.insert_outlier_opportunity(conn, run_id, rec)

    runs_dir = root / "runs" / run_id
    runs_dir.mkdir(parents=True, exist_ok=True)
    (runs_dir / "ranking.json").write_text(
        json.dumps({"run_id": run_id, "scoring_config_version": cfg["scoring_config_version"],
                    "ranked": records}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (runs_dir / "ranking_view.json").write_text(
        json.dumps({"run_id": run_id, "scoring_config_version": cfg["scoring_config_version"],
                    "ranked": ranked}, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    summary = {
        "run_id": run_id,
        "started_at": utc_iso(started),
        "finished_at": utc_iso(now_fn()),
        "source": SOURCE,
        "scoring_config_version": cfg["scoring_config_version"],
        "niche_filter": args.niche,
        "totals": {"total_videos": total_videos, "eligible": len(ranked), "excluded": excluded},
    }
    (runs_dir / "rank_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print_table(ranked, args.top)
    print(f"\n[resumen] total_videos={total_videos} elegibles={len(ranked)} excluidos={excluded}")
    print(f"[salidas] runs/{run_id}/ranking.json, runs/{run_id}/rank_summary.json")
    conn.close()
    emit_event("vigia", "rank_outliers", "DONE",
               f"ranking listo: {len(ranked)} elegibles de {total_videos}",
               run_id=run_id, meta={"eligible": len(ranked), "total_videos": total_videos})
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ranking determinista de outliers (puro Python, cero red).")
    p.add_argument("--db", default="data/db/radar.sqlite", help="ruta a radar.sqlite")
    p.add_argument("--config", default=str(PROJECT_ROOT / "config" / "scoring.yaml"), help="ruta a scoring.yaml")
    p.add_argument("--niche", default=None, help="filtro opcional por niche_tag")
    p.add_argument("--top", type=int, default=15, help="cuantos imprimir en la tabla (default 15)")
    p.add_argument("--max-age-days", type=float, default=None,
                   help="excluye videos con age_hours/24 > este valor (motivo 'too_old')")
    p.add_argument("--dry-run", action="store_true", help="calcula e imprime sin escribir en SQLite ni runs/")
    args = p.parse_args(argv)
    if args.top < 1:
        p.error("--top debe ser >= 1")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except ConfigError as e:
        print(f"ERROR de configuracion: {e}", file=sys.stderr)
        return 2
    except SchemaValidationError as e:
        print(f"ERROR de validacion de esquema: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
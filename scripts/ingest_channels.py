#!/usr/bin/env python3
"""channel-ingestor: snapshots de canales semilla (YouTube) con yt-dlp -> JSON crudo + SQLite.

Solo metadatos: nunca descarga video ni audio. Cada registro se valida contra
schemas/video_snapshot.json antes de guardarse; un registro invalido detiene la corrida.

Uso:
    .venv/bin/python scripts/ingest_channels.py --dry-run
    .venv/bin/python scripts/ingest_channels.py --max-videos 20 --sleep-sec 2.0
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

import yaml
from jsonschema import Draft202012Validator, FormatChecker

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = PROJECT_ROOT / "schemas" / "video_snapshot.json"
SCHEMA_VERSION = "1.0"
SUPPORTED_PLATFORMS = {"youtube"}  # v1
TABS = ("videos", "shorts", "streams")
MAX_RETRIES = 2  # reintentos tras el primer intento

log = logging.getLogger("ingest_channels")


class ConfigError(Exception):
    """channels.yaml invalido o ambiguo."""


class SchemaValidationError(Exception):
    """Un registro no cumple schemas/video_snapshot.json. Detiene la corrida."""


# ----------------------------------------------------------------------------- utilidades puras
def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def map_published(info: dict) -> tuple[str | None, str]:
    """(published_at, precision). timestamp/release_timestamp -> exact; upload_date -> date_only."""
    for key in ("timestamp", "release_timestamp"):
        ts = info.get(key)
        if ts is not None:
            return utc_iso(datetime.fromtimestamp(float(ts), tz=timezone.utc)), "exact"
    ud = info.get("upload_date")
    if ud:
        try:
            d = datetime.strptime(str(ud), "%Y%m%d")
        except ValueError:
            return None, "unknown"
        return d.strftime("%Y-%m-%dT00:00:00Z"), "date_only"
    return None, "unknown"


def normalize_channel_url(handle_or_url: str) -> str:
    """@handle o URL de canal sin pestana -> .../shorts. Respeta /videos, /shorts, /streams."""
    raw = (handle_or_url or "").strip()
    if not raw:
        raise ConfigError("handle_or_url vacio")
    if raw.startswith("@"):
        return f"https://www.youtube.com/{raw}/shorts"
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https") or parsed.netloc.lower() not in {"youtube.com", "www.youtube.com", "m.youtube.com"}:
        raise ConfigError(f"handle_or_url no reconocido (esperado @handle o URL de youtube.com): {raw!r}")
    parts = [p for p in parsed.path.split("/") if p]
    if not parts:
        raise ConfigError(f"URL sin ruta de canal: {raw!r}")
    if parts[-1] in TABS:
        return f"https://www.youtube.com/{'/'.join(parts)}"
    if parts[0].startswith("@") or parts[0] in ("channel", "c", "user"):
        return f"https://www.youtube.com/{'/'.join(parts)}/shorts"
    raise ConfigError(f"URL de youtube.com que no es un canal: {raw!r}")


def load_active_channels(config_path: Path) -> list[dict]:
    try:
        data = yaml.safe_load(Path(config_path).read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ConfigError(f"no existe {config_path}") from e
    if not isinstance(data, dict) or not isinstance(data.get("channels"), list):
        raise ConfigError("channels.yaml debe tener la clave 'channels' con una lista")
    active = []
    for i, ch in enumerate(data["channels"]):
        if not isinstance(ch, dict):
            raise ConfigError(f"channels[{i}] no es un mapa")
        missing = [k for k in ("platform", "handle_or_url", "niche_tag", "active") if k not in ch]
        if missing:
            raise ConfigError(f"channels[{i}] sin campos: {missing}")
        if not isinstance(ch["active"], bool):
            raise ConfigError(f"channels[{i}].active debe ser true/false (es {ch['active']!r})")
        if ch["active"]:
            if ch["platform"] not in SUPPORTED_PLATFORMS:
                raise ConfigError(f"channels[{i}]: plataforma {ch['platform']!r} no soportada en v1 {sorted(SUPPORTED_PLATFORMS)}")
            active.append(ch)
    return active


def make_format_checker() -> FormatChecker:
    """FormatChecker con 'date-time' y 'uri' realmente comprobados.

    jsonschema NO valida esos formatos sin paquetes extra (rfc3339-validator, rfc3986-validator):
    un 'date-time' como 2026-13-45T25:61:61Z pasaria. Se registran comprobaciones stdlib para no
    anadir dependencias fuera de las autorizadas.
    """
    fc = FormatChecker()

    @fc.checks("date-time", raises=ValueError)
    def _date_time(value):  # noqa: ANN001
        if not isinstance(value, str):
            return True  # otros tipos los rechaza 'type'
        datetime.strptime(value.replace("Z", "+0000"), "%Y-%m-%dT%H:%M:%S%z" if "." not in value
                          else "%Y-%m-%dT%H:%M:%S.%f%z")
        return True

    @fc.checks("uri", raises=ValueError)
    def _uri(value):  # noqa: ANN001
        if not isinstance(value, str):
            return True
        u = urlparse(value)
        if not u.scheme or not u.netloc or any(ch.isspace() for ch in value):
            raise ValueError(f"URI invalida: {value!r}")
        return True

    return fc


def load_validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=make_format_checker())


def build_record(info: dict, *, platform: str, captured_at: str, source: str) -> dict:
    """Mapeo directo de yt-dlp -> video_snapshot. No inventa valores: lo ausente queda None
    (y el esquema decide si es aceptable)."""
    vid = info.get("id")
    handle = info.get("uploader_id")
    if not (isinstance(handle, str) and handle.startswith("@")):
        handle = info.get("channel_handle") if isinstance(info.get("channel_handle"), str) else None
    published_at, precision = map_published(info)
    url = info.get("webpage_url") or (f"https://www.youtube.com/watch?v={vid}" if vid else None)
    return {
        "schema_version": SCHEMA_VERSION,
        "captured_at": captured_at,
        "source": source,
        "video_id": vid,
        "platform": platform,
        "channel_id": info.get("channel_id"),
        "channel_handle": handle or None,
        "title": info.get("title"),
        "url": url,
        "published_at": published_at,
        "published_at_precision": precision,
        "duration_sec": info.get("duration"),
        "views": info.get("view_count"),
        "likes": info.get("like_count"),
        "comments": info.get("comment_count"),
    }


def validate_record(validator: Draft202012Validator, record: dict) -> None:
    errors = sorted(validator.iter_errors(record), key=lambda e: list(e.path))
    if errors:
        detail = "; ".join(f"{'/'.join(map(str, e.path)) or '<raiz>'}: {e.message}" for e in errors[:5])
        raise SchemaValidationError(f"video_id={record.get('video_id')!r}: {detail}")


# ----------------------------------------------------------------------------- extraccion yt-dlp
def default_ydl_factory(opts: dict):
    import yt_dlp
    return yt_dlp.YoutubeDL(opts)


def _flatten_entries(info: dict | None) -> list[dict]:
    out = []
    for e in (info or {}).get("entries") or []:
        if not e:
            continue
        if e.get("entries"):
            out.extend(_flatten_entries(e))
        elif e.get("id"):
            out.append(e)
    return out


def list_recent_videos(ydl_factory, channel_url: str, max_videos: int) -> list[dict]:
    """Etapa 1: listado plano (sin metadatos completos)."""
    opts = {"quiet": True, "no_warnings": True, "skip_download": True,
            "extract_flat": True, "playlistend": max_videos}
    with ydl_factory(opts) as ydl:
        info = ydl.extract_info(channel_url, download=False)
    return _flatten_entries(info)[:max_videos]


def fetch_video_info(ydl_factory, video_url: str, *, sleep_sec: float, sleep_fn=time.sleep) -> dict:
    """Etapa 2: metadatos completos de un video, hasta MAX_RETRIES reintentos."""
    import yt_dlp.utils as yu
    opts = {"quiet": True, "no_warnings": True, "skip_download": True, "noplaylist": True}
    last: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            with ydl_factory(opts) as ydl:
                info = ydl.extract_info(video_url, download=False)
            if not info:
                raise yu.YoutubeDLError("extract_info devolvio vacio")
            return info
        except (yu.YoutubeDLError, OSError) as e:
            last = e
            log.warning("fallo %s (intento %d/%d): %s", video_url, attempt + 1, MAX_RETRIES + 1, e)
            if attempt < MAX_RETRIES:
                sleep_fn(sleep_sec)
    raise last  # type: ignore[misc]


# ----------------------------------------------------------------------------- persistencia
def raw_json_path(raw_root: Path, record: dict, captured_at: str) -> Path:
    """data/raw/<YYYYMMDD>/<channel_id>/<video_id>_T<HH>Z.json (hora UTC, 1:1 con captured_hour_utc)."""
    day = captured_at[:10].replace("-", "")
    hour = captured_at[11:13]
    return raw_root / day / record["channel_id"] / f"{record['video_id']}_T{hour}Z.json"


def write_raw_json(raw_root: Path, record: dict, captured_at: str) -> Path:
    path = raw_json_path(raw_root, record, captured_at)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)
    return path


def snapshot_exists_this_hour(conn, platform: str, video_id: str, captured_at: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM video_snapshots WHERE platform=? AND video_id=? AND captured_hour_utc=?",
        (platform, video_id, db.captured_hour_utc(captured_at)),
    ).fetchone()
    return row is not None


# ----------------------------------------------------------------------------- orquestacion
def run(args, *, ydl_factory=default_ydl_factory, now_fn=lambda: datetime.now(timezone.utc),
        sleep_fn=time.sleep, root: Path = PROJECT_ROOT, db_path: Path | None = None) -> int:
    import yt_dlp.version
    source = f"yt-dlp/{yt_dlp.version.__version__}"
    started = now_fn()
    run_id = "ingest_" + started.strftime("%Y%m%dT%H%M%SZ")

    channels = load_active_channels(Path(args.config))
    plan = [(c, normalize_channel_url(c["handle_or_url"])) for c in channels]

    if args.dry_run:
        print(f"[dry-run] run_id={run_id} source={source} max_videos={args.max_videos} sleep_sec={args.sleep_sec}")
        print(f"[dry-run] canales activos: {len(plan)}")
        for c, url in plan:
            print(f"  - {c['platform']} {c['handle_or_url']} (nicho={c['niche_tag']}) -> {url}")
        print("[dry-run] sin red, sin SQLite, sin archivos.")
        return 0

    runs_dir = root / "runs" / run_id
    runs_dir.mkdir(parents=True, exist_ok=True)
    (root / "logs").mkdir(parents=True, exist_ok=True)
    fh = logging.FileHandler(root / "logs" / f"{run_id}.log", encoding="utf-8")
    fmt = logging.Formatter("%(asctime)sZ %(levelname)s %(message)s")
    fmt.converter = time.gmtime  # asctime en UTC real, no hora local con 'Z' pegada
    fh.setFormatter(fmt)
    log.addHandler(fh)
    log.setLevel(logging.INFO)

    validator = load_validator()
    conn = db.connect(db_path or (root / "data" / "db" / "radar.sqlite"))
    db.init_db(conn)

    totals = {"channels": len(plan), "videos_listed": 0, "processed": 0, "inserted": 0,
              "skipped_idempotent": 0, "skipped_live_upcoming": 0, "errors": 0}
    error_details: list[dict] = []
    aborted: str | None = None

    def finish() -> int:
        summary = {"run_id": run_id, "started_at": utc_iso(started), "finished_at": utc_iso(now_fn()),
                   "source": source, "args": {"max_videos": args.max_videos, "sleep_sec": args.sleep_sec,
                                              "force": args.force},
                   "totals": totals, "aborted": aborted, "error_details": error_details}
        (runs_dir / "ingest_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        log.info("resumen: %s", json.dumps(totals))
        conn.close()
        log.removeHandler(fh); fh.close()
        if aborted:
            return 2
        return 1 if totals["errors"] else 0

    log.info("inicio %s source=%s canales=%d", run_id, source, len(plan))
    try:
        for ch, channel_url in plan:
            platform = ch["platform"]
            log.info("canal %s -> %s", ch["handle_or_url"], channel_url)
            try:
                entries = list_recent_videos(ydl_factory, channel_url, args.max_videos)
            except Exception as e:  # error de extraccion del listado
                totals["errors"] += 1
                error_details.append({"stage": "list", "channel": ch["handle_or_url"], "error": str(e)})
                log.error("listado fallido %s: %s", channel_url, e)
                continue
            totals["videos_listed"] += len(entries)
            channel_upserted = False
            for n, entry in enumerate(entries):
                vid = entry["id"]
                totals["processed"] += 1
                captured_at = utc_iso(now_fn())
                if not args.force and snapshot_exists_this_hour(conn, platform, vid, captured_at):
                    totals["skipped_idempotent"] += 1
                    log.info("omitido (ya existe snapshot de esta hora UTC): %s", vid)
                    continue
                if n > 0:
                    sleep_fn(args.sleep_sec)
                video_url = f"https://www.youtube.com/watch?v={vid}"
                try:
                    info = fetch_video_info(ydl_factory, video_url, sleep_sec=args.sleep_sec, sleep_fn=sleep_fn)
                except Exception as e:
                    totals["errors"] += 1
                    error_details.append({"stage": "video", "video_id": vid, "error": str(e)})
                    log.error("extraccion fallida %s: %s", vid, e)
                    continue
                if info.get("is_live") or info.get("live_status") in ("is_live", "is_upcoming"):
                    totals["skipped_live_upcoming"] += 1
                    log.info("omitido (directo/estreno): %s", vid)
                    continue
                record = build_record(info, platform=platform, captured_at=captured_at, source=source)
                try:
                    validate_record(validator, record)
                except SchemaValidationError as e:
                    totals["errors"] += 1
                    error_details.append({"stage": "schema", "video_id": vid, "error": str(e)})
                    aborted = f"validacion de esquema fallida: {e}"
                    log.error("DETENIDO. %s", aborted)
                    print(f"ERROR: {aborted}\nCorrida detenida; el registro NO se guardo.", file=sys.stderr)
                    return finish()
                if not channel_upserted:
                    db.upsert_channel(conn, platform=platform, channel_id=record["channel_id"],
                                      channel_handle=record["channel_handle"], niche_tag=ch["niche_tag"],
                                      source_url=channel_url, updated_at=captured_at)
                    channel_upserted = True
                raw_path = raw_json_path(root / "data" / "raw", record, captured_at)
                rel = str(raw_path.relative_to(root))
                if db.insert_snapshot(conn, record, rel):
                    write_raw_json(root / "data" / "raw", record, captured_at)
                    totals["inserted"] += 1
                    log.info("insertado %s views=%s", vid, record["views"])
                else:
                    totals["skipped_idempotent"] += 1
                    log.info("omitido por idempotencia (UNIQUE): %s", vid)
    except KeyboardInterrupt:
        aborted = "interrumpido por el operador"
    return finish()


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Ingesta de snapshots de canales semilla (yt-dlp -> JSON + SQLite).")
    p.add_argument("--config", default=str(PROJECT_ROOT / "config" / "channels.yaml"), help="ruta a channels.yaml")
    p.add_argument("--max-videos", type=int, default=20, help="videos recientes por canal (default 20)")
    p.add_argument("--sleep-sec", type=float, default=2.0, help="pausa entre videos/reintentos (default 2.0)")
    p.add_argument("--dry-run", action="store_true", help="no toca red ni SQLite; imprime el plan")
    p.add_argument("--force", action="store_true",
                   help="reconsulta videos que ya tienen snapshot en esta hora UTC (la fila no se duplica)")
    args = p.parse_args(argv)
    if args.max_videos < 1:
        p.error("--max-videos debe ser >= 1")
    if args.sleep_sec < 0:
        p.error("--sleep-sec debe ser >= 0")
    return args


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except ConfigError as e:
        print(f"ERROR de configuracion: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

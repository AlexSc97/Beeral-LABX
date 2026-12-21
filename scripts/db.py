"""Capa SQLite del radar. Solo stdlib. Sin red.

Reglas:
- video_snapshots es historial: UNIQUE(platform, video_id, captured_hour_utc) + ON CONFLICT DO NOTHING
  (no se usa "INSERT OR IGNORE": en SQLite ese modo tambien ignora en silencio las violaciones de CHECK/NOT NULL).
  Misma hora UTC => no duplica. Otra hora/dia => fila nueva, nunca se sobrescribe la anterior.
- Las fechas se guardan como texto ISO-8601 UTC (YYYY-MM-DDTHH:MM:SSZ).
"""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_DB_PATH = PROJECT_ROOT / "data" / "db" / "radar.sqlite"

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS channels (
    platform        TEXT NOT NULL CHECK (platform IN ('youtube','tiktok','instagram')),
    channel_id      TEXT NOT NULL,
    channel_handle  TEXT,
    niche_tag       TEXT,
    source_url      TEXT,
    updated_at      TEXT NOT NULL,
    PRIMARY KEY (platform, channel_id)
);

CREATE TABLE IF NOT EXISTS video_snapshots (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    platform                TEXT NOT NULL CHECK (platform IN ('youtube','tiktok','instagram')),
    video_id                TEXT NOT NULL,
    channel_id              TEXT NOT NULL,
    channel_handle          TEXT,
    title                   TEXT NOT NULL,
    url                     TEXT NOT NULL,
    published_at            TEXT,
    published_at_precision  TEXT NOT NULL CHECK (published_at_precision IN ('exact','date_only','unknown')),
    duration_sec            REAL NOT NULL CHECK (duration_sec >= 0),
    views                   INTEGER NOT NULL CHECK (views >= 0),
    likes                   INTEGER CHECK (likes IS NULL OR likes >= 0),
    comments                INTEGER CHECK (comments IS NULL OR comments >= 0),
    captured_at             TEXT NOT NULL,
    captured_hour_utc       TEXT NOT NULL,   -- 'YYYY-MM-DDTHH' derivado de captured_at
    source                  TEXT NOT NULL,
    raw_json_path           TEXT,
    CHECK ((published_at_precision = 'unknown') = (published_at IS NULL)),
    UNIQUE (platform, video_id, captured_hour_utc)
);
CREATE INDEX IF NOT EXISTS idx_snap_video_time   ON video_snapshots (platform, video_id, captured_at);
CREATE INDEX IF NOT EXISTS idx_snap_channel_time ON video_snapshots (channel_id, captured_at);

CREATE TABLE IF NOT EXISTS outlier_opportunities (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id                  TEXT NOT NULL,
    schema_version          TEXT NOT NULL,
    captured_at             TEXT NOT NULL,
    source                  TEXT NOT NULL,
    video_id                TEXT NOT NULL,
    platform                TEXT NOT NULL CHECK (platform IN ('youtube','tiktok','instagram')),
    url                     TEXT NOT NULL,
    channel_sample_size     INTEGER NOT NULL CHECK (channel_sample_size >= 1),
    channel_median_views    REAL NOT NULL CHECK (channel_median_views >= 0),
    outlier_ratio           REAL NOT NULL CHECK (outlier_ratio >= 0),
    velocity_per_hour       REAL NOT NULL CHECK (velocity_per_hour >= 0),
    engagement_rate         REAL CHECK (engagement_rate IS NULL OR engagement_rate >= 0),
    acceleration            REAL,
    composite_score         REAL NOT NULL CHECK (composite_score >= 0),
    rank                    INTEGER NOT NULL CHECK (rank >= 1),
    scoring_config_version  TEXT NOT NULL,
    UNIQUE (run_id, platform, video_id)
);
CREATE INDEX IF NOT EXISTS idx_opp_run_rank ON outlier_opportunities (run_id, rank);

CREATE TABLE IF NOT EXISTS own_video_metrics (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    schema_version          TEXT NOT NULL,
    captured_at             TEXT NOT NULL,
    source                  TEXT NOT NULL,
    own_video_id            TEXT NOT NULL,
    platform                TEXT NOT NULL CHECK (platform IN ('youtube','tiktok','instagram')),
    published_at            TEXT NOT NULL,
    duration_sec            REAL NOT NULL CHECK (duration_sec >= 0),
    niche_tag               TEXT NOT NULL,
    hook_variant            TEXT NOT NULL,
    hypothesis_tested       TEXT NOT NULL,
    reference_video_ids     TEXT NOT NULL,   -- array JSON (puede ser '[]')
    views_24h               INTEGER CHECK (views_24h IS NULL OR views_24h >= 0),
    views_72h               INTEGER CHECK (views_72h IS NULL OR views_72h >= 0),
    viewed_vs_swiped_pct    REAL CHECK (viewed_vs_swiped_pct IS NULL OR viewed_vs_swiped_pct BETWEEN 0 AND 100),
    apv_pct                 REAL CHECK (apv_pct IS NULL OR apv_pct BETWEEN 0 AND 1000),
    avg_view_duration_sec   REAL CHECK (avg_view_duration_sec IS NULL OR avg_view_duration_sec >= 0),
    verdict                 TEXT NOT NULL CHECK (verdict IN ('pendiente','confirmada','refutada','inconclusa')),
    UNIQUE (platform, own_video_id, captured_at)
);
CREATE INDEX IF NOT EXISTS idx_own_video_time ON own_video_metrics (platform, own_video_id, captured_at);
"""

SNAPSHOT_COLUMNS = (
    "platform", "video_id", "channel_id", "channel_handle", "title", "url",
    "published_at", "published_at_precision", "duration_sec", "views", "likes",
    "comments", "captured_at", "captured_hour_utc", "source", "raw_json_path",
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def captured_hour_utc(captured_at: str) -> str:
    """'2026-12-20T10:35:12Z' -> '2026-12-20T10'. Exige formato UTC con Z."""
    dt = datetime.strptime(captured_at[:19], "%Y-%m-%dT%H:%M:%S")
    if not captured_at.endswith("Z"):
        raise ValueError(f"captured_at no es UTC (falta 'Z'): {captured_at!r}")
    return dt.strftime("%Y-%m-%dT%H")


def connect(db_path: str | Path = DEFAULT_DB_PATH) -> sqlite3.Connection:
    path = Path(db_path)
    if str(path) != ":memory:":
        path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA_SQL)
    conn.commit()


def upsert_channel(conn, *, platform, channel_id, channel_handle, niche_tag, source_url, updated_at) -> None:
    conn.execute(
        """INSERT INTO channels (platform, channel_id, channel_handle, niche_tag, source_url, updated_at)
           VALUES (?,?,?,?,?,?)
           ON CONFLICT(platform, channel_id) DO UPDATE SET
             channel_handle=excluded.channel_handle, niche_tag=excluded.niche_tag,
             source_url=excluded.source_url, updated_at=excluded.updated_at""",
        (platform, channel_id, channel_handle, niche_tag, source_url, updated_at),
    )
    conn.commit()


def insert_snapshot(conn, record: dict, raw_json_path: str | None = None) -> bool:
    """ON CONFLICT DO NOTHING de un video_snapshot ya validado contra el esquema.
    Devuelve True si se insertó, False si se omitió por idempotencia (misma hora UTC)."""
    row = dict(record)
    row["captured_hour_utc"] = captured_hour_utc(row["captured_at"])
    row["raw_json_path"] = raw_json_path
    cur = conn.execute(
        f"INSERT INTO video_snapshots ({', '.join(SNAPSHOT_COLUMNS)}) "
        f"VALUES ({', '.join('?' for _ in SNAPSHOT_COLUMNS)}) "
        "ON CONFLICT (platform, video_id, captured_hour_utc) DO NOTHING",
        tuple(row[c] for c in SNAPSHOT_COLUMNS),
    )
    conn.commit()
    return cur.rowcount == 1


def insert_own_video_metric(conn, record: dict) -> bool:
    row = dict(record)
    row["reference_video_ids"] = json.dumps(row["reference_video_ids"], ensure_ascii=False)
    cols = ("schema_version", "captured_at", "source", "own_video_id", "platform", "published_at",
            "duration_sec", "niche_tag", "hook_variant", "hypothesis_tested", "reference_video_ids",
            "views_24h", "views_72h", "viewed_vs_swiped_pct", "apv_pct", "avg_view_duration_sec", "verdict")
    cur = conn.execute(
        f"INSERT INTO own_video_metrics ({', '.join(cols)}) VALUES ({', '.join('?' for _ in cols)}) "
        "ON CONFLICT (platform, own_video_id, captured_at) DO NOTHING",
        tuple(row[c] for c in cols),
    )
    conn.commit()
    return cur.rowcount == 1


def insert_outlier_opportunity(conn, run_id: str, record: dict) -> bool:
    cols = ("schema_version", "captured_at", "source", "video_id", "platform", "url", "channel_sample_size",
            "channel_median_views", "outlier_ratio", "velocity_per_hour", "engagement_rate", "acceleration",
            "composite_score", "rank", "scoring_config_version")
    cur = conn.execute(
        f"INSERT INTO outlier_opportunities (run_id, {', '.join(cols)}) "
        f"VALUES (?, {', '.join('?' for _ in cols)}) "
        "ON CONFLICT (run_id, platform, video_id) DO NOTHING",
        (run_id, *(record[c] for c in cols)),
    )
    conn.commit()
    return cur.rowcount == 1

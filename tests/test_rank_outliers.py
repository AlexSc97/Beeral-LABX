"""Tests de scripts/rank_outliers.py con datos sinteticos. Cero red, SQLite en tmp_path."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import db
import rank_outliers as ro

T0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def snap(video_id, channel_id, handle, views, published_at, captured_at,
         likes=0, comments=0, precision="exact", title="t"):
    return {
        "platform": "youtube", "video_id": video_id, "channel_id": channel_id,
        "channel_handle": handle, "title": title,
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "published_at": published_at, "published_at_precision": precision,
        "duration_sec": 30, "views": views, "likes": likes, "comments": comments,
        "captured_at": captured_at, "source": "yt-dlp/test",
    }


def seed(conn, records):
    for r in records:
        db.insert_snapshot(conn, r)


def make_conn(tmp_path):
    conn = db.connect(tmp_path / "radar.sqlite")
    db.init_db(conn)
    return conn


def base_cfg(**over):
    cfg = {
        "scoring_config_version": "1.1.0",
        "weights": {"outlier": 0.45, "velocity": 0.35, "engagement": 0.20},
        "min_age_hours": 0,
        "age_buffer_hours": 2,
        "min_views_for_ranking": 0,
        "min_channel_sample_size": 1,
    }
    cfg.update(over)
    return cfg


# 1) orden: canal pequeno con 10x outlier vence a canal grande con 1.1x -------------------------
def test_1_orden_outlier_10x_vence_1_1x(tmp_path):
    conn = make_conn(tmp_path)
    cfg = base_cfg(min_channel_sample_size=3)
    pub = iso(T0 - timedelta(hours=24))
    cap = iso(T0)
    recs = []
    for i in range(2):  # canal pequeno: mediana 100
        recs.append(snap(f"a{i}", "UCsmall", "@small", 100, pub, cap, likes=None, comments=None))
    recs.append(snap("a_out", "UCsmall", "@small", 1000, pub, cap, likes=None, comments=None))
    for i in range(2):  # canal grande: mediana 900
        recs.append(snap(f"b{i}", "UClarge", "@large", 900, pub, cap, likes=None, comments=None))
    recs.append(snap("b_out", "UClarge", "@large", 1000, pub, cap, likes=None, comments=None))
    seed(conn, recs)

    ranked, excluded, total = ro.compute_ranking(conn, cfg)
    assert ranked[0]["video_id"] == "a_out"
    assert ranked[0]["outlier_ratio"] == pytest.approx(10.0)
    assert ranked[0]["channel_handle"] == "@small"
    b_out = next(e for e in ranked if e["video_id"] == "b_out")
    assert b_out["rank"] > ranked[0]["rank"]


# 2) mediana calculada ANTES de filtrar min_views_for_ranking ------------------------------------
def test_2_mediana_antes_de_filtrar_min_views(tmp_path):
    conn = make_conn(tmp_path)
    cfg = base_cfg(min_channel_sample_size=5, min_views_for_ranking=1000)
    pub = iso(T0 - timedelta(hours=24))
    cap = iso(T0)
    views = [100, 200, 300, 1000, 2000]
    seed(conn, [snap(f"v{i}", "UCc", "@c", v, pub, cap) for i, v in enumerate(views)])

    ranked, excluded, total = ro.compute_ranking(conn, cfg)
    assert excluded["below_min_views"] == 3  # 100, 200, 300
    assert len(ranked) == 2  # 1000 y 2000
    v2000 = next(e for e in ranked if e["video_id"] == "v4")
    assert v2000["channel_median_views"] == pytest.approx(300.0)  # mediana de los 5, no de los >=1000
    assert v2000["outlier_ratio"] == pytest.approx(2000 / 300)


# 3) likes=None -> engagement None + renormalizacion sin penalizar ------------------------------
def test_3_likes_none_renormaliza_sin_penalizar(tmp_path):
    conn = make_conn(tmp_path)
    cfg = base_cfg()
    pub = iso(T0 - timedelta(hours=24))
    cap = iso(T0)
    seed(conn, [snap("v1", "UCc", "@c", 1000, pub, cap, likes=None, comments=None)])

    ranked, _, _ = ro.compute_ranking(conn, cfg)
    (e,) = ranked
    assert e["engagement_rate"] is None
    # un solo video: pct outlier = pct velocity = 0.5; renormalizado = 0.5 (no 0.4 penalizado)
    assert e["composite_score"] == pytest.approx(0.5)


# 4) acceleration: 1 snapshot -> None; 2 snapshots a 24h -> valor correcto ----------------------
def test_4a_acceleration_un_snapshot_none(tmp_path):
    conn = make_conn(tmp_path)
    cfg = base_cfg()
    pub = iso(T0 - timedelta(hours=48))
    seed(conn, [snap("v1", "UCc", "@c", 100, pub, iso(T0))])
    ranked, _, _ = ro.compute_ranking(conn, cfg)
    assert ranked[0]["acceleration"] is None


def test_4b_acceleration_dos_snapshots_24h(tmp_path):
    conn = make_conn(tmp_path)
    cfg = base_cfg()
    pub = iso(T0 - timedelta(hours=48))
    seed(conn, [
        snap("v1", "UCc", "@c", 100, pub, iso(T0)),
        snap("v1", "UCc", "@c", 200, pub, iso(T0 + timedelta(hours=24))),
    ])
    ranked, _, _ = ro.compute_ranking(conn, cfg)
    # v_prev = 100/(48+2)=2; v_interval = (200-100)/24; accel = (100/24)/2 = 50/24
    assert ranked[0]["acceleration"] == pytest.approx(50 / 24)


# 5) exclusiones por motivo ---------------------------------------------------------------------
def test_5_exclusiones(tmp_path):
    conn = make_conn(tmp_path)
    cfg = base_cfg(min_channel_sample_size=2, min_age_hours=2)
    pub_old = iso(T0 - timedelta(hours=24))
    pub_young = iso(T0 - timedelta(hours=1))  # age 1h < 2h
    cap = iso(T0)
    seed(conn, [
        snap("s1", "UCsmall", "@small", 100, pub_old, cap),          # canal con 1 video
        snap("z1", "UCzero", "@zero", 0, pub_old, cap),              # mediana 0
        snap("z2", "UCzero", "@zero", 0, pub_old, cap),
        snap("u1", "UCunk", "@unk", 100, None, cap, precision="unknown"),  # fecha desconocida
        snap("u2", "UCunk", "@unk", 100, pub_old, cap),
        snap("y1", "UCyoung", "@young", 100, pub_young, cap),        # demasiado joven
        snap("y2", "UCyoung", "@young", 100, pub_old, cap),
    ])

    ranked, excluded, total = ro.compute_ranking(conn, cfg)
    assert excluded["channel_sample_size"] == 1       # s1
    assert excluded["channel_median_views_zero"] == 2  # z1, z2
    assert excluded["unknown_published_at"] == 1      # u1
    assert excluded["too_young"] == 1                 # y1
    assert {e["video_id"] for e in ranked} == {"u2", "y2"}


# 6) pesos invalidos detienen con error ---------------------------------------------------------
def test_6_pesos_invalidos_detienen():
    with pytest.raises(ro.ConfigError):
        ro.validate_weights({"outlier": 0.5, "velocity": 0.5, "engagement": 0.5})  # suma 1.5
    with pytest.raises(ro.ConfigError):
        ro.validate_weights({"outlier": 0.45, "velocity": 0.35})  # falta engagement


# 7) determinismo exacto en empates (video_id) --------------------------------------------------
def test_7_determinismo_empates_video_id(tmp_path):
    conn = make_conn(tmp_path)
    cfg = base_cfg()
    pub = iso(T0 - timedelta(hours=24))
    cap = iso(T0)
    seed(conn, [
        snap("vid_b", "UCc", "@c", 1000, pub, cap, likes=None, comments=None),
        snap("vid_a", "UCc", "@c", 1000, pub, cap, likes=None, comments=None),
    ])
    ranked, _, _ = ro.compute_ranking(conn, cfg)
    assert [e["video_id"] for e in ranked] == ["vid_a", "vid_b"]


# --- parches de auditoria: atomicidad, contratos de salida, bordes defensivos -------------------

def write_cfg(tmp_path, **over):
    cfg = {
        "scoring_config_version": "1.1.0",
        "weights": {"outlier": 0.45, "velocity": 0.35, "engagement": 0.20},
        "min_age_hours": 0,
        "age_buffer_hours": 2,
        "min_views_for_ranking": 0,
        "min_channel_sample_size": 1,
    }
    cfg.update(over)
    p = tmp_path / "scoring.yaml"
    p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return str(p)


def test_atomicidad_cero_filas_si_falla_esquema(tmp_path, monkeypatch):
    conn = make_conn(tmp_path)
    pub = iso(T0 - timedelta(hours=24))
    cap = iso(T0)
    seed(conn, [snap("v1", "UCc", "@c", 1000, pub, cap), snap("v2", "UCc", "@c", 2000, pub, cap)])
    conn.close()
    cfg_path = write_cfg(tmp_path)

    real = ro.validate_record
    n = {"c": 0}

    def flaky(validator, record):
        n["c"] += 1
        if n["c"] == 2:
            raise ro.SchemaValidationError("fallo inyectado")
        return real(validator, record)

    monkeypatch.setattr(ro, "validate_record", flaky)

    with pytest.raises(ro.SchemaValidationError):
        ro.run(ro.parse_args(["--db", str(tmp_path / "radar.sqlite"), "--config", cfg_path]),
               root=tmp_path)

    conn2 = db.connect(tmp_path / "radar.sqlite")
    assert conn2.execute("SELECT COUNT(*) FROM outlier_opportunities").fetchone()[0] == 0
    conn2.close()


def test_ranking_json_valida_contra_esquema(tmp_path):
    conn = make_conn(tmp_path)
    pub = iso(T0 - timedelta(hours=24))
    cap = iso(T0)
    seed(conn, [snap("v1", "UCc", "@c", 1000, pub, cap), snap("v2", "UCc", "@c", 2000, pub, cap)])
    conn.close()
    cfg_path = write_cfg(tmp_path)
    ro.run(ro.parse_args(["--db", str(tmp_path / "radar.sqlite"), "--config", cfg_path]), root=tmp_path)

    runs = sorted((tmp_path / "runs").iterdir())
    ranking = json.loads((runs[-1] / "ranking.json").read_text(encoding="utf-8"))
    validator = ro.load_validator()
    assert len(ranking["ranked"]) == 2
    for item in ranking["ranked"]:
        ro.validate_record(validator, item)  # no lanza => conforme al esquema


def test_parse_iso_microsegundos():
    dt = ro.parse_iso("2026-12-20T10:00:00.123456Z")
    assert dt.microsecond == 123456
    assert dt.tzinfo is not None


def test_pesos_negativos_y_config_incompleta(tmp_path):
    with pytest.raises(ro.ConfigError):
        ro.validate_weights({"outlier": -0.1, "velocity": 0.9, "engagement": 0.2})
    p = tmp_path / "bad.yaml"
    p.write_text(yaml.safe_dump({"scoring_config_version": "1.1.0",
                                 "weights": {"outlier": 0.45, "velocity": 0.35, "engagement": 0.20}}),
                 encoding="utf-8")
    with pytest.raises(ro.ConfigError):
        ro.load_scoring_config(p)


def test_max_age_days(tmp_path):
    conn = make_conn(tmp_path)
    cfg = base_cfg()
    pub_old = iso(T0 - timedelta(days=30))
    pub_new = iso(T0 - timedelta(days=1))
    cap = iso(T0)
    seed(conn, [
        snap("old", "UCc", "@c", 1000, pub_old, cap),
        snap("new", "UCc", "@c", 1000, pub_new, cap),
    ])
    ranked, excluded, _ = ro.compute_ranking(conn, cfg, max_age_days=7)
    assert {e["video_id"] for e in ranked} == {"new"}
    assert excluded["too_old"] == 1
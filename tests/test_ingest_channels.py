"""Tests de scripts/ingest_channels.py con yt_dlp mockeado. Cero red real."""
import json
import sqlite3
from argparse import Namespace
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yt_dlp.utils
import yt_dlp.version

import ingest_channels as ic

CHANNEL_ID = "UCabc123"
BASE = dict(
    id="vid00000001", title="Titulo de prueba", channel_id=CHANNEL_ID, uploader_id="@canal",
    webpage_url="https://www.youtube.com/shorts/vid00000001", duration=30, view_count=1000,
    like_count=50, comment_count=5, timestamp=1700000000,  # 2023-11-14T22:13:20Z
)
T0 = datetime(2026, 12, 20, 10, 5, 0, tzinfo=timezone.utc)


class FakeYDL:
    def __init__(self, factory, opts):
        self.f, self.opts = factory, opts

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def extract_info(self, url, download=True):
        assert download is False, "nunca se debe descargar"
        assert self.opts.get("skip_download") is True
        self.f.calls.append(url)
        if "watch?v=" in url:
            assert "extract_flat" not in self.opts
            vid = url.split("watch?v=")[1]
            outcome = self.f.videos[vid]
            if isinstance(outcome, list):          # secuencia de resultados (reintentos)
                outcome = outcome.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return dict(outcome)
        assert self.opts.get("extract_flat") is True
        return {"entries": [{"id": v} for v in self.f.channel_ids][: self.opts.get("playlistend", 99)]}


class FakeFactory:
    def __init__(self, videos: dict, channel_ids=None):
        self.videos = videos
        self.channel_ids = channel_ids if channel_ids is not None else list(videos)
        self.calls: list[str] = []

    def __call__(self, opts):
        return FakeYDL(self, opts)

    @property
    def video_calls(self):
        return [c for c in self.calls if "watch?v=" in c]


@pytest.fixture
def cfg(tmp_path):
    p = tmp_path / "channels.yaml"
    p.write_text(
        "channels:\n"
        "  - {platform: youtube, handle_or_url: '@canal', niche_tag: nicho_x, active: true}\n"
        "  - {platform: youtube, handle_or_url: '@apagado', niche_tag: nicho_y, active: false}\n",
        encoding="utf-8")
    return p


def do_run(tmp_path, cfg, factory, now=T0, **over):
    args = Namespace(config=str(cfg), max_videos=20, sleep_sec=0.0, dry_run=False, force=False)
    for k, v in over.items():
        setattr(args, k, v)
    return ic.run(args, ydl_factory=factory, now_fn=lambda: now, sleep_fn=lambda s: None, root=tmp_path)


def rows(tmp_path):
    conn = sqlite3.connect(tmp_path / "data" / "db" / "radar.sqlite")
    conn.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in conn.execute("SELECT * FROM video_snapshots ORDER BY id")]
    finally:
        conn.close()


def summary(tmp_path, now=T0):
    run_id = "ingest_" + now.strftime("%Y%m%dT%H%M%SZ")
    return json.loads((tmp_path / "runs" / run_id / "ingest_summary.json").read_text(encoding="utf-8"))


# 1) timestamp -> exact -------------------------------------------------------------------------
def test_1_timestamp_exact(tmp_path, cfg):
    f = FakeFactory({"vid00000001": BASE})
    assert do_run(tmp_path, cfg, f) == 0
    (r,) = rows(tmp_path)
    assert r["published_at"] == "2023-11-14T22:13:20Z"
    assert r["published_at_precision"] == "exact"
    assert r["source"] == f"yt-dlp/{yt_dlp.version.__version__}"
    assert r["channel_handle"] == "@canal" and r["views"] == 1000 and r["likes"] == 50
    raw = tmp_path / r["raw_json_path"]
    assert raw.parts[-3:] == ("20261220", CHANNEL_ID, "vid00000001_T10Z.json")
    assert json.loads(raw.read_text(encoding="utf-8"))["published_at"] == "2023-11-14T22:13:20Z"
    s = summary(tmp_path)
    assert s["totals"]["inserted"] == 1 and s["totals"]["errors"] == 0
    assert (tmp_path / "logs" / "ingest_20261220T100500Z.log").exists()


def test_1b_release_timestamp_cuando_no_hay_timestamp(tmp_path, cfg):
    info = {k: v for k, v in BASE.items() if k != "timestamp"} | {"release_timestamp": 1700000000}
    assert do_run(tmp_path, cfg, FakeFactory({"vid00000001": info})) == 0
    assert rows(tmp_path)[0]["published_at_precision"] == "exact"


# 2) solo upload_date -> date_only --------------------------------------------------------------
def test_2_upload_date_date_only(tmp_path, cfg):
    info = {k: v for k, v in BASE.items() if k != "timestamp"} | {"upload_date": "20231114"}
    assert do_run(tmp_path, cfg, FakeFactory({"vid00000001": info})) == 0
    (r,) = rows(tmp_path)
    assert r["published_at"] == "2023-11-14T00:00:00Z"
    assert r["published_at_precision"] == "date_only"


# 3) sin fecha -> unknown + None ----------------------------------------------------------------
def test_3_sin_fecha_unknown(tmp_path, cfg):
    info = {k: v for k, v in BASE.items() if k != "timestamp"}
    assert do_run(tmp_path, cfg, FakeFactory({"vid00000001": info})) == 0
    (r,) = rows(tmp_path)
    assert r["published_at"] is None and r["published_at_precision"] == "unknown"
    raw = json.loads((tmp_path / r["raw_json_path"]).read_text(encoding="utf-8"))
    assert raw["published_at"] is None


# 4) likes, comments y channel_handle None ------------------------------------------------------
def test_4_likes_comments_handle_none(tmp_path, cfg):
    info = BASE | {"like_count": None, "comment_count": None, "uploader_id": None}
    assert do_run(tmp_path, cfg, FakeFactory({"vid00000001": info})) == 0
    (r,) = rows(tmp_path)
    assert r["likes"] is None and r["comments"] is None and r["channel_handle"] is None
    assert r["views"] == 1000  # no se inventa 0 en los ocultos


# 5) registros corruptos -> deteccion de esquema, corrida detenida, nada guardado ---------------
def test_5a_registro_sin_views_detiene_y_no_guarda(tmp_path, cfg, capsys):
    f = FakeFactory({"vid00000001": BASE | {"view_count": None}, "vid00000002": BASE | {"id": "vid00000002"}})
    assert do_run(tmp_path, cfg, f) == 2
    assert rows(tmp_path) == []
    assert not (tmp_path / "data" / "raw").exists() or not list((tmp_path / "data" / "raw").rglob("*.json"))
    assert "ERROR" in capsys.readouterr().err
    s = summary(tmp_path)
    assert s["aborted"] and "views" in s["aborted"]
    assert len(f.video_calls) == 1  # no siguio con el segundo video


@pytest.mark.parametrize("bad_date", ["2026-13-45T25:61:61Z",   # pasa el regex, falla FormatChecker
                                      "2026-12-20 10:00:00Z",   # sin T: falla el regex
                                      "2026-12-20T10:00:00+01:00"])  # no UTC
def test_5b_fecha_invalida_falla_validacion(bad_date):
    rec = ic.build_record(BASE, platform="youtube", captured_at="2026-12-20T10:05:00Z", source="yt-dlp/x")
    ic.validate_record(ic.load_validator(), rec)  # base valida
    rec["published_at"] = bad_date
    with pytest.raises(ic.SchemaValidationError):
        ic.validate_record(ic.load_validator(), rec)


def test_5c_fecha_invalida_en_corrida_no_guarda(tmp_path, cfg, monkeypatch):
    real = ic.build_record
    monkeypatch.setattr(ic, "build_record", lambda *a, **k: real(*a, **k) | {"published_at": "2026-13-45T25:61:61Z"})
    assert do_run(tmp_path, cfg, FakeFactory({"vid00000001": BASE})) == 2
    assert rows(tmp_path) == []
    assert summary(tmp_path)["totals"]["errors"] == 1


def test_5d_captured_at_no_utc_falla():
    rec = ic.build_record(BASE, platform="youtube", captured_at="2026-12-20T10:05:00+01:00", source="s")
    with pytest.raises(ic.SchemaValidationError):
        ic.validate_record(ic.load_validator(), rec)


# 6) idempotencia: misma hora UTC -> 1 fila ---------------------------------------------------
def test_6_idempotencia_misma_hora(tmp_path, cfg):
    f = FakeFactory({"vid00000001": BASE})
    assert do_run(tmp_path, cfg, f, now=T0) == 0
    assert do_run(tmp_path, cfg, f, now=T0 + timedelta(minutes=35)) == 0  # 10:40, misma hora
    assert len(rows(tmp_path)) == 1
    s2 = summary(tmp_path, T0 + timedelta(minutes=35))["totals"]
    assert s2["inserted"] == 0 and s2["skipped_idempotent"] == 1
    assert len(f.video_calls) == 1  # la segunda corrida ni consulto el video


def test_6b_force_reconsulta_pero_no_duplica(tmp_path, cfg):
    f = FakeFactory({"vid00000001": BASE})
    do_run(tmp_path, cfg, f, now=T0)
    assert do_run(tmp_path, cfg, f, now=T0 + timedelta(minutes=35), force=True) == 0
    assert len(rows(tmp_path)) == 1 and len(f.video_calls) == 2
    assert summary(tmp_path, T0 + timedelta(minutes=35))["totals"]["skipped_idempotent"] == 1


# 7) historial: otra hora UTC -> segunda fila, sin sobrescribir la primera ------------------------
@pytest.mark.parametrize("delta", [timedelta(hours=1), timedelta(hours=24), timedelta(hours=72)])
def test_7_historial_otra_hora(tmp_path, cfg, delta):
    f = FakeFactory({"vid00000001": [BASE, BASE | {"view_count": 1500}]})
    do_run(tmp_path, cfg, f, now=T0)
    assert do_run(tmp_path, cfg, f, now=T0 + delta) == 0
    r = rows(tmp_path)
    assert len(r) == 2
    assert [x["views"] for x in r] == [1000, 1500]            # la primera no se sobrescribe
    assert r[0]["captured_hour_utc"] != r[1]["captured_hour_utc"]
    assert r[0]["captured_at"] < r[1]["captured_at"]


def test_7b_dos_horas_mismo_dia_dos_json(tmp_path, cfg):
    f = FakeFactory({"vid00000001": [BASE, BASE | {"view_count": 1500}]})
    do_run(tmp_path, cfg, f, now=T0)                       # 10:05
    assert do_run(tmp_path, cfg, f, now=T0 + timedelta(hours=1)) == 0  # 11:05, misma fecha
    raw_dir = tmp_path / "data" / "raw" / "20261220" / CHANNEL_ID
    files = sorted(p.name for p in raw_dir.glob("*.json"))
    assert files == ["vid00000001_T10Z.json", "vid00000001_T11Z.json"]
    assert len(rows(tmp_path)) == 2


def test_live_upcoming_se_omite_sin_abortar(tmp_path, cfg):
    info = BASE | {"live_status": "is_upcoming", "duration": None}
    assert do_run(tmp_path, cfg, FakeFactory({"vid00000001": info})) == 0
    assert rows(tmp_path) == []
    t = summary(tmp_path)["totals"]
    assert t["skipped_live_upcoming"] == 1 and t["inserted"] == 0 and t["errors"] == 0


# Extras: reintentos, errores de extraccion, dry-run, normalizacion -----------------------------
def test_reintento_transitorio_ok(tmp_path, cfg):
    err = yt_dlp.utils.DownloadError("HTTP 503")
    f = FakeFactory({"vid00000001": [err, err, BASE]})
    assert do_run(tmp_path, cfg, f) == 0
    assert len(f.video_calls) == 3 and len(rows(tmp_path)) == 1


def test_reintentos_agotados_cuenta_error_y_sigue(tmp_path, cfg):
    err = yt_dlp.utils.DownloadError("HTTP 503")
    f = FakeFactory({"vid00000001": [err, err, err], "vid00000002": BASE | {"id": "vid00000002"}})
    assert do_run(tmp_path, cfg, f) == 1
    assert [r["video_id"] for r in rows(tmp_path)] == ["vid00000002"]
    t = summary(tmp_path)["totals"]
    assert t["errors"] == 1 and t["inserted"] == 1 and len(f.video_calls) == 4  # 3 intentos + 1


def test_max_videos_limita_el_listado(tmp_path, cfg):
    vids = {f"vid0000000{i}": BASE | {"id": f"vid0000000{i}"} for i in range(1, 6)}
    assert do_run(tmp_path, cfg, FakeFactory(vids), max_videos=3) == 0
    assert len(rows(tmp_path)) == 3


def test_dry_run_no_toca_red_ni_sqlite(tmp_path, cfg, capsys):
    class Boom:
        def __call__(self, *a, **k):
            raise AssertionError("dry-run no debe tocar yt-dlp")
    assert do_run(tmp_path, cfg, Boom(), dry_run=True) == 0
    out = capsys.readouterr().out
    assert "https://www.youtube.com/@canal/shorts" in out and "apagado" not in out
    assert not (tmp_path / "data").exists() and not (tmp_path / "runs").exists()


@pytest.mark.parametrize("entrada,esperado", [
    ("@canal", "https://www.youtube.com/@canal/shorts"),
    ("https://www.youtube.com/@canal", "https://www.youtube.com/@canal/shorts"),
    ("https://www.youtube.com/@canal/", "https://www.youtube.com/@canal/shorts"),
    ("https://www.youtube.com/@canal/videos", "https://www.youtube.com/@canal/videos"),
    ("https://www.youtube.com/@canal/shorts", "https://www.youtube.com/@canal/shorts"),
    ("https://www.youtube.com/@canal/streams", "https://www.youtube.com/@canal/streams"),
    ("https://www.youtube.com/channel/UCabc", "https://www.youtube.com/channel/UCabc/shorts"),
])
def test_normalizacion_url(entrada, esperado):
    assert ic.normalize_channel_url(entrada) == esperado


@pytest.mark.parametrize("malo", ["", "canal sin arroba", "https://example.com/@x", "https://www.youtube.com/watch?v=abc"])
def test_normalizacion_url_rechaza(malo):
    with pytest.raises(ic.ConfigError):
        ic.normalize_channel_url(malo)


def test_config_plataforma_no_soportada(tmp_path):
    p = tmp_path / "c.yaml"
    p.write_text("channels:\n  - {platform: tiktok, handle_or_url: '@x', niche_tag: a, active: true}\n")
    with pytest.raises(ic.ConfigError):
        ic.load_active_channels(p)

"""Tests de scripts/deconstruct.py. Cero red, cero descargas, cero llamadas a OpenRouter."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import db
import deconstruct as dc

T0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def snap(video_id, duration=30.0, views=1000):
    return {
        "platform": "youtube", "video_id": video_id, "channel_id": "UCc",
        "channel_handle": "@c", "title": "t",
        "url": f"https://www.youtube.com/watch?v={video_id}",
        "published_at": iso(T0 - timedelta(hours=24)),
        "published_at_precision": "exact",
        "duration_sec": duration, "views": views, "likes": 10, "comments": 0,
        "captured_at": iso(T0), "source": "yt-dlp/test",
    }


def make_conn(tmp_path):
    conn = db.connect(tmp_path / "radar.sqlite")
    db.init_db(conn)
    return conn


def seed_video(tmp_path, video_id, duration=30.0):
    conn = make_conn(tmp_path)
    db.insert_snapshot(conn, snap(video_id, duration=duration))
    conn.close()


def write_cfg(tmp_path, **over):
    cfg = {
        "scoring_config_version": "1.1.0",
        "weights": {"outlier": 0.45, "velocity": 0.35, "engagement": 0.20},
        "min_age_hours": 0, "age_buffer_hours": 2,
        "min_views_for_ranking": 0, "min_channel_sample_size": 1,
        "llm_budget": {"max_daily_usd": 1.0},
    }
    cfg.update(over)
    p = tmp_path / "scoring.yaml"
    p.write_text(yaml.safe_dump(cfg), encoding="utf-8")
    return str(p)


def run_args(tmp_path, cfg, video_id="v1", flags=None, **over):
    argv = ["--video-id", video_id, "--db", str(tmp_path / "radar.sqlite"), "--config", cfg]
    for f in (flags or []):
        argv.append(f)
    for k, v in over.items():
        argv += [k, str(v)]
    return dc.parse_args(argv)


# --- fakes ------------------------------------------------------------------------------------
def fake_download(ydl_factory, url, out_path):
    Path(out_path).write_bytes(b"fake mp4")
    return Path(out_path)


def fake_keyframes(video_path, out_dir):
    paths = []
    for label in ("frame_0_5s", "frame_1_5s", "frame_3_0s"):
        p = out_dir / f"{label}.jpg"
        p.write_bytes(b"fake jpeg")
        paths.append(p)
    return paths


def fake_extract_audio(video_path, wav_path):
    Path(wav_path).write_bytes(b"fake wav")


def mock_etapa1(monkeypatch, transcript="hola mundo", words=None):
    monkeypatch.setattr(dc, "download_video", fake_download)
    monkeypatch.setattr(dc, "detect_scene_cuts", lambda p: [1.0, 2.0])
    monkeypatch.setattr(dc, "measure_silence", lambda p: [0.5])
    monkeypatch.setattr(dc, "extract_audio", fake_extract_audio)
    monkeypatch.setattr(dc, "make_whisper_model", lambda m: None)
    monkeypatch.setattr(dc, "transcribe_audio",
                        lambda m, w: (transcript, words or [(0.1, 0.5, "hola"), (0.6, 1.0, "mundo")]))
    monkeypatch.setattr(dc, "extract_keyframes", fake_keyframes)


def fake_openrouter(api_key, model, payload):
    content = json.dumps({
        "visual_hook_keyframes": {
            "frame_0_5s": "un perro", "frame_1_5s": "un gato", "frame_3_0s": "un pajaro",
        },
        "narrative_structure": {
            "hook_type": "pregunta", "narrative_arc": "problema_solucion",
            "closing_type": "cta_explicito",
            "retention_hypothesis": {"label": "[HIPÓTESIS]", "text": "El gancho visual retiene"},
        },
    })
    return {"choices": [{"message": {"content": content}}],
            "usage": {"prompt_tokens": 100, "completion_tokens": 50}}


# 1) video inexistente o demasiado corto -> exit 2 ---------------------------------------------
def test_video_inexistente_exit2(tmp_path):
    conn = make_conn(tmp_path)  # init_db (tablas vacias)
    conn.close()
    cfg = write_cfg(tmp_path)
    assert dc.run(run_args(tmp_path, cfg, video_id="nope"), root=tmp_path) == 2


def test_video_corto_exit2(tmp_path):
    seed_video(tmp_path, "v1", duration=2.0)
    cfg = write_cfg(tmp_path)
    assert dc.run(run_args(tmp_path, cfg), root=tmp_path) == 2


# 2) limpieza garantizada por finally ----------------------------------------------------------
def test_limpieza_garantizada(tmp_path, monkeypatch):
    seed_video(tmp_path, "v1")
    cfg = write_cfg(tmp_path)
    monkeypatch.setattr(dc, "download_video", fake_download)

    def boom(p):
        raise RuntimeError("ffmpeg fallo")

    monkeypatch.setattr(dc, "detect_scene_cuts", boom)
    with pytest.raises(RuntimeError):
        dc.run(run_args(tmp_path, cfg), root=tmp_path)
    assert not (tmp_path / "data" / "tmp_media" / "v1").exists()


# 3) calculo determinista de metricas ----------------------------------------------------------
def test_metricas_deterministas():
    cuts, avg = dc.compute_cuts_metrics([1.0, 2.0, 3.0], 10.0)
    assert cuts == pytest.approx(3.0)          # 3 cortes / 10s * 10
    assert avg == pytest.approx(10.0 / 4.0)    # duration / (N+1)
    cuts0, avg0 = dc.compute_cuts_metrics([], 10.0)
    assert cuts0 == 0.0 and avg0 == 10.0
    assert dc.compute_silence_ratio([1.0, 2.0], 10.0) == pytest.approx(0.3)
    assert dc.compute_silence_ratio([100.0], 10.0) == 1.0  # acotado a [0,1]
    wpm = dc.compute_wpm_first_3s([(0.5, 0.8, "a"), (1.0, 1.3, "b"), (3.5, 3.8, "c")])
    assert wpm == pytest.approx((2 / 3.0) * 60.0)  # 2 palabras con start < 3.0


# 4) compute_max_verbatim_words: 16 dispara fallo, 8 pasa --------------------------------------
def test_compute_max_verbatim_words():
    transcript = "uno dos tres cuatro cinco seis siete ocho nueve diez once doce trece catorce quince dieciseis"
    assert dc.compute_max_verbatim_words(transcript, transcript) == 16
    assert dc.compute_max_verbatim_words(transcript, "uno dos tres cuatro cinco seis siete ocho") == 8
    assert dc.compute_max_verbatim_words(transcript, "UNO, dos. tres") == 3  # normaliza


def test_max_verbatim_16_falla_esquema():
    validator = dc.load_validator()
    card = {
        "schema_version": "1.0", "captured_at": iso(T0), "source": "deconstruct/1.0",
        "video_id": "v1", "platform": "youtube",
        "physical_metrics": {"cuts_per_10s": 1.0, "avg_shot_sec": 2.0, "wpm_first_3s": 3.0, "silence_ratio": 0.1},
        "visual_hook_keyframes": {"frame_0_5s": "a", "frame_1_5s": "b", "frame_3_0s": "c"},
        "narrative_structure": {
            "hook_type": "pregunta", "narrative_arc": "problema_solucion", "closing_type": "cta_explicito",
            "retention_hypothesis": {"label": "[HIPÓTESIS]", "text": "x"},
            "max_verbatim_words": 16,
        },
    }
    with pytest.raises(dc.SchemaValidationError):
        dc.validate_record(validator, card)


# 5) tope de presupuesto aborta antes de la peticion HTTP --------------------------------------
def test_tope_presupuesto_aborta_antes_http(tmp_path, monkeypatch):
    seed_video(tmp_path, "v1")
    cfg = write_cfg(tmp_path)
    mock_etapa1(monkeypatch)
    called = {"http": False}

    def fake_http(*a, **k):
        called["http"] = True
        return {}

    monkeypatch.setattr(dc, "call_openrouter", fake_http)
    rc = dc.run(run_args(tmp_path, cfg, **{"--max-usd": "0.000000001"}), root=tmp_path)
    assert rc == 2
    assert called["http"] is False


# 6) --extract-only y --dry-run no llaman a OpenRouter -----------------------------------------
def test_extract_only_no_llm(tmp_path, monkeypatch):
    seed_video(tmp_path, "v1")
    cfg = write_cfg(tmp_path)
    mock_etapa1(monkeypatch)
    called = {"http": False}
    monkeypatch.setattr(dc, "call_openrouter", lambda *a, **k: called.__setitem__("http", True))
    assert dc.run(run_args(tmp_path, cfg, flags=["--extract-only"]), root=tmp_path) == 0
    assert called["http"] is False
    runs = sorted((tmp_path / "runs").iterdir())
    assert (runs[-1] / "extract_report.json").exists()


def test_dry_run_no_llm(tmp_path, monkeypatch):
    seed_video(tmp_path, "v1")
    cfg = write_cfg(tmp_path)
    called = {"http": False}
    monkeypatch.setattr(dc, "call_openrouter", lambda *a, **k: called.__setitem__("http", True))
    assert dc.run(run_args(tmp_path, cfg, flags=["--dry-run"]), root=tmp_path) == 0
    assert called["http"] is False


# 7) corrida completa mockeada produce pattern_card valida -------------------------------------
def test_corrida_completa_valida(tmp_path, monkeypatch):
    seed_video(tmp_path, "v1")
    cfg = write_cfg(tmp_path)
    mock_etapa1(monkeypatch)
    monkeypatch.setattr(dc, "call_openrouter", fake_openrouter)
    env = {"OPENROUTER_API_KEY": "test-key", "MAX_DAILY_USD": "1.0"}
    assert dc.run(run_args(tmp_path, cfg), root=tmp_path, env=env) == 0

    runs = sorted((tmp_path / "runs").iterdir())
    card_path = runs[-1] / "pattern_cards" / "v1.json"
    assert card_path.exists()
    card = json.loads(card_path.read_text(encoding="utf-8"))
    dc.validate_record(dc.load_validator(), card)  # no lanza => conforme al esquema
    assert card["narrative_structure"]["max_verbatim_words"] == 0
    summary = json.loads((runs[-1] / "deconstruct_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "ok" and summary["tokens_in"] == 100
    assert summary["actual_usd"] == pytest.approx((100 * 0.75 + 50 * 3.75) / 1e6)


# --- parches de auditoria ----------------------------------------------------------------------
def test_detect_scene_cuts_off_by_one(monkeypatch):
    import scenedetect

    class TC:
        def __init__(self, t):
            self._t = t

        def get_seconds(self):
            return self._t

    class FakeSM:
        def add_detector(self, d):
            pass

        def detect_scenes(self, v):
            pass

        def get_scene_list(self):
            return [(TC(0.0), TC(5.0)), (TC(5.0), TC(10.0))]

    monkeypatch.setattr(scenedetect, "open_video", lambda p: None)
    monkeypatch.setattr(scenedetect, "SceneManager", lambda: FakeSM())
    monkeypatch.setattr(scenedetect, "ContentDetector", lambda: None)
    assert dc.detect_scene_cuts(Path("x.mp4")) == [5.0]  # 1 corte, no 2


def test_run_ffmpeg_falla_en_voz_alta(monkeypatch):
    import subprocess

    class P:
        returncode = 1
        stderr = "linea1\nlinea2\nerror real de ffmpeg"

    monkeypatch.setattr(subprocess, "run", lambda *a, **k: P())
    with pytest.raises(RuntimeError) as e:
        dc.run_ffmpeg(["-i", "x.mp4"])
    assert "error real de ffmpeg" in str(e.value)


def test_ffmpeg_fallo_limpia_tmp_media(tmp_path, monkeypatch):
    seed_video(tmp_path, "v1")
    cfg = write_cfg(tmp_path)
    monkeypatch.setattr(dc, "download_video", fake_download)
    monkeypatch.setattr(dc, "detect_scene_cuts", lambda p: [])

    def boom(*a, **k):
        raise RuntimeError("ffmpeg returncode=1")

    monkeypatch.setattr(dc, "run_ffmpeg", boom)
    with pytest.raises(RuntimeError):
        dc.run(run_args(tmp_path, cfg), root=tmp_path)
    assert not (tmp_path / "data" / "tmp_media" / "v1").exists()


def test_modelo_no_registrado_configerror():
    with pytest.raises(dc.ConfigError):
        dc.estimate_usd("modelo/inexistente", 100, 100)


def test_parse_llm_response_markdown():
    resp = {"choices": [{"message": {"content": '```json\n{"a": 1}\n```'}}]}
    assert dc.parse_llm_response(resp) == {"a": 1}
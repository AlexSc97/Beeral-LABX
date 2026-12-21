"""Tests de scripts/assemble_short.py. Cero red (conftest bloquea sockets), edge-tts/faster-whisper/ffmpeg mockeados."""
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

import assemble_short as asm

T0 = datetime(2026, 12, 21, 20, 0, 0, tzinfo=timezone.utc)
REAL_SCHEMA = Path(__file__).resolve().parent.parent / "schemas" / "script_storyboard.json"
RUN_ID = "render_20261221T200000Z"

FAKE_WORDS = [
    {"word": " Si", "start": 0.00, "end": 0.24},
    {"word": " fueras", "start": 0.24, "end": 0.62},
    {"word": " un", "start": 0.62, "end": 0.74},
    {"word": " ajolote", "start": 0.74, "end": 1.31},
    {"word": " tendrías", "start": 1.31, "end": 1.90},
]


# ------------------------------------------------------------------------------------ fixtures
def storyboard(scenes=None, **over):
    data = {
        "schema_version": "1.0",
        "captured_at": "2026-12-21T20:00:00Z",
        "source": "script-architect/1.0",
        "script_id": "si_fueras_animal_test",
        "platform": "youtube",
        "niche_tag": "si_fueras_animal",
        "topic": "Si fueras un ajolote en Xochimilco",
        "angle_original": "angulo de prueba",
        "reference_pattern_cards": ["PkGHVN5EXxs"],
        "hook_variant": "curiosidad en segunda persona",
        "hypothesis_tested": {"label": "[HIPÓTESIS]", "text": "Hipotesis de prueba"},
        "target_constraints": {"target_duration_sec": 12.0, "max_avg_shot_sec": 4.0,
                               "target_wpm_first_3s": 200.0, "max_silence_ratio": 0.02},
        "scenes": scenes if scenes is not None else three_scenes(),
        "full_voiceover_text": "texto completo de prueba",
        "computed_metrics": {"total_duration_sec": 12.0, "scene_count": 3, "avg_shot_sec": 4.0,
                             "estimated_wpm_first_3s": 200.0, "max_verbatim_words_vs_refs": 0},
        "adversarial_audit": {"auditor_model": "google/gemini-3.7-flash", "verdict": "aprobado",
                              "predicted_swipe_risk_sec": 3.0, "retention_score_1_to_10": 7,
                              "fatal_flaws": [], "concrete_fixes": []},
    }
    data.update(over)
    return data


def three_scenes():
    return [
        {"scene_index": 1, "start_sec": 0.0, "end_sec": 4.0, "duration_sec": 4.0,
         "voiceover_text": "Si fueras un ajolote, tendrías el superpoder biológico más roto.",
         "on_screen_text": "SUPERPODER BIOLÓGICO", "visual_prompt": "ajolote low-poly",
         "audio_sfx": "burbuja", "camera_or_transition": "zoom rápido"},
        {"scene_index": 2, "start_sec": 4.0, "end_sec": 8.0, "duration_sec": 4.0,
         "voiceover_text": "Regeneras patas, ojos y hasta neuronas.",
         "on_screen_text": "", "visual_prompt": "regeneración",
         "audio_sfx": "", "camera_or_transition": "corte directo"},
        {"scene_index": 3, "start_sec": 8.0, "end_sec": 12.0, "duration_sec": 4.0,
         "voiceover_text": "Pero el agua de Xochimilco ya no es agua.",
         "on_screen_text": "AGUA TÓXICA", "visual_prompt": "agua verde",
         "audio_sfx": "burbujeo", "camera_or_transition": "paneo"},
    ]


@pytest.fixture
def root(tmp_path):
    """Raiz de proyecto aislada con el esquema real copiado: run(root=...) no toca el repo."""
    (tmp_path / "schemas").mkdir()
    shutil.copy(REAL_SCHEMA, tmp_path / "schemas" / "script_storyboard.json")
    return tmp_path


def write_script(root, data=None, name="scripts.json"):
    p = root / name
    p.parent.mkdir(parents=True, exist_ok=True)
    import json
    p.write_text(json.dumps(data if data is not None else storyboard(), ensure_ascii=False),
                 encoding="utf-8")
    return p


def make_assets_dir(root, indices=(1, 2, 3), kind="png"):
    d = root / "assets"
    d.mkdir(exist_ok=True)
    for i in indices:
        (d / f"scene_{i:02d}.{kind}").write_bytes(b"\x89PNG fake")
    return d


def args_for(script_path, flags=None, **over):
    argv = ["--script", str(script_path)]
    argv += flags or []
    for k, v in over.items():
        if isinstance(v, bool):
            if v:
                argv.append(k)
        else:
            argv += [k, str(v)]
    return asm.parse_args(argv)


def fake_duration_for(name: str) -> float:
    return 2.0 if Path(name).name.startswith("scene_") else 6.0


def make_fake_run_cmd(calls=None, fail_when=None, written_bytes=b"0" * 4096):
    """Sustituye subprocess: registra comandos, responde a ffprobe y materializa el archivo de salida."""
    calls = calls if calls is not None else []

    def fake(cmd, cwd=None):
        calls.append(([str(c) for c in cmd], str(cwd) if cwd else None))
        if cmd[0] == "ffprobe":
            return subprocess.CompletedProcess(cmd, 0,
                                              stdout=f"{fake_duration_for(cmd[-1])}\n", stderr="")
        if fail_when and fail_when(cmd):
            raise asm.ToolError(f"ffmpeg fallo (codigo 1): {' '.join(str(c) for c in cmd)}\nboom")
        target = Path(cmd[-1])
        if not target.is_absolute() and cwd:
            target = Path(cwd) / target
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(written_bytes)
        return subprocess.CompletedProcess(cmd, 0, stdout="", stderr="")
    return fake


def fake_tts(calls=None):
    calls = calls if calls is not None else []

    def _synth(text, voice, rate, out_path):
        calls.append({"text": text, "voice": voice, "rate": rate})
        Path(out_path).write_bytes(b"MP3")
    return _synth


def patch_tools(monkeypatch, **kwargs):
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls, **kwargs))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: list(FAKE_WORDS))
    return calls


# 1) guion invalido -> exit 2 antes de tocar audio/video ----------------------------------------
def test_guion_invalido_exit2(root, monkeypatch, capsys):
    bad = storyboard()
    bad["scenes"] = bad["scenes"][:2]          # el esquema exige minItems 3
    bad["computed_metrics"]["max_verbatim_words_vs_refs"] = 99
    p = write_script(root, bad)
    monkeypatch.setattr(asm, "_run_cmd", lambda *a, **k: pytest.fail("no debe llamarse a ffmpeg"))
    monkeypatch.setattr(asm, "_tts_synthesize", lambda *a, **k: pytest.fail("no debe sintetizar voz"))

    assert asm.run(args_for(p, ["--placeholder-visuals"]), root=root, now_fn=lambda: T0) == 2
    err = capsys.readouterr().err
    assert "no cumple schemas/script_storyboard.json" in err
    assert not (root / "runs").exists()
    assert not (root / "data").exists()


def test_guion_json_roto_exit2(root, capsys):
    p = root / "roto.json"
    p.write_text("{no es json", encoding="utf-8")
    assert asm.run(args_for(p, ["--placeholder-visuals"]), root=root, now_fn=lambda: T0) == 2
    assert "no es JSON valido" in capsys.readouterr().err


# 2) activos faltantes en --assets-dir -> exit 2 listando faltantes ------------------------------
def test_activos_faltantes_exit2(root, capsys):
    p = write_script(root)
    assets = make_assets_dir(root, indices=(1, 3))   # falta la escena 2
    assert asm.run(args_for(p, ["--assets-dir", str(assets)]), root=root, now_fn=lambda: T0) == 2
    err = capsys.readouterr().err
    assert "faltan activos para 1 escena(s): 2" in err
    assert "scene_02.*" in err
    assert not (root / "runs").exists()


def test_sin_assets_dir_ni_placeholder_exit2(root, capsys):
    p = write_script(root)
    assert asm.run(args_for(p), root=root, now_fn=lambda: T0) == 2
    assert "se requiere --assets-dir" in capsys.readouterr().err


def test_assets_dir_inexistente_exit2(root, capsys):
    p = write_script(root)
    assert asm.run(args_for(p, ["--assets-dir", str(root / "nope")]), root=root,
                   now_fn=lambda: T0) == 2
    assert "no existe o no es carpeta" in capsys.readouterr().err


def test_rate_invalido_exit2(root, capsys):
    p = write_script(root)
    assert asm.run(args_for(p, ["--placeholder-visuals"], **{"--rate": "10"}), root=root,
                   now_fn=lambda: T0) == 2
    assert "--rate invalido" in capsys.readouterr().err


# 3) timestamps ASS y generacion del .ass -------------------------------------------------------
@pytest.mark.parametrize("sec,expected", [
    (0.0, "0:00:00.00"),
    (1.234, "0:00:01.23"),
    (59.999, "0:01:00.00"),
    (3661.24, "1:01:01.24"),
    (-3.0, "0:00:00.00"),
])
def test_fmt_ass_time(sec, expected):
    assert asm.fmt_ass_time(sec) == expected


def test_build_ass_titulo_y_palabras():
    ass = asm.build_ass("mi_script", "SI FUERAS UN AJOLOTE", FAKE_WORDS, 6.0)
    header, *events = ass.splitlines()

    assert header == "[Script Info]"
    assert "PlayResX: 1080" in ass and "PlayResY: 1920" in ass
    # barra fija superior: estilo TopTitle (alineacion 8 = arriba centro) en negrita y caja semitransparente
    assert "Style: TopTitle," in ass
    top_style = next(line for line in ass.splitlines() if line.startswith("Style: TopTitle,"))
    fields = top_style.split(",")
    assert fields[0] == "Style: TopTitle"
    assert fields[7] == "-1"            # Bold
    assert fields[15] == "3"            # BorderStyle 3 = caja opaca/semitransparente
    assert fields[18] == "8"            # Alignment 8 = top-center
    assert "&H8C000000" in top_style   # fondo negro ~45% opaco
    # subtitulos abajo: negrita blanca con borde negro
    words_style = next(line for line in ass.splitlines() if line.startswith("Style: Words,"))
    wfields = words_style.split(",")
    assert wfields[1] == "DejaVu Sans"
    assert wfields[3] == "&H00FFFFFF"  # blanco
    assert wfields[5] == "&H00000000"  # borde negro
    assert wfields[7] == "-1" and wfields[18] == "2"

    dialogues = [line for line in events if line.startswith("Dialogue:")]
    assert dialogues[0] == "Dialogue: 0,0:00:00.00,0:00:06.00,TopTitle,,0,0,0,,SI FUERAS UN AJOLOTE"
    # bloques de 1-2 palabras, sincronizados al centesimo
    assert dialogues[1] == "Dialogue: 0,0:00:00.00,0:00:00.62,Words,,0,0,0,,Si fueras"
    assert dialogues[2] == "Dialogue: 0,0:00:00.62,0:00:01.31,Words,,0,0,0,,un ajolote"
    assert dialogues[3] == "Dialogue: 0,0:00:01.31,0:00:01.90,Words,,0,0,0,,tendrías"
    assert len(dialogues) == 4


def test_group_word_blocks_max_dos_palabras_y_orden():
    blocks = asm.group_word_blocks(list(reversed(FAKE_WORDS)))
    assert [b["start"] for b in blocks] == sorted(b["start"] for b in blocks)
    assert all(len(b["text"].split()) <= 2 for b in blocks)
    assert all(b["end"] > b["start"] for b in blocks)


def test_ass_escapa_llaves_y_saltos():
    assert asm.ass_escape("a{b}\\nc\nd") == "a(b)/nc d"


# 4) limpieza garantizada de data/tmp_media ante fallo de ffmpeg --------------------------------
def test_limpieza_tmp_media_tras_fallo_ffmpeg(root, monkeypatch):
    p = write_script(root)
    tmp_media = root / "data" / "tmp_media" / "si_fueras_animal_test"
    calls = []
    monkeypatch.setattr(asm, "_run_cmd",
                        make_fake_run_cmd(calls=calls, fail_when=lambda cmd: "clip_02.mp4" in cmd))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: list(FAKE_WORDS))

    with pytest.raises(asm.ToolError):
        asm.run(args_for(p, ["--placeholder-visuals"]), root=root, now_fn=lambda: T0)

    assert not tmp_media.exists()
    assert not any(tmp_media.parent.iterdir())
    assert not (root / "runs" / RUN_ID / "render_summary.json").exists()


def test_main_devuelve_3_si_ffmpeg_falla(root, monkeypatch, capsys):
    p = write_script(root)
    monkeypatch.setattr(asm, "run", lambda *a, **k: (_ for _ in ()).throw(asm.ToolError("boom")))
    assert asm.main(["--script", str(p)]) == 3
    assert "ERROR de herramienta" in capsys.readouterr().err


# 5) --dry-run sin tocar disco ni red -----------------------------------------------------------
def test_dry_run_sin_disco_ni_red(root, monkeypatch, capsys):
    p = write_script(root)
    assets = make_assets_dir(root)
    monkeypatch.setattr(asm, "_run_cmd", lambda *a, **k: pytest.fail("ffmpeg prohibido en --dry-run"))
    monkeypatch.setattr(asm, "_tts_synthesize", lambda *a, **k: pytest.fail("red prohibida en --dry-run"))
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: pytest.fail("whisper prohibido en --dry-run"))

    before = sorted(str(x.relative_to(root)) for x in root.rglob("*"))
    assert asm.run(args_for(p, ["--assets-dir", str(assets), "--dry-run"]), root=root,
                   now_fn=lambda: T0) == 0
    after = sorted(str(x.relative_to(root)) for x in root.rglob("*"))
    assert before == after

    out = capsys.readouterr().out
    assert "[dry-run] assets_mode=assets" in out
    assert "[dry-run] activos resueltos=3/3" in out
    assert f"runs/{RUN_ID}/output/si_fueras_animal_test.mp4" in out


def test_dry_run_placeholder_no_crea_tmp(root, monkeypatch, capsys):
    p = write_script(root)
    monkeypatch.setattr(asm, "_run_cmd", lambda *a, **k: pytest.fail("ffmpeg prohibido en --dry-run"))
    assert asm.run(args_for(p, ["--placeholder-visuals", "--dry-run"]), root=root,
                   now_fn=lambda: T0) == 0
    assert "[dry-run] assets_mode=placeholder" in capsys.readouterr().out
    assert not (root / "data").exists()
    assert not (root / "runs").exists()


# 6) corrida completa mockeada: .mp4 + .ass + render_summary.json --------------------------------
def test_corrida_completa_placeholder(root, monkeypatch, capsys):
    p = write_script(root)
    calls = patch_tools(monkeypatch)
    script = storyboard()
    tts_calls = []
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts(tts_calls))

    assert asm.run(args_for(p, ["--placeholder-visuals"]), root=root, now_fn=lambda: T0) == 0

    out_dir = root / "runs" / RUN_ID / "output"
    mp4 = out_dir / "si_fueras_animal_test.mp4"
    ass = out_dir / "si_fueras_animal_test.ass"
    summary_path = root / "runs" / RUN_ID / "render_summary.json"
    assert mp4.is_file() and ass.is_file() and summary_path.is_file()

    import json
    summary = json.loads(summary_path.read_text(encoding="utf-8"))
    assert summary["status"] == "ok"
    assert summary["assets_mode"] == "placeholder"
    assert summary["scene_count"] == 3
    assert summary["voice"] == "es-MX-JorgeNeural"
    assert summary["rate"] == "+10%"
    assert summary["whisper_model"] == "base"
    assert summary["top_title"] == script["topic"].upper()
    assert summary["total_duration_sec"] == pytest.approx(6.0)
    assert [s["scene_index"] for s in summary["scenes"]] == [1, 2, 3]
    assert all(s["audio_duration_sec"] == pytest.approx(2.0) for s in summary["scenes"])
    assert summary["mp4_size_bytes"] == mp4.stat().st_size
    assert summary["command"]["status"] == "ok"
    assert "ass=subs.ass" in summary["command"]["final_ffmpeg"]
    assert "loudnorm=I=-14" in summary["command"]["final_ffmpeg"]
    assert summary["output_ass"].endswith(".ass")

    # 3 escenas con voz -> 3 sintesis TTS, en orden
    assert [c["text"][:10] for c in tts_calls] == [s["voiceover_text"][:10] for s in script["scenes"]]
    assert {c["voice"] for c in tts_calls} == {"es-MX-JorgeNeural"}
    assert {c["rate"] for c in tts_calls} == {"+10%"}

    # el .ass se genera con el titulo y queda quemado
    ass_text = ass.read_text(encoding="utf-8")
    assert "Dialogue: 0,0:00:00.00,0:00:06.00,TopTitle" in ass_text
    assert script["topic"].upper() in ass_text

    # intermedios borrados
    assert not (root / "data" / "tmp_media" / "si_fueras_animal_test").exists()
    # placeholder usa drawtext con indice y on_screen_text
    placeholder_cmds = [c for c in calls if "color=c=0x0B0E14" in " ".join(c[0])]
    assert len(placeholder_cmds) == 3


def test_corrida_completa_assets_zoom_alternado(root, monkeypatch):
    p = write_script(root)
    assets = make_assets_dir(root, indices=(1, 2, 3), kind="png")
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: list(FAKE_WORDS))

    assert asm.run(args_for(p, ["--assets-dir", str(assets)], **{"--top-title": "mi titular"}),
                   root=root, now_fn=lambda: T0) == 0

    import json
    summary = json.loads((root / "runs" / RUN_ID / "render_summary.json").read_text(encoding="utf-8"))
    assert summary["assets_mode"] == "assets"
    assert summary["top_title"] == "MI TITULAR"              # la barra va en mayusculas
    assert [s["asset"] for s in summary["scenes"]] == ["scene_01.png", "scene_02.png", "scene_03.png"]

    zoom = [" ".join(c[0]) for c in calls if "zoompan=" in " ".join(c[0])]
    assert len(zoom) == 3
    # alternado por escena: impar acerca, par aleja
    assert "min(1.1,1.0+0.001*on)" in zoom[0]
    assert "max(1.0,1.1-0.001*on)" in zoom[1]
    assert "min(1.1,1.0+0.001*on)" in zoom[2]
    assert all(f"scale=2160:3840" in c and "crop=2160:3840" in c for c in zoom)


def test_activo_mp4_se_escala_y_recicla_hasta_el_audio(root, monkeypatch):
    scenes = three_scenes()
    scenes[1]["on_screen_text"] = "VIDEO"
    p = write_script(root, storyboard(scenes=scenes))
    assets = make_assets_dir(root, indices=(1, 3), kind="jpg")
    (assets / "scene_02.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: list(FAKE_WORDS))

    assert asm.run(args_for(p, ["--assets-dir", str(assets)]), root=root, now_fn=lambda: T0) == 0
    dash = [" ".join(c[0]) for c in calls]
    video_cmds = [c for c in dash if "-stream_loop" in c]
    assert len(video_cmds) == 1
    assert "scale=1080:1920:force_original_aspect_ratio=increase" in video_cmds[0]
    assert "crop=1080:1920" in video_cmds[0]
    assert "scene_02.mp4" in video_cmds[0]


def test_flag_language_default_es_y_override(root):
    p = write_script(root)
    assert asm.parse_args(["--script", str(p)]).language == "es"
    assert asm.parse_args(["--script", str(p), "--language", "en"]).language == "en"


def test_escena_sin_voz_genera_silencio(root, monkeypatch):
    scenes = three_scenes()
    scenes[1]["voiceover_text"] = ""
    p = write_script(root, storyboard(scenes=scenes))
    tts_calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd())
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts(tts_calls))
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: list(FAKE_WORDS))

    assert asm.run(args_for(p, ["--placeholder-visuals"]), root=root, now_fn=lambda: T0) == 0
    assert len(tts_calls) == 2                                # la escena vacia no va a edge-tts
    import json
    summary = json.loads((root / "runs" / RUN_ID / "render_summary.json").read_text(encoding="utf-8"))
    assert summary["scenes"][1]["audio_duration_sec"] == pytest.approx(2.0)


# --- herramientas reales con modulos falsos (sin red) -----------------------------------------
def test_tts_wrapper_pasa_voz_y_rate(root, monkeypatch):
    captured = {}

    class FakeCommunicate:
        def __init__(self, text, voice, rate):
            captured.update(text=text, voice=voice, rate=rate)

        async def save(self, path):
            Path(path).write_bytes(b"MP3")

    fake_module = type("edge_tts", (), {"Communicate": FakeCommunicate})
    monkeypatch.setitem(sys.modules, "edge_tts", fake_module)

    out = root / "voz.mp3"
    asm._tts_synthesize("hola mundo", "es-MX-JorgeNeural", "+10%", out)
    assert out.is_file()
    assert captured == {"text": "hola mundo", "voice": "es-MX-JorgeNeural", "rate": "+10%"}


def test_tts_wrapper_falla_si_no_hay_archivo(root, monkeypatch):
    class FakeCommunicate:
        def __init__(self, *a, **k):
            pass

        async def save(self, path):
            return None

    monkeypatch.setitem(sys.modules, "edge_tts", type("edge_tts", (), {"Communicate": FakeCommunicate}))
    with pytest.raises(asm.ToolError):
        asm._tts_synthesize("hola", "voz", "+10%", root / "nada.mp3")


def test_whisper_wrapper_cpu_int8_word_timestamps(root, monkeypatch):
    captured = {}

    class Word:
        def __init__(self, w, s, e):
            self.word, self.start, self.end = w, s, e

    class Segment:
        words = [Word(" hola", 0.0, 0.4), Word(" mundo", 0.4, 0.9)]

    class FakeModel:
        def __init__(self, name, device=None, compute_type=None):
            captured.update(name=name, device=device, compute_type=compute_type)

        def transcribe(self, path, word_timestamps=False, language=None):
            captured.update(word_timestamps=word_timestamps, language=language)
            return iter([Segment()]), {"language": language}

    monkeypatch.setitem(sys.modules, "faster_whisper", type("faster_whisper", (), {"WhisperModel": FakeModel}))
    words = asm._whisper_words(root / "master.wav", "base")

    assert captured["device"] == "cpu"
    assert captured["compute_type"] == "int8"
    assert captured["word_timestamps"] is True
    assert captured["language"] == "es"                        # default del contrato

    asm._whisper_words(root / "master.wav", "base", "en")      # --language se propaga
    assert captured["language"] == "en"
    assert [w["word"] for w in words] == [" hola", " mundo"]
    assert words[1]["end"] == pytest.approx(0.9)

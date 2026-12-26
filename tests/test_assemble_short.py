"""Tests de scripts/assemble_short.py. Cero red (conftest bloquea sockets), edge-tts/faster-whisper/ffmpeg mockeados."""
import json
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

# Eventos WordBoundary simulados (relativos al audio crudo de cada escena, ya en segundos)
WORDS_BY_TEXT = {
    "Si fueras un ajolote, tendrías el superpoder biológico más roto.": [
        {"word": "Si", "start": 0.00, "end": 0.22},
        {"word": "fueras", "start": 0.22, "end": 0.50},
        {"word": "un", "start": 0.50, "end": 0.62},
        {"word": "ajolote,", "start": 0.62, "end": 1.10},
    ],
    "Regeneras patas, ojos y hasta neuronas.": [
        {"word": "Regeneras", "start": 0.00, "end": 0.40},
        {"word": "patas,", "start": 0.40, "end": 0.70},
    ],
    "Pero el agua de Xochimilco ya no es agua.": [
        {"word": "Pero", "start": 0.00, "end": 0.20},
    ],
}
ACTIVE_OPEN = "{\\c&H0033E0FF&}"
ACTIVE_CLOSE = "{\\c&H00FFFFFF&}"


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


def fake_tts_boundary(calls=None):
    """edge-tts simulado: devuelve eventos WordBoundary relativos por escena (sin red)."""
    calls = calls if calls is not None else []

    def _synth(text, voice, rate, out_path):
        calls.append({"text": text, "voice": voice, "rate": rate})
        Path(out_path).write_bytes(b"MP3")
        return [dict(w) for w in WORDS_BY_TEXT.get(text, [])]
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
    assert fields[21] == "140"          # MarginV seguro de la barra superior
    assert "&H8C000000" in top_style    # fondo negro ~45% opaco
    # subtitulos en zona segura: bloque de hasta 3 palabras, texto blanco y solo la palabra
    # activa en amarillo via override inline (el estilo NO lleva amarillo)
    words_style = next(line for line in ass.splitlines() if line.startswith("Style: Words,"))
    wfields = words_style.split(",")
    assert wfields[1] == "DejaVu Sans"
    assert wfields[3] == "&H00FFFFFF"   # PrimaryColour blanco: el texto base no brilla
    assert wfields[4] == "&H00FFFFFF"   # blanco para el resto
    assert "&H0033E0FF" not in words_style   # el amarillo vive solo en el override inline
    assert wfields[5] == "&H00000000"   # contorno negro
    assert wfields[7] == "-1" and wfields[18] == "2"
    assert wfields[16] == "8"           # contorno grueso
    assert wfields[21] == "500"         # MarginV zona segura Shorts (480-540)
    assert 480 <= int(wfields[21]) <= 540
    assert f"{{\\c{asm.ASS_ACTIVE_COLOUR}}}" == ACTIVE_OPEN   # &H0033E0FF solo aqui

    dialogues = [line for line in events if line.startswith("Dialogue:")]
    assert dialogues[0] == "Dialogue: 0,0:00:00.00,0:00:06.00,TopTitle,,0,0,0,,SI FUERAS UN AJOLOTE"
    # bloque 1: "Si fueras un" -> 3 eventos, uno por palabra activa, en el mismo bloque
    assert dialogues[1] == ("Dialogue: 0,0:00:00.00,0:00:00.24,Words,,0,0,0,,"
                            f"{ACTIVE_OPEN}Si{ACTIVE_CLOSE} fueras un")
    assert dialogues[2] == ("Dialogue: 0,0:00:00.24,0:00:00.62,Words,,0,0,0,,"
                            f"Si {ACTIVE_OPEN}fueras{ACTIVE_CLOSE} un")
    assert dialogues[3] == ("Dialogue: 0,0:00:00.62,0:00:00.74,Words,,0,0,0,,"
                            f"Si fueras {ACTIVE_OPEN}un{ACTIVE_CLOSE}")
    # bloque 2: "ajolote tendrías" arranca donde empieza la palabra, no reinicia en 0
    assert dialogues[4] == ("Dialogue: 0,0:00:00.74,0:00:01.31,Words,,0,0,0,,"
                            f"{ACTIVE_OPEN}ajolote{ACTIVE_CLOSE} tendrías")
    assert dialogues[5] == ("Dialogue: 0,0:00:01.31,0:00:01.90,Words,,0,0,0,,"
                            f"ajolote {ACTIVE_OPEN}tendrías{ACTIVE_CLOSE}")
    assert len(dialogues) == 6


def test_group_word_blocks_max_tres_palabras_y_orden():
    blocks = asm.group_word_blocks(list(reversed(FAKE_WORDS)))
    assert [b["start"] for b in blocks] == sorted(b["start"] for b in blocks)
    assert all(1 <= len(b["words"]) <= 3 for b in blocks)
    assert all(len(b["text"].split()) <= 3 for b in blocks)
    assert all(b["end"] > b["start"] for b in blocks)


def test_bloque_se_cierra_por_presupuesto_de_18_caracteres():
    words = [
        {"word": "Regeneras", "start": 0.0, "end": 0.4},     # 9
        {"word": "patas", "start": 0.4, "end": 0.7},         # +6 = 15 -> cabe
        {"word": "ojos", "start": 0.7, "end": 1.0},          # +5 = 20 -> no cabe
        {"word": "y", "start": 1.0, "end": 1.1},
    ]
    blocks = asm.group_word_blocks(words)
    assert [b["text"] for b in blocks] == ["Regeneras patas", "ojos y"]
    assert all(len(b["text"]) <= asm.SUBTITLE_MAX_CHARS for b in blocks)
    assert asm.SUBTITLE_MAX_CHARS == 18


def test_palabra_mas_larga_que_18_caracteres_va_sola():
    larga = "electroencefalografista"                     # 23 caracteres > 18
    words = [
        {"word": larga, "start": 0.0, "end": 0.9},
        {"word": "y", "start": 0.9, "end": 1.0},
    ]
    blocks = asm.group_word_blocks(words)
    assert [b["text"] for b in blocks] == [larga, "y"]
    assert blocks[0]["words"][0]["text"] == larga


def test_puntuacion_fuerte_cierra_el_bloque_antes_de_llenarlo():
    words = [
        {"word": "Hola.", "start": 0.0, "end": 0.3},
        {"word": "que", "start": 0.3, "end": 0.4},
        {"word": "tal", "start": 0.4, "end": 0.5},
        {"word": "estas", "start": 0.5, "end": 0.7},
    ]
    blocks = asm.group_word_blocks(words)
    # sin la regla de puntuacion seria ["Hola. que tal", "estas"]
    assert [b["text"] for b in blocks] == ["Hola.", "que tal estas"]


@pytest.mark.parametrize("text,expected", [
    ("Hola.", True),
    ("¿sigues?", True),
    ("¡no!", True),
    ('"fin."', True),
    ("patas,", False),
    ("puntos suspensivos...", True),
    ("hola", False),
    ("", False),
])
def test_word_ends_sentence(text, expected):
    assert asm.word_ends_sentence(text) is expected


def test_mark_sentence_ends_cruza_tokens_sin_puntuacion():
    """edge-tts entrega "hambre" (sin punto) y el guion dice "hambre.": se cruzan en orden."""
    tokens = ["Estás", "con", "hambre", "El", "agua", "te", "llama"]
    words = [{"word": t, "start": i * 0.2, "end": i * 0.2 + 0.2} for i, t in enumerate(tokens)]
    flags = asm.mark_sentence_ends(words, "Estás con hambre. El agua te llama:")
    assert flags == [False, False, True, False, False, False, False]


def test_mark_sentence_ends_tolera_tokens_que_faltan():
    """Si una palabra no aparece en el guion no se desalinea el resto de la marca."""
    words = [{"word": "Estás", "start": 0.0, "end": 0.2},
             {"word": "hambre", "start": 0.2, "end": 0.5},
             {"word": "Sales", "start": 0.5, "end": 0.8}]
    flags = asm.mark_sentence_ends(words, "Estás con hambre. Sales a tierra.")
    assert flags == [False, True, False]


def test_bloque_se_cierra_por_puntuacion_del_guion():
    tokens = ["El", "agua", "llama", "Sales"]
    words = [{"word": t, "start": i * 0.2, "end": i * 0.2 + 0.2} for i, t in enumerate(tokens)]
    # los tokens no traen el punto: el cierre sale del voiceover_text original
    blocks = asm.group_word_blocks(words, punctuation_text="El agua llama. Sales a tierra.")
    assert [b["text"] for b in blocks] == ["El agua llama", "Sales"]


def test_build_ass_cierra_bloque_en_punto_del_guion():
    tokens = ["El", "agua", "llama", "Sales"]
    words = [{"word": t, "start": i * 0.2, "end": i * 0.2 + 0.2} for i, t in enumerate(tokens)]
    ass = asm.build_ass("mi_script", "TITULAR", words, 1.0,
                        punctuation_text="El agua llama. Sales a tierra.")
    assert ass_block_texts(ass) == ["El agua llama", "Sales"]


def ass_block_texts(ass_text):
    """Textos de bloque unicos y consecutivos de un .ass (sin overrides de color)."""
    import re
    out = []
    for line in ass_text.splitlines():
        if ",Words,," not in line:
            continue
        text = re.sub(r"\{[^}]*\}", "", line.split(",,0,0,0,,", 1)[1])
        if not out or out[-1] != text:
            out.append(text)
    return out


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
    assert "loudnorm=I=-14" in summary["command"]["audio_master"]
    assert summary["output_ass"].endswith(".ass")
    assert (out_dir / "master.wav").is_file()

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


def test_clips_de_material_real_llevan_vignette(root, monkeypatch):
    """Con --assets-dir todo clip real (imagen o video) se oscurece en los bordes: contraste del texto."""
    p = write_script(root)
    assets = make_assets_dir(root, indices=(1, 3), kind="png")
    (assets / "scene_02.mp4").write_bytes(b"\x00\x00\x00\x18ftypmp42")
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: list(FAKE_WORDS))

    assert asm.run(args_for(p, ["--assets-dir", str(assets)]), root=root, now_fn=lambda: T0) == 0

    assert asm.VIGNETTE_FILTER == "vignette=PI/5"
    dash = [" ".join(c[0]) for c in calls if c[0][0] == "ffmpeg"]
    clip_cmds = [c for c in dash if "-vf " in c and asm.VIGNETTE_FILTER in c]
    assert len(clip_cmds) == 3                       # 2 imagenes + 1 video, todas con viñeta
    assert sum(1 for c in clip_cmds if "zoompan=" in c) == 2
    assert sum(1 for c in clip_cmds if "-stream_loop" in c) == 1
    # la viñeta va despues del escalado/zoom y antes de fijar el pixel format de salida
    for c in clip_cmds:
        vf = c.split("-vf ", 1)[1].split(" -", 1)[0]
        assert vf.index(asm.VIGNETTE_FILTER) > vf.index("setsar=1")
        assert vf.endswith("format=yuv420p")
    # el filtro se aplica temprano (al clip), no se re-cocina el video ya concatenado
    burn = [c for c in dash if "ass=subs.ass" in c]
    assert len(burn) == 1 and "vignette" not in burn[0]


def test_placeholder_visuals_no_lleva_vignette(root, monkeypatch):
    """Las tarjetas placeholder ya son oscuras: la viñeta solo aplica a material real."""
    p = write_script(root)
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: list(FAKE_WORDS))

    assert asm.run(args_for(p, ["--placeholder-visuals"]), root=root, now_fn=lambda: T0) == 0
    assert not any("vignette" in " ".join(c[0]) for c in calls)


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
def test_tts_wrapper_pasa_voz_rate_y_wordboundary(root, monkeypatch):
    captured = {}

    class FakeCommunicate:
        def __init__(self, text, voice, rate, boundary=None):
            captured.update(text=text, voice=voice, rate=rate, boundary=boundary)

        async def stream(self):
            yield {"type": "audio", "data": b"ID3-audio"}
            yield {"type": "WordBoundary", "offset": 0, "duration": 2400000, "text": "Hola"}
            yield {"type": "audio", "data": b"-rest"}
            yield {"type": "WordBoundary", "offset": 2500000, "duration": 3000000, "text": " mundo"}

    fake_module = type("edge_tts", (), {"Communicate": FakeCommunicate})
    monkeypatch.setitem(sys.modules, "edge_tts", fake_module)

    out = root / "voz.mp3"
    words = asm._tts_synthesize("hola mundo", "es-MX-JorgeNeural", "+10%", out)
    assert out.is_file()
    assert captured == {"text": "hola mundo", "voice": "es-MX-JorgeNeural", "rate": "+10%",
                        "boundary": "WordBoundary"}
    assert out.read_bytes() == b"ID3-audio-rest"
    # ticks de 100ns -> segundos (dividido entre 10_000_000)
    assert len(words) == 2
    assert words[0]["word"] == "Hola"
    assert words[0]["start"] == pytest.approx(0.0)
    assert words[0]["end"] == pytest.approx(0.24)
    assert words[1]["word"] == "mundo"             # espacio recortado, texto real de edge-tts
    assert words[1]["start"] == pytest.approx(0.25)
    assert words[1]["end"] == pytest.approx(0.55)


def test_tts_wrapper_falla_si_no_hay_archivo(root, monkeypatch):
    class FakeCommunicate:
        def __init__(self, *a, **k):
            pass

        async def stream(self):
            if False:
                yield {}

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


# --- WordBoundary de edge-tts: subtitulos exactos sin Whisper ----------------------------------
def test_wordboundary_sin_whisper_offsets_por_escena(root, monkeypatch):
    import json
    p = write_script(root)
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd())
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts_boundary())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: pytest.fail("whisper no debe llamarse con WordBoundary"))

    assert asm.run(args_for(p, ["--placeholder-visuals"]), root=root, now_fn=lambda: T0) == 0

    summary = json.loads((root / "runs" / RUN_ID / "render_summary.json").read_text(encoding="utf-8"))
    assert summary["subtitles"]["word_source"] == "edge-tts-wordboundary"
    assert summary["subtitles"]["whisper_fallback"] is False
    assert summary["subtitles"]["words"] == 7

    ass = (root / "runs" / RUN_ID / "output" / "si_fueras_animal_test.ass").read_text(encoding="utf-8")
    # ortografia exacta del guion (edge-tts devuelve la palabra tal cual, con su coma)
    assert "ajolote," in ass and "patas," in ass
    # bloque "Regeneras patas," de la escena 2: offset acumulado 2.0s (duracion real de la escena 1)
    assert ("Dialogue: 0,0:00:02.00,0:00:02.40,Words,,0,0,0,,"
            f"{ACTIVE_OPEN}Regeneras{ACTIVE_CLOSE} patas,") in ass
    # escena 3 arranca en 4.0s -> "Pero" activo de 4.00 a 4.20
    assert ("Dialogue: 0,0:00:04.00,0:00:04.20,Words,,0,0,0,,"
            f"{ACTIVE_OPEN}Pero{ACTIVE_CLOSE}") in ass


def test_run_cierra_bloque_en_el_punto_del_voiceover(root, monkeypatch):
    """En la corrida real los tokens de edge-tts vienen sin punto: el bloque cierra con el guion."""
    scenes = three_scenes()
    scenes[0]["voiceover_text"] = "El agua llama. Sales a tierra."
    p = write_script(root, storyboard(scenes=scenes))
    tokens = ["El", "agua", "llama", "Sales"]

    def tts(text, voice, rate, out_path):
        Path(out_path).write_bytes(b"MP3")
        if text != scenes[0]["voiceover_text"]:
            return []
        return [{"word": t, "start": i * 0.2, "end": i * 0.2 + 0.2} for i, t in enumerate(tokens)]

    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd())
    monkeypatch.setattr(asm, "_tts_synthesize", tts)
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: pytest.fail("no debe llamarse"))

    assert asm.run(args_for(p, ["--export-timing-only"]), root=root, now_fn=lambda: T0) == 0
    ass = (root / "runs" / RUN_ID / "output" / "si_fueras_animal_test.ass").read_text(encoding="utf-8")
    assert ass_block_texts(ass) == ["El agua llama", "Sales"]


def test_fallback_a_whisper_cuando_no_hay_wordboundary(root, monkeypatch):
    import json
    p = write_script(root)
    whisper_calls = []

    def whisper(master, model, language="es"):
        whisper_calls.append((str(master), model, language))
        return list(FAKE_WORDS)

    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd())
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts())          # 0 eventos WordBoundary
    monkeypatch.setattr(asm, "_whisper_words", whisper)

    assert asm.run(args_for(p, ["--placeholder-visuals"]), root=root, now_fn=lambda: T0) == 0

    assert len(whisper_calls) == 1
    assert whisper_calls[0][0].endswith("master.wav")
    summary = json.loads((root / "runs" / RUN_ID / "render_summary.json").read_text(encoding="utf-8"))
    assert summary["subtitles"]["word_source"] == "faster-whisper"
    assert summary["subtitles"]["whisper_fallback"] is True
    assert summary["subtitles"]["words"] == len(FAKE_WORDS)

    ass = (root / "runs" / RUN_ID / "output" / "si_fueras_animal_test.ass").read_text(encoding="utf-8")
    assert f"{ACTIVE_OPEN}Si{ACTIVE_CLOSE} fueras un" in ass


def test_trim_silence_solo_recorta_el_final(root, monkeypatch):
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    asm.trim_silence(root / "in.mp3", root / "out.wav")
    cmd = calls[0][0]
    af = cmd[cmd.index("-af") + 1]
    assert af == "areverse,silenceremove=start_periods=1:start_silence=0.05:start_threshold=-45dB,areverse"
    assert not af.startswith("silenceremove")        # no recorta el silencio inicial


def test_trim_to_word_end_corta_exacto_sin_mover_el_inicio(root, monkeypatch):
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    asm.trim_to_word_end(root / "in.mp3", root / "out.wav", 1.22)
    cmd = calls[0][0]
    af = cmd[cmd.index("-af") + 1]
    assert af == "atrim=start=0:end=1.220"           # inicio intacto, final determinista
    assert "silenceremove" not in af and "areverse" not in af
    assert cmd[cmd.index("-ac") + 1] == "1"
    assert cmd[cmd.index("-ar") + 1] == "48000"
    assert Path(cmd[-1]).name == "out.wav"


def test_trim_to_word_end_rechaza_fin_invalido(root):
    with pytest.raises(asm.ToolError):
        asm.trim_to_word_end(root / "a.mp3", root / "b.wav", 0.0)


def test_recorte_determinista_cuando_hay_wordboundary(root, monkeypatch):
    """Con WordBoundary el final de cada escena es max_word_end + 0.12s, sin silenceremove."""
    p = write_script(root)
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts_boundary())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: pytest.fail("whisper no debe llamarse"))

    assert asm.run(args_for(p, ["--export-timing-only"]), root=root, now_fn=lambda: T0) == 0

    trims = [c[0] for c in calls if c[0][0] == "ffmpeg" and "-af" in c[0] and "atrim=" in c[0][c[0].index("-af") + 1]]
    ends = [c[c.index("-af") + 1] for c in trims]
    assert ends == [
        f"atrim=start=0:end={1.10 + 0.12:.3f}",      # escena 1: ultima palabra "ajolote," 1.10s
        f"atrim=start=0:end={0.70 + 0.12:.3f}",      # escena 2: "patas," 0.70s
        f"atrim=start=0:end={0.20 + 0.12:.3f}",      # escena 3: "Pero" 0.20s
    ]
    assert asm.TAIL_PAD_SEC == 0.12
    # el fallback de silencio no se usa cuando hay WordBoundary
    assert not any("silenceremove" in " ".join(c[0]) for c in calls)


def test_silenceremove_solo_como_fallback_sin_wordboundary(root, monkeypatch):
    p = write_script(root)
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts())        # 0 eventos WordBoundary
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: list(FAKE_WORDS))

    assert asm.run(args_for(p, ["--placeholder-visuals"]), root=root, now_fn=lambda: T0) == 0

    dashes = [" ".join(c[0]) for c in calls if c[0][0] == "ffmpeg"]
    assert not any("atrim=" in d for d in dashes)                  # sin recorte determinista
    assert sum(1 for d in dashes if "areverse" in d) == 3          # una por escena, fallback


# --- puente Audio-First: --export-timing-only -------------------------------------------------
def test_export_timing_only_genera_manifest_sin_video(root, monkeypatch, capsys):
    import json
    p = write_script(root)
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts_boundary())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: pytest.fail("whisper no debe llamarse"))

    assert asm.run(args_for(p, ["--export-timing-only"]), root=root, now_fn=lambda: T0) == 0

    manifest_path = root / "runs" / RUN_ID / "timing_manifest.json"
    assert manifest_path.is_file()
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))

    assert manifest["script_id"] == "si_fueras_animal_test"
    assert manifest["fps"] == 30
    assert manifest["total_duration_sec"] == pytest.approx(6.0)
    assert manifest["total_frames"] == 180
    assert Path(manifest["master_audio_path"]).name == "master.wav"
    assert Path(manifest["ass_path"]).name == "si_fueras_animal_test.ass"
    assert (root / manifest["master_audio_path"]).is_file()
    assert (root / manifest["ass_path"]).is_file()

    scenes = manifest["scenes"]
    assert [s["scene_index"] for s in scenes] == [1, 2, 3]
    s1, s2, s3 = scenes
    assert s1["expected_asset_filename"] == "scene_01.mp4"
    assert s2["expected_asset_filename"] == "scene_02.mp4"
    assert s3["expected_asset_filename"] == "scene_03.mp4"
    # 2.0s por escena (ffprobe simulado) -> 60 frames a 30fps
    assert s1["start_sec"] == pytest.approx(0.0) and s1["end_sec"] == pytest.approx(2.0)
    assert s1["duration_sec"] == pytest.approx(2.0) and s1["frames"] == 60
    assert s2["start_sec"] == pytest.approx(2.0) and s2["frames"] == 60
    assert s3["start_sec"] == pytest.approx(4.0) and s3["end_sec"] == pytest.approx(6.0)
    assert sum(s["frames"] for s in scenes) == manifest["total_frames"]

    script = storyboard()
    assert s1["voiceover_text"] == script["scenes"][0]["voiceover_text"]
    assert s1["on_screen_text"] == "SUPERPODER BIOLÓGICO"
    assert s1["visual_prompt"] == "ajolote low-poly"
    assert s1["audio_sfx"] == "burbuja"
    assert s1["camera_or_transition"] == "zoom rápido"
    assert s2["on_screen_text"] == ""
    assert s2["audio_sfx"] == ""

    # word_timings por escena, con el offset de escena ya aplicado
    assert s1["word_timings"] == [
        {"word": "Si", "start_sec": 0.0, "end_sec": 0.22},
        {"word": "fueras", "start_sec": 0.22, "end_sec": 0.5},
        {"word": "un", "start_sec": 0.5, "end_sec": 0.62},
        {"word": "ajolote,", "start_sec": 0.62, "end_sec": 1.1},
    ]
    assert s2["word_timings"][0] == {"word": "Regeneras", "start_sec": 2.0, "end_sec": 2.4}
    assert s3["word_timings"] == [{"word": "Pero", "start_sec": 4.0, "end_sec": 4.2}]

    # no se renderiza video ni se exige --assets-dir
    out_dir = root / "runs" / RUN_ID / "output"
    assert not (out_dir / "si_fueras_animal_test.mp4").exists()
    assert not (root / "runs" / RUN_ID / "render_summary.json").exists()
    assert not any("zoompan" in " ".join(c[0]) or "0x0B0E14" in " ".join(c[0]) for c in calls)

    out = capsys.readouterr().out
    assert "timing_manifest.json" in out
    assert "[ok]" in out


def test_export_timing_only_dry_run_sin_disco(root, monkeypatch, capsys):
    p = write_script(root)
    monkeypatch.setattr(asm, "_run_cmd", lambda *a, **k: pytest.fail("ffmpeg prohibido en --dry-run"))
    monkeypatch.setattr(asm, "_tts_synthesize", lambda *a, **k: pytest.fail("red prohibida en --dry-run"))
    assert asm.run(args_for(p, ["--export-timing-only", "--dry-run"]), root=root,
                   now_fn=lambda: T0) == 0
    out = capsys.readouterr().out
    assert "[dry-run] assets_mode=timing_only" in out
    assert f"[dry-run] manifiesto: runs/{RUN_ID}/timing_manifest.json" in out
    assert not (root / "runs").exists()


def test_export_timing_only_usa_whisper_si_no_hay_wordboundary(root, monkeypatch):
    import json
    p = write_script(root)
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd())
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: list(FAKE_WORDS))

    assert asm.run(args_for(p, ["--export-timing-only"]), root=root, now_fn=lambda: T0) == 0
    manifest = json.loads((root / "runs" / RUN_ID / "timing_manifest.json").read_text(encoding="utf-8"))
    # las palabras de whisper (globales 0-1.9s) se reparten en la primera escena (0-2s)
    assert [w["word"] for w in manifest["scenes"][0]["word_timings"]] == ["Si", "fueras", "un", "ajolote", "tendrías"]
    assert manifest["scenes"][1]["word_timings"] == []
    assert manifest["scenes"][2]["word_timings"] == []


# --- acabado de audio: --bgm -------------------------------------------------------------------
def test_bgm_mezcla_bajo_la_voz_con_fades_balance_y_limitador(root, monkeypatch):
    """Contrato nuevo: cama a -18 dB con amix normalize=0 (balance real), fade-in/out y limitador."""
    import json
    p = write_script(root)
    bgm = root / "musica.mp3"
    bgm.write_bytes(b"MP3")
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts_boundary())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: pytest.fail("whisper no debe llamarse"))

    assert asm.run(args_for(p, ["--placeholder-visuals", "--bgm", str(bgm)]), root=root,
                   now_fn=lambda: T0) == 0

    mixes = [c[0] for c in calls
             if c[0][0] == "ffmpeg" and "-filter_complex" in c[0] and "amix" in " ".join(c[0])]
    assert len(mixes) == 1
    cmd = mixes[0]
    # sin -stream_loop: el loop se hace con acrossfade (corte suave) o, si la pista cubre el video,
    # con un unico atrim; el fake de ffprobe dice 6.0s de BGM para 6.0s de video.
    assert "-stream_loop" not in cmd
    assert str(bgm.resolve()) in cmd
    fc = cmd[cmd.index("-filter_complex") + 1]
    assert "atrim=0:6.000" in fc
    assert "asplit" not in fc and "acrossfade" not in fc
    assert "volume=-18.0dB" in fc                       # balance real voz/BGM con normalize=0
    assert "amix=inputs=2:duration=first:normalize=0" in fc   # la voz no se atenua -6 dB
    assert "afade=t=in:st=0:d=0.800" in fc              # entrada suave
    assert "afade=t=out:st=3.500:d=2.500" in fc         # total 6.0s - 2.5s de fade-out
    assert "loudnorm=I=-14" in fc                       # una sola normalizacion, en el master
    assert asm.BGM_LIMITER == "alimiter=limit=-1dB" and asm.BGM_LIMITER in fc

    summary = json.loads((root / "runs" / RUN_ID / "render_summary.json").read_text(encoding="utf-8"))
    assert summary["bgm"] == str(bgm.resolve())
    assert summary["bgm_volume_db"] == pytest.approx(-18.0)
    assert (root / "runs" / RUN_ID / "output" / "master.wav").is_file()


def test_bgm_loop_con_acrossfade_cuando_la_pista_es_mas_corta():
    """Si la BGM no cubre el video se extiende por loop con crossfade, nunca con un corte seco."""
    assert asm.bgm_loop_count(2.0, 6.0) == 5        # 5*2 - 4*0.75 = 7.0s >= 6.0s
    assert asm.bgm_loop_count(10.0, 6.0) == 1       # la pista ya cubre el video
    assert asm.BGM_LOOP_CROSSFADE_SEC == 0.75

    fc = asm.bgm_mix_filtergraph(6.0, 2.0, -18.0)
    assert "[1:a]asplit=5" in fc
    assert fc.count("acrossfade=d=0.750:c1=tri:c2=tri") == 4   # 5 copias -> 4 crossfades
    assert "atrim=0:6.000,asetpts=N/SR/TB[bgbed]" in fc        # recorte determinista al total
    assert "volume=-18.0dB" in fc and asm.BGM_LIMITER in fc
    assert "loudnorm" in fc

    largo = asm.bgm_mix_filtergraph(6.0, 10.0, -18.0)
    assert "asplit" not in largo and "acrossfade" not in largo
    assert largo.count("atrim=0:6.000") == 1


def test_bgm_loop_count_rechaza_duracion_invalida():
    with pytest.raises(asm.ToolError):
        asm.bgm_loop_count(0.0, 6.0)


def test_bgm_sin_renormalizar_en_reuse_run():
    """En --reuse-run el master ya viene a -14 LUFS: se mezcla sin volver a normalizar."""
    fc = asm.bgm_mix_filtergraph(6.0, 2.0, -18.0, apply_loudnorm=False)
    assert "loudnorm" not in fc
    assert asm.BGM_LIMITER in fc and "normalize=0" in fc


def test_bgm_volume_db_personalizado_y_sin_bgm_solo_loudnorm(root, monkeypatch, capsys):
    p = write_script(root)
    bgm = root / "musica.wav"
    bgm.write_bytes(b"RIFF")
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts_boundary())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: pytest.fail("whisper no debe llamarse"))

    assert asm.run(args_for(p, ["--export-timing-only", "--bgm", str(bgm),
                                "--bgm-volume-db", "-18"]), root=root, now_fn=lambda: T0) == 0
    mixes = [c[0] for c in calls if "-filter_complex" in c[0]]
    assert len(mixes) == 1
    assert "volume=-18.0dB" in mixes[0][mixes[0].index("-filter_complex") + 1]

    calls.clear()
    assert asm.run(args_for(p, ["--export-timing-only"]), root=root, now_fn=lambda: T0) == 0
    plain = [c[0] for c in calls if "master_norm.wav" in " ".join(c[0])]
    assert len(plain) == 1
    assert "-filter_complex" not in plain[0]
    assert plain[0][plain[0].index("-af") + 1] == asm.LOUDNORM


def test_bgm_inexistente_exit2(root, capsys):
    p = write_script(root)
    assert asm.run(args_for(p, ["--placeholder-visuals", "--bgm", str(root / "no_existe.mp3")]),
                   root=root, now_fn=lambda: T0) == 2
    assert "--bgm no existe" in capsys.readouterr().err


def test_bgm_volume_positivo_exit2(root, capsys):
    p = write_script(root)
    bgm = root / "musica.mp3"
    bgm.write_bytes(b"MP3")
    assert asm.run(args_for(p, ["--placeholder-visuals", "--bgm", str(bgm),
                                "--bgm-volume-db", "3"]), root=root, now_fn=lambda: T0) == 2
    assert "--bgm-volume-db debe ser <= 0" in capsys.readouterr().err


# --- reutilizacion de un run ya renderizado: --reuse-run ---------------------------------------
REUSE_RUN_ID = "render_20261220T120000Z"
REUSE_SCRIPT_ID = "si_fueras_animal_test"


def build_reuse_run(root, *, scene_count=3, dur=2.0, kind="mp4", script_id=REUSE_SCRIPT_ID,
                    ass_name=None, master=True):
    """Materializa un run_dir YA renderizado (manifiesto + master.wav + .ass + assets_3d)."""
    import json
    run_dir = root / "runs" / REUSE_RUN_ID
    (run_dir / "output").mkdir(parents=True, exist_ok=True)
    (run_dir / "assets_3d").mkdir(parents=True, exist_ok=True)
    scenes = []
    cursor = 0.0
    for i in range(1, scene_count + 1):
        scenes.append({
            "scene_index": i,
            "expected_asset_filename": f"scene_{i:02d}.{kind}",
            "start_sec": round(cursor, 3),
            "end_sec": round(cursor + dur, 3),
            "duration_sec": dur,
            "frames": int(round(dur * 30)),
            "voiceover_text": f"escena {i}",
            "on_screen_text": f"ESCENA {i}",
        })
        cursor += dur
        (run_dir / "assets_3d" / f"scene_{i:02d}.{kind}").write_bytes(b"FAKE")
    manifest = {
        "script_id": script_id,
        "fps": 30,
        "total_duration_sec": round(cursor, 3),
        "total_frames": int(round(cursor * 30)),
        "master_audio_path": f"runs/{REUSE_RUN_ID}/output/master.wav",
        "ass_path": f"runs/{REUSE_RUN_ID}/output/{ass_name or script_id}.ass",
        "scenes": scenes,
    }
    (run_dir / "timing_manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    if master:
        (run_dir / "output" / "master.wav").write_bytes(b"WAV")
    (run_dir / "output" / (ass_name or f"{script_id}.ass")).write_bytes(b"[Script Info]\n")
    return run_dir, manifest


def reuse_args(run_dir, flags=None, **over):
    argv = ["--reuse-run", str(run_dir)] + (flags or [])
    for k, v in over.items():
        if isinstance(v, bool):
            if v:
                argv.append(k)
        else:
            argv += [k, str(v)]
    return asm.parse_args(argv)


def patch_no_tts(monkeypatch):
    """Prohibe Edge TTS y whisper: en --reuse-run no deben tocarse."""
    monkeypatch.setattr(asm, "_tts_synthesize",
                        lambda *a, **k: pytest.fail("Edge TTS prohibido en --reuse-run"))
    monkeypatch.setattr(asm, "_whisper_words",
                        lambda *a, **k: pytest.fail("whisper prohibido en --reuse-run"))


def test_parse_args_reuse_run_output_name_y_script_opcional():
    args = asm.parse_args(["--reuse-run", "runs/render_X", "--output-name", "x_bgm.mp4",
                           "--bgm", "musica.mp3"])
    assert args.reuse_run == "runs/render_X"
    assert args.output_name == "x_bgm.mp4"
    assert args.script is None          # --script ya no es obligatorio
    assert args.assets_dir is None
    assert asm.parse_args(["--script", "s.json"]).reuse_run is None


def test_sin_script_ni_reuse_run_exit2(root, capsys):
    assert asm.run(asm.parse_args([]), root=root, now_fn=lambda: T0) == 2
    assert "se requiere --script" in capsys.readouterr().err
    assert not (root / "runs").exists()


def test_reuse_run_ensambla_sin_tts_ni_run_id_nuevo(root, monkeypatch, capsys):
    run_dir, manifest = build_reuse_run(root)
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    patch_no_tts(monkeypatch)

    assert asm.run(reuse_args("runs/" + REUSE_RUN_ID), root=root, now_fn=lambda: T0) == 0

    out = run_dir / "output" / f"{REUSE_SCRIPT_ID}.mp4"
    assert out.is_file()
    # no se crea un run_id nuevo: runs/ solo contiene el run reutilizado
    assert [d.name for d in (root / "runs").iterdir()] == [REUSE_RUN_ID]
    # los intermedios se limpian siempre (el directorio hoja tmp_media/reuse_<id> desaparece)
    tmp_parent = root / "data" / "tmp_media"
    assert not tmp_parent.exists() or list(tmp_parent.iterdir()) == []

    # clips en el orden EXACTO del manifiesto y con su duracion declarada
    clip_cmds = [c[0] for c in calls if c[0][0] == "ffmpeg" and "clip_" in " ".join(c[0])]
    assert [Path(c[-1]).name for c in clip_cmds] == ["clip_01.mp4", "clip_02.mp4", "clip_03.mp4"]
    assert [c[c.index("-t") + 1] for c in clip_cmds] == ["2.000", "2.000", "2.000"]
    # los assets salen de assets_3d del run por defecto
    for c, idx in zip(clip_cmds, (1, 2, 3)):
        assert str(run_dir / "assets_3d" / f"scene_{idx:02d}.mp4") in c

    # ni Edge TTS ni loudnorm: el master reutilizado ya venia normalizado y el .ass no se toca
    assert not any("loudnorm" in " ".join(c[0]) for c in calls)
    mux = next(c[0] for c in calls if "-movflags" in c[0] and "+faststart" in c[0])
    assert mux[mux.index("-i") + 1] == "concat.mp4"
    assert mux[mux.index("-i", mux.index("-i") + 1) + 1] == "master_norm.wav"
    assert mux[mux.index("-vf") + 1].startswith("ass=subs.ass")
    assert Path(mux[-1]).name == f"{REUSE_SCRIPT_ID}.mp4"

    summary = json.loads((run_dir / "reuse_summary.json").read_text(encoding="utf-8"))
    assert summary["mode"] == "reuse-run"
    assert summary["edge_tts_invoked"] is False
    assert summary["new_run_id"] is None
    assert Path(summary["reused"]["master_wav"]).name == "master.wav"
    assert Path(summary["reused"]["ass"]).name == f"{REUSE_SCRIPT_ID}.ass"
    assert summary["scene_count"] == 3
    assert summary["manifest_duration_sec"] == pytest.approx(6.0)
    assert summary["output_mp4"].endswith(f"{REUSE_SCRIPT_ID}.mp4")
    assert summary["commands"]["audio_master"] is None       # sin --bgm no hay paso de mezcla
    assert "sin Edge TTS" in capsys.readouterr().out


def test_reuse_run_usa_master_y_ass_del_manifiesto(root, monkeypatch):
    """Los caminos del manifiesto mandan: si apuntan a otro .ass, se usa ese."""
    run_dir, _ = build_reuse_run(root, ass_name="otro_nombre.ass")
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    patch_no_tts(monkeypatch)

    assert asm.run(reuse_args(run_dir), root=root, now_fn=lambda: T0) == 0
    summary = json.loads((run_dir / "reuse_summary.json").read_text(encoding="utf-8"))
    assert Path(summary["reused"]["ass"]).name == "otro_nombre.ass"
    assert (run_dir / "output" / f"{REUSE_SCRIPT_ID}.mp4").is_file()


def test_reuse_run_output_name_no_sobrescribe_el_render_previo(root, monkeypatch):
    run_dir, _ = build_reuse_run(root)
    previo = run_dir / "output" / f"{REUSE_SCRIPT_ID}.mp4"
    previo.write_bytes(b"RENDER_PREVIO")
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd())
    patch_no_tts(monkeypatch)

    args = reuse_args(run_dir, ["--output-name", "short_bgm.mp4"])
    assert asm.run(args, root=root, now_fn=lambda: T0) == 0
    assert previo.read_bytes() == b"RENDER_PREVIO"                  # intacto
    assert (run_dir / "output" / "short_bgm.mp4").is_file()
    summary = json.loads((run_dir / "reuse_summary.json").read_text(encoding="utf-8"))
    assert summary["output_name"] == "short_bgm.mp4"


def test_reuse_run_con_bgm_mezcla_sobre_el_master_sin_renormalizar(root, monkeypatch):
    run_dir, _ = build_reuse_run(root)
    bgm = root / "tema.mp3"
    bgm.write_bytes(b"MP3")
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    patch_no_tts(monkeypatch)

    args = reuse_args(run_dir, ["--bgm", str(bgm), "--bgm-volume-db", "-18"])
    assert asm.run(args, root=root, now_fn=lambda: T0) == 0

    mixes = [c[0] for c in calls if "-filter_complex" in c[0] and "amix" in " ".join(c[0])]
    assert len(mixes) == 1
    fc = mixes[0][mixes[0].index("-filter_complex") + 1]
    assert "volume=-18.0dB" in fc and "normalize=0" in fc
    assert "loudnorm" not in fc                     # NO se renormaliza un master ya a -14 LUFS
    assert asm.BGM_LIMITER in fc
    assert "afade=t=out:st=3.500:d=2.500" in fc     # mismo fade-out de 2.5s que el pipeline
    summary = json.loads((run_dir / "reuse_summary.json").read_text(encoding="utf-8"))
    assert summary["bgm_loudnorm"] is False
    assert summary["bgm_volume_db"] == pytest.approx(-18.0)
    assert "amix" in summary["commands"]["audio_master"]


def test_reuse_run_dry_run_no_escribe_nada(root, monkeypatch, capsys):
    run_dir, _ = build_reuse_run(root)
    monkeypatch.setattr(asm, "_run_cmd", lambda *a, **k: pytest.fail("ffmpeg prohibido en --dry-run"))
    patch_no_tts(monkeypatch)

    assert asm.run(reuse_args(run_dir, ["--dry-run"]), root=root, now_fn=lambda: T0) == 0
    out = capsys.readouterr().out
    assert "[dry-run] modo=reuse-run" in out
    assert "edge-tts: NO se invoca" in out
    assert not (run_dir / "output" / f"{REUSE_SCRIPT_ID}.mp4").exists()
    assert not (run_dir / "reuse_summary.json").exists()
    assert not (root / "data").exists()


def test_reuse_run_sin_manifiesto_exit2(root, capsys):
    (root / "runs" / REUSE_RUN_ID).mkdir(parents=True)
    assert asm.run(reuse_args("runs/" + REUSE_RUN_ID), root=root, now_fn=lambda: T0) == 2
    assert "no tiene timing_manifest.json" in capsys.readouterr().err


def test_reuse_run_inexistente_exit2(root, capsys):
    assert asm.run(reuse_args("runs/no_existe"), root=root, now_fn=lambda: T0) == 2
    assert "no existe o no es carpeta" in capsys.readouterr().err


def test_reuse_run_sin_master_exit2(root, capsys):
    build_reuse_run(root, master=False)
    assert asm.run(reuse_args("runs/" + REUSE_RUN_ID), root=root, now_fn=lambda: T0) == 2
    assert "no encuentra output/master.wav" in capsys.readouterr().err


def test_reuse_run_activos_faltantes_exit2(root, capsys):
    run_dir, _ = build_reuse_run(root)
    (run_dir / "assets_3d" / "scene_02.mp4").unlink()
    assert asm.run(reuse_args(run_dir), root=root, now_fn=lambda: T0) == 2
    err = capsys.readouterr().err
    assert "faltan activos para 1 escena(s): 2" in err


def test_reuse_run_assets_dir_inexistente_exit2(root, capsys):
    run_dir, _ = build_reuse_run(root)
    assert asm.run(reuse_args(run_dir, ["--assets-dir", str(root / "nope")]), root=root,
                   now_fn=lambda: T0) == 2
    assert "la carpeta de activos no existe" in capsys.readouterr().err


def test_reuse_run_output_name_invalido_exit2(root, capsys):
    run_dir, _ = build_reuse_run(root)
    assert asm.run(reuse_args(run_dir, ["--output-name", "../fuera.mp4"]), root=root,
                   now_fn=lambda: T0) == 2
    assert "--output-name debe ser un nombre de archivo .mp4" in capsys.readouterr().err


def test_reuse_run_acepta_png_como_activo(root, monkeypatch):
    """Los activos pueden ser imagenes: se construyen con zoompan + vignette igual que el pipeline."""
    run_dir, _ = build_reuse_run(root, kind="png")
    calls = []
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd(calls=calls))
    patch_no_tts(monkeypatch)

    assert asm.run(reuse_args(run_dir), root=root, now_fn=lambda: T0) == 0
    vfs = [c[0][c[0].index("-vf") + 1] for c in calls
           if c[0][0] == "ffmpeg" and "clip_" in " ".join(c[0])]
    assert len(vfs) == 3
    assert all("zoompan" in v and asm.VIGNETTE_FILTER in v for v in vfs)


# --- integracion con el orquestador: render_run_batch.py --assemble ----------------------------
def test_render_run_batch_assemble_invoca_reuse_run(monkeypatch, tmp_path):
    import render_run_batch as rrb
    captured = {}

    def fake_run(cmd, *a, **k):
        captured["cmd"] = [str(c) for c in cmd]
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(rrb.subprocess, "run", fake_run)
    run_dir = tmp_path / "runs" / "render_X"
    run_dir.mkdir(parents=True)
    args = rrb.parse_args(["--run-dir", str(run_dir), "--assemble", "--bgm", "musica.mp3",
                           "--output-name", "x_bgm.mp4"])

    assert rrb._run_assemble(run_dir, "si_fueras_animal_test", args) == 0
    cmd = captured["cmd"]
    assert cmd[1].endswith("assemble_short.py")
    assert cmd[cmd.index("--reuse-run") + 1] == str(run_dir)          # sin regenerar Edge TTS
    assert cmd[cmd.index("--assets-dir") + 1] == str(run_dir / "assets_3d")
    assert "--script" not in cmd
    assert cmd[cmd.index("--output-name") + 1] == "x_bgm.mp4"
    assert "--bgm" in cmd


def test_render_run_batch_assemble_ignora_top_title_y_script(monkeypatch, capsys, tmp_path):
    import render_run_batch as rrb
    monkeypatch.setattr(rrb.subprocess, "run",
                        lambda cmd, *a, **k: subprocess.CompletedProcess(cmd, 0))
    run_dir = tmp_path / "runs" / "render_X"
    run_dir.mkdir(parents=True)
    args = rrb.parse_args(["--run-dir", str(run_dir), "--assemble",
                           "--top-title", "MI TITULAR", "--script", "s.json"])
    assert rrb._run_assemble(run_dir, None, args) == 0
    out = capsys.readouterr().out
    assert "--top-title se ignora" in out
    assert "--script se ignora" in out


# --- resumen por archivo de salida + rutas POSIX del manifiesto --------------------------------
def test_reuse_run_guarda_resumen_por_archivo_de_salida(root, monkeypatch):
    run_dir, _ = build_reuse_run(root)
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd())
    patch_no_tts(monkeypatch)

    for name in ("uno.mp4", "dos.mp4"):
        assert asm.run(reuse_args(run_dir, ["--output-name", name]), root=root,
                       now_fn=lambda: T0) == 0

    uno = json.loads((run_dir / "reuse_summary_uno.json").read_text(encoding="utf-8"))
    dos = json.loads((run_dir / "reuse_summary_dos.json").read_text(encoding="utf-8"))
    assert uno["output_name"] == "uno.mp4"
    assert dos["output_name"] == "dos.mp4"
    # compatibilidad hacia atras: la copia canonica refleja el ultimo ensamblado
    legacy = json.loads((run_dir / "reuse_summary.json").read_text(encoding="utf-8"))
    assert legacy["output_name"] == "dos.mp4"


def test_export_timing_only_escribe_rutas_posix(root, monkeypatch):
    p = write_script(root)
    monkeypatch.setattr(asm, "_run_cmd", make_fake_run_cmd())
    monkeypatch.setattr(asm, "_tts_synthesize", fake_tts_boundary())
    monkeypatch.setattr(asm, "_whisper_words", lambda *a, **k: pytest.fail("whisper no debe llamarse"))

    assert asm.run(args_for(p, ["--export-timing-only"]), root=root, now_fn=lambda: T0) == 0
    manifest = json.loads((root / "runs" / RUN_ID / "timing_manifest.json").read_text(encoding="utf-8"))
    assert "\\" not in manifest["master_audio_path"]
    assert "\\" not in manifest["ass_path"]
    assert (root / manifest["master_audio_path"]).is_file()
    assert (root / manifest["ass_path"]).is_file()

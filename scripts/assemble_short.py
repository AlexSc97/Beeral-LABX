#!/usr/bin/env python3
"""short-assembler: script_storyboard.json -> MP4 vertical 1080x1920 (YouTube Shorts), 100% local ($0).

Cadena de montaje:
1. Valida el guion contra schemas/script_storyboard.json y resuelve activos (o tarjetas placeholder).
2. Sintetiza la voz ESCENA POR ESCENA con edge-tts pidiendo `boundary="WordBoundary"` (asi cada
   cambio de escena cae exacto en el cambio de frase) y captura offset/duration de cada palabra
   (ticks de 100ns / 10_000_000 = segundos) desde el texto real del guion. Recorta el clip de la
   escena EXACTAMENTE en `max_word_end + TAIL_PAD_SEC` (0.12s) con `atrim` (nunca el inicio, para
   no desfasar esos offsets), y concatena el audio maestro. `silenceremove` sobre audio invertido
   queda solo como fallback cuando una escena no devuelve ningun evento WordBoundary; faster-whisper
   es el fallback automatico de palabras si la corrida entera devuelve 0 eventos.
3. Acumula los tiempos de palabra con el offset real de cada escena (ffprobe) y escribe un .ass con
   barra de titulo fija arriba + subtitulos en zona segura (bloques de hasta 3 palabras y 18
   caracteres, cerrados antes de desbordar o al terminar frase; palabra activa en amarillo sobre
   texto blanco en negrita con contorno negro grueso).
4. Construye un clip 1080x1920@30fps por escena (imagen con zoompan alternado, video .mp4 recortado
   al audio, o tarjeta oscura de previsualizacion). Los clips de material REAL (imagenes/video via
   `--assets-dir`) llevan una viñeta sutil (`vignette=PI/5`) que oscurece los bordes para asegurar
   contraste del titulo y los subtitulos; las tarjetas placeholder no la necesitan (ya son oscuras).
5. Mezcla el audio maestro (opcional `--bgm`: cama musical con loop suave por crossfade, fade-in
   0.8s, fade-out 2.5s al final, balance ~-18 dB bajo la voz y limitador blando), lo normaliza
   (loudnorm, -14 LUFS), quema los subtitulos y exporta a runs/<run_id>/output/{<script_id>.mp4,
   <script_id>.ass, master.wav} + runs/<run_id>/render_summary.json.
6. Con `--export-timing-only` se salta los clips de video y solo genera audio por escena + audio
   maestro normalizado + .ass, exportando runs/<run_id>/timing_manifest.json para Blender/Remotion.
7. Con `--reuse-run <run_dir>` no se sintetiza voz ni se crea un run_id nuevo: se reutilizan
   `timing_manifest.json`, `output/master.wav` y el `.ass` de ese run (timestamps intactos), se
   toman los `scene_NN.mp4` de `--assets-dir` (por defecto `<run_dir>/assets_3d`) en el orden exacto
   del manifiesto y se exporta `<run_dir>/output/<--output-name|script_id.mp4>`. El `--bgm` opcional
   se mezcla sobre el master reutilizado SIN volver a normalizar (ya estaba a -14 LUFS).
8. Los intermedios viven en data/tmp_media/<script_id>/ y se borran SIEMPRE (try/finally).

Uso:
    .venv/bin/python scripts/assemble_short.py --script runs/script_.../scripts/x.json \
        --placeholder-visuals --dry-run
    .venv/bin/python scripts/assemble_short.py --script ... --assets-dir assets/mi_short \
        --top-title "MI TITULAR"
    .venv/bin/python scripts/assemble_short.py --script ... --export-timing-only \
        --top-title "MI TITULAR"
    .venv/bin/python scripts/assemble_short.py --script ... --assets-dir ... --bgm musica.mp3 \
        --bgm-volume-db -18
    .venv/bin/python scripts/assemble_short.py --reuse-run runs/render_XXXX \
        --bgm assets/audio/tema.mp3 --output-name mi_short_bgm.mp4
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import shlex
import shutil
import subprocess
import sys
import textwrap
from datetime import datetime, timezone
from pathlib import Path

from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import schema_utils  # noqa: E402

try:  # telemetria de fabrica (opcional): jamas debe romper el pipeline
    from factory_events import emit_event  # noqa: E402
except Exception:  # pragma: no cover
    def emit_event(*a, **k):  # type: ignore[misc]
        return None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_SCHEMA_REL = Path("schemas") / "script_storyboard.json"

WIDTH = 1080
HEIGHT = 1920
FPS = 30
SILENCE_THRESHOLD = "-45dB"
# Solo se recorta el silencio FINAL de cada escena: recortar el inicial desfasa los offsets que
# edge-tts reporta en WordBoundary (que se miden sobre el audio crudo de la escena).
SILENCE_TAIL_KEEP_SEC = 0.05
# Recorte determinista del final de escena cuando hay WordBoundary: se corta exacto en
# (ultima palabra + colchon) en vez de depender del detector de silencio.
TAIL_PAD_SEC = 0.12
LOUDNORM = "loudnorm=I=-14:TP=-1.5:LRA=11"
CRF = "20"
ASS_FONT = "DejaVu Sans"
# Zona segura de Shorts (1080x1920): los subtitulos suben por encima de la UI de YouTube/TikTok.
ASS_WORDS_MARGIN_V = 500
ASS_WORDS_FONT_SIZE = 92
ASS_TOP_TITLE_MARGIN_V = 140
ASS_ACTIVE_COLOUR = "&H0033E0FF&"   # #FFE033 en formato ASS &HAABBGGRR (amarillo, con `&` final)
ASS_TEXT_COLOUR = "&H00FFFFFF&"     # blanco
SUBTITLE_MAX_WORDS = 3
# Un bloque de subtitulo nunca pasa de 18 caracteres visibles: si la palabra siguiente lo
# desborda, el bloque se cierra antes. Una palabra sola de >18 caracteres va en su propio bloque.
SUBTITLE_MAX_CHARS = 18
# Puntuacion fuerte: si la palabra la termina, el bloque se cierra con ella (corte limpio).
SUBTITLE_STRONG_END = ".?!"
SUBTITLE_STRONG_END_CLOSERS = "'\"”’»)]"
# Cuantos tokens del guion se saltan como maximo al cruzar la palabra con su token original.
SENTENCE_MATCH_LOOKAHEAD = 12
SUBTITLE_MAX_SPAN_SEC = 1.4
SUBTITLE_MIN_WORD_SEC = 0.01
TICKS_PER_SECOND = 10_000_000        # WordBoundary.offset/duration de edge-tts: ticks de 100ns
# --- Mezcla de BGM (cama musical cinematografica bajo la voz) ---------------------------------
# La cama entra con fade-in suave, sale con fade-out largo al final del video y, si la pista es
# mas corta que el video, se extiende por loop con un crossfade breve (nunca un corte seco).
BGM_FADE_IN_SEC = 0.8
BGM_FADE_OUT_SEC = 2.5
BGM_LOOP_CROSSFADE_SEC = 0.75
BGM_MAX_LOOPS = 64
# Red de seguridad de picos: la pista BGM real ya viene con clipping (max 0.0 dB), asi que la
# mezcla nunca sale del filtro sin un limitador blando despues de loudnorm.
BGM_LIMITER = "alimiter=limit=-1dB"
# Atenuacion de la cama respecto a la voz. Con `amix=normalize=0` este valor ES el balance real
# voz/BGM (antes se mezclaba con normalize=1, que halagaba -6 dB la voz y disfrazaba el ajuste).
DEFAULT_BGM_VOLUME_DB = -18.0
# Fuentes candidatas (familia ASS + archivos). drawtext y libass necesitan una fuente real:
# en Windows no hay fontconfig y drawtext CRASHEA sin `fontfile=`.
ASS_FONT_CANDIDATES = (
    ("DejaVu Sans", ("DejaVuSans-Bold.ttf", "DejaVuSans.ttf")),
    ("Segoe UI", ("segoeuib.ttf", "segoeui.ttf")),
    ("Arial", ("arialbd.ttf", "arial.ttf")),
)
TOP_TITLE_MAX_CHARS = 70
ASS_MIN_BLOCK_SEC = 0.12
ZOOM_STEP = 0.0010
ZOOM_MAX = 1.10
# Legibilidad sobre material real: viñeta sutil que oscurece los bordes del encuadre para que el
# titulo y los subtitulos no compitan con fondos claros. Solo se aplica a clips de imagen/video
# reales (`--assets-dir`), nunca a las tarjetas placeholder (ya son oscuras por construccion).
VIGNETTE_FILTER = "vignette=PI/5"
IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")
VIDEO_EXTS = (".mp4",)
EXIT_CONFIG = 2
EXIT_TOOL = 3


class ConfigError(Exception):
    """Argumentos, guion o activos invalidos: no se toca audio ni video."""


class ToolError(Exception):
    """Una herramienta externa (ffmpeg/ffprobe/edge-tts/whisper) fallo."""


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _font_dirs() -> list[Path]:
    dirs: list[Path] = []
    if os.name == "nt":
        dirs.append(Path(os.environ.get("WINDIR", r"C:\Windows")) / "Fonts")
    dirs += [Path("/usr/share/fonts/truetype/dejavu"), Path("/usr/local/share/fonts"),
             Path("/Library/Fonts"), Path("/System/Library/Fonts/Supplemental")]
    return dirs


def resolve_font() -> tuple[str, Path | None]:
    """Devuelve (familia ASS, archivo de fuente) de la primera fuente disponible en el SO.

    drawtext sin `fontfile=` y libass sin fontsdir dependen de fontconfig, que no existe en
    Windows: alli ffmpeg aborta con violacion de acceso (0xC0000005).
    """
    for family, names in ASS_FONT_CANDIDATES:
        for folder in _font_dirs():
            for name in names:
                path = folder / name
                if path.is_file():
                    return family, path
    return ASS_FONT, None


def ffmpeg_filter_path(path: Path) -> str:
    """Ruta apta para un filtergraph: separadores '/', ':' y comillas escapados."""
    return str(path).replace("\\", "/").replace(":", r"\:").replace("'", r"\'")


# ASS conserva la familia declarada (libass sustituye si no existe); solo drawtext necesita
# el archivo real de la fuente.
_, FONT_FILE = resolve_font()


# ------------------------------------------------------------------------------- guion / activos
def _make_validator(schema_path: Path) -> Draft202012Validator:
    schema = json.loads(Path(schema_path).read_text(encoding="utf-8"))
    return Draft202012Validator(schema, format_checker=schema_utils.make_format_checker())


def load_script(path: Path) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ConfigError(f"no existe el guion: {path}") from e
    except json.JSONDecodeError as e:
        raise ConfigError(f"el guion no es JSON valido ({path}): {e}") from e
    if not isinstance(data, dict):
        raise ConfigError(f"el guion debe ser un objeto JSON: {path}")
    return data


def validate_script(data: dict, schema_path: Path) -> None:
    errors = sorted(_make_validator(schema_path).iter_errors(data), key=lambda e: list(e.path))
    if errors:
        first = errors[0]
        loc = "/".join(str(p) for p in first.path) or "<raiz>"
        raise ConfigError(
            f"el guion no cumple schemas/script_storyboard.json: {len(errors)} error(es); "
            f"primero en {loc}: {first.message}")


def scene_asset_candidates(assets_dir: Path, scene_index: int) -> list[Path]:
    """Rutas candidatas scene_NN.(png|jpg|jpeg|webp|mp4) para una escena, en orden de preferencia."""
    stem = f"scene_{int(scene_index):02d}"
    return [Path(assets_dir) / (stem + ext) for ext in IMAGE_EXTS + VIDEO_EXTS]


def resolve_scene_assets(assets_dir: Path, scenes: list[dict]) -> tuple[dict[int, Path], list[int]]:
    found: dict[int, Path] = {}
    missing: list[int] = []
    for scene in scenes:
        idx = int(scene["scene_index"])
        hit = next((p for p in scene_asset_candidates(assets_dir, idx) if p.is_file()), None)
        if hit is None:
            missing.append(idx)
        else:
            found[idx] = hit
    return found, missing


def validate_rate(rate: str) -> str:
    if not re.fullmatch(r"[+-]\d{1,3}%|0%", str(rate)):
        raise ConfigError(f"--rate invalido (formato esperado p. ej. '+10%', '-5%', '0%'): {rate!r}")
    return rate


# ------------------------------------------------------------------------------- ASS
def fmt_ass_time(seconds: float) -> str:
    """Segundos -> H:MM:SS.cc (centesimas, formato Advanced SubStation Alpha)."""
    if seconds is None or (isinstance(seconds, float) and math.isnan(seconds)):
        raise ValueError("timestamp invalido (NaN)")
    total_cs = int(round(max(0.0, float(seconds)) * 100))
    hours, rem = divmod(total_cs, 360000)
    minutes, rem = divmod(rem, 6000)
    secs, cs = divmod(rem, 100)
    return f"{hours}:{minutes:02d}:{secs:02d}.{cs:02d}"


def ass_escape(text: str) -> str:
    """Evita que el texto active etiquetas de override de ASS y aplana saltos de linea."""
    return (str(text).replace("\\", "/").replace("{", "(").replace("}", ")")
            .replace("\r", " ").replace("\n", " ").strip())


def word_ends_sentence(text: str) -> bool:
    """True si la palabra cierra frase: termina en `.`, `?` o `!` (ignorando comillas/cierres)."""
    stripped = str(text).strip().rstrip(SUBTITLE_STRONG_END_CLOSERS)
    return bool(stripped) and stripped[-1] in SUBTITLE_STRONG_END


def _norm_token(text: str) -> str:
    """Forma comparable de un token: minusculas y sin puntuacion en los extremos."""
    return re.sub(r"^\W+|\W+$", "", str(text).lower())


def mark_sentence_ends(words: list[dict], punctuation_text: str) -> list[bool]:
    """Bandera por palabra: True si esa palabra cierra frase en `punctuation_text`.

    edge-tts entrega los tokens `WordBoundary` SIN la puntuacion final ("tiempo", no "tiempo."),
    asi que el cierre de frase no se puede leer del token: se cruzan las palabras en orden contra
    el texto original del guion. La busqueda avanza de forma tolerante (la tokenizacion de
    edge-tts/whisper puede diferir) sin desalinear el resto.
    """
    tokens = str(punctuation_text or "").split()
    flags = [False] * len(words)
    cursor = 0
    for k, w in enumerate(words):
        norm = _norm_token(w.get("word", w.get("text", "")))
        if not norm:
            continue
        for j in range(cursor, min(len(tokens), cursor + SENTENCE_MATCH_LOOKAHEAD)):
            if _norm_token(tokens[j]) == norm:
                flags[k] = word_ends_sentence(tokens[j])
                cursor = j + 1
                break
    return flags


def group_word_blocks(words: list[dict], max_words: int = SUBTITLE_MAX_WORDS,
                      max_span_sec: float = SUBTITLE_MAX_SPAN_SEC,
                      max_chars: int = SUBTITLE_MAX_CHARS,
                      punctuation_text: str | None = None) -> list[dict]:
    """Agrupa palabras en bloques de 1..3 palabras con timestamps en segundos (estilo Short).

    Un bloque se cierra ANTES de la palabra siguiente si: ya tiene `max_words`, el span supera
    `max_span_sec`, o el texto unido pasaria de `max_chars` caracteres (una palabra sola mas larga
    que `max_chars` va en su propio bloque). Tambien se cierra con la palabra actual si esta
    termina frase (`.`, `?`, `!`) en `punctuation_text` (o en el propio token si no se da el texto)
    para que el corte coincida con el guion.
    """
    cleaned = []
    for w in words:
        text = str(w.get("word", w.get("text", ""))).strip()
        if not text:
            continue
        start = float(w["start"])
        end = float(w["end"]) if w.get("end") is not None else start + ASS_MIN_BLOCK_SEC
        cleaned.append({"text": text, "start": start, "end": max(end, start + SUBTITLE_MIN_WORD_SEC)})
    cleaned.sort(key=lambda w: w["start"])

    if punctuation_text is None:
        ends = [word_ends_sentence(c["text"]) for c in cleaned]
    else:
        ends = mark_sentence_ends(cleaned, punctuation_text)

    blocks: list[list[dict]] = []
    current: list[dict] = []
    for w, closes in zip(cleaned, ends):
        if current:
            span = w["end"] - current[0]["start"]
            joined_chars = len(" ".join([c["text"] for c in current] + [w["text"]]))
            fits = (len(current) < max_words and span <= max_span_sec
                    and joined_chars <= max_chars)
            if not fits:
                blocks.append(current)
                current = []
        current.append(w)
        if closes:
            blocks.append(current)
            current = []
    if current:
        blocks.append(current)

    out = []
    for i, block in enumerate(blocks):
        start = block[0]["start"]
        end = max(block[-1]["end"], start + ASS_MIN_BLOCK_SEC)
        if i + 1 < len(blocks):
            end = min(end, max(blocks[i + 1][0]["start"], start + ASS_MIN_BLOCK_SEC))
        out.append({"start": start, "end": end,
                    "text": " ".join(b["text"] for b in block),
                    "words": [dict(b) for b in block]})
    return out


def _ass_active_word_lines(block: dict) -> list[tuple[float, float, str]]:
    """Eventos (start, end, texto ASS) de un bloque, resaltando la palabra activa en amarillo.

    Cada palabra del bloque genera su propio Dialogue: el bloque completo se muestra en blanco y
    solo la palabra que se esta pronunciando va entre tags `\\c` amarillos. Asi el resaltado no
    depende del soporte de karaoke (`\\k`) del renderizador.
    """
    words = block["words"]
    block_start, block_end = block["start"], block["end"]
    esc = [ass_escape(w["text"]) for w in words]
    lines: list[tuple[float, float, str]] = []
    for i, w in enumerate(words):
        start = max(w["start"], block_start)
        end = words[i + 1]["start"] if i + 1 < len(words) else block_end
        end = max(end, start + SUBTITLE_MIN_WORD_SEC)
        if i + 1 < len(words):
            end = min(end, max(block_end, start + SUBTITLE_MIN_WORD_SEC))
        parts = []
        for j, text in enumerate(esc):
            if not text:
                continue
            if j == i:
                parts.append(f"{{\\c{ASS_ACTIVE_COLOUR}}}{text}{{\\c{ASS_TEXT_COLOUR}}}")
            else:
                parts.append(text)
        if parts:
            lines.append((start, end, " ".join(parts)))
    return lines


ASS_HEADER_TMPL = """[Script Info]
Title: {title}
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: {width}
PlayResY: {height}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TopTitle,{font},44,&H00FFFFFF,&H000000FF,&H00000000,&H8C000000,-1,0,0,0,100,100,1,0,3,14,0,8,50,50,{title_margin},1
Style: Words,{font},{words_size},&H00FFFFFF,&H00FFFFFF,&H00000000,&H00000000,-1,0,0,0,100,100,1,0,1,8,0,2,80,80,{words_margin},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def build_ass(script_id: str, top_title: str, words: list[dict], total_duration_sec: float,
              punctuation_text: str | None = None) -> str:
    """Genera el .ass: barra de titulo fija arriba + subtitulos por bloques de hasta 3 palabras.

    La palabra activa de cada bloque se resalta en amarillo (#FFE033) sobre texto blanco en
    negrita con contorno negro grueso; los subtitulos van en zona segura (MarginV ~500).
    `punctuation_text` es el voiceover original: de ahi sale el cierre de frase de cada bloque
    (los tokens de edge-tts llegan sin puntuacion).
    """
    title = ass_escape(top_title)[:TOP_TITLE_MAX_CHARS] or ass_escape(script_id)
    lines = [ASS_HEADER_TMPL.format(title=ass_escape(script_id), width=WIDTH, height=HEIGHT,
                                    font=ASS_FONT, words_size=ASS_WORDS_FONT_SIZE,
                                    title_margin=ASS_TOP_TITLE_MARGIN_V,
                                    words_margin=ASS_WORDS_MARGIN_V)]
    end_total = fmt_ass_time(total_duration_sec)
    lines.append(f"Dialogue: 0,{fmt_ass_time(0.0)},{end_total},TopTitle,,0,0,0,,{title}")
    for block in group_word_blocks(words, punctuation_text=punctuation_text):
        for start, end, text in _ass_active_word_lines(block):
            lines.append(f"Dialogue: 0,{fmt_ass_time(start)},{fmt_ass_time(end)},"
                         f"Words,,0,0,0,,{text}")
    return "\n".join(lines) + "\n"


# ------------------------------------------------------------------------------- herramientas
def _run_cmd(cmd: list[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess:
    """Ejecuta un comando externo; si falla, lanza ToolError con las ultimas lineas de stderr."""
    try:
        proc = subprocess.run([str(c) for c in cmd], cwd=str(cwd) if cwd else None,
                              capture_output=True, text=True)
    except FileNotFoundError as e:
        raise ToolError(f"no se encontro el ejecutable {cmd[0]!r}: {e}") from e
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").strip().splitlines()[-12:]) or "(sin stderr)"
        raise ToolError(f"{cmd[0]} fallo (codigo {proc.returncode}): {shlex.join([str(c) for c in cmd])}\n{tail}")
    return proc


def _ffprobe_duration(path: Path) -> float:
    proc = _run_cmd(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                     "-of", "default=nw=1:nk=1", str(path)])
    try:
        return float(proc.stdout.strip().splitlines()[0])
    except (ValueError, IndexError) as e:
        raise ToolError(f"ffprobe no devolvio una duracion valida para {path}: {proc.stdout!r}") from e


def _tts_synthesize(text: str, voice: str, rate: str, out_path: Path) -> list[dict]:
    """Voz neuronal de edge-tts (red). Aislado para poder mockearlo en tests offline.

    Pide `boundary="WordBoundary"` y devuelve las palabras reales con start/end en segundos
    (offset/duration llegan en ticks de 100ns: se dividen entre 10_000_000). Los tiempos son
    relativos al inicio del audio crudo de la escena, por eso el recorte de silencio solo toca
    el final (ver trim_silence).
    """
    import asyncio

    import edge_tts  # import perezoso: dry-run y tests no lo necesitan

    async def _go() -> list[dict]:
        communicate = edge_tts.Communicate(text, voice, rate=rate, boundary="WordBoundary")
        words: list[dict] = []
        with open(out_path, "wb") as fh:
            async for chunk in communicate.stream():
                kind = chunk.get("type")
                if kind == "audio":
                    data = chunk.get("data") or b""
                    if data:
                        fh.write(data)
                elif kind == "WordBoundary":
                    word = str(chunk.get("text") or "").strip()
                    if not word:
                        continue
                    start = float(chunk.get("offset") or 0) / TICKS_PER_SECOND
                    duration = float(chunk.get("duration") or 0) / TICKS_PER_SECOND
                    words.append({"word": word, "start": start,
                                  "end": start + max(duration, SUBTITLE_MIN_WORD_SEC)})
        return words

    try:
        words = asyncio.run(_go())
    except Exception as e:  # noqa: BLE001 - se re-empaqueta con contexto
        raise ToolError(f"edge-tts fallo al sintetizar la voz {voice!r}: {e}") from e
    if not out_path.is_file() or out_path.stat().st_size == 0:
        raise ToolError(f"edge-tts no genero audio para {out_path}")
    return words


def _whisper_words(master_audio: Path, model_name: str, language: str = "es") -> list[dict]:
    """Transcribe con faster-whisper (CPU, int8) y devuelve palabras con start/end en segundos."""
    from faster_whisper import WhisperModel  # import perezoso

    try:
        model = WhisperModel(model_name, device="cpu", compute_type="int8")
        segments, _info = model.transcribe(str(master_audio), word_timestamps=True, language=language)
        words = []
        for seg in segments:
            for w in (seg.words or []):
                words.append({"word": w.word, "start": float(w.start), "end": float(w.end)})
    except Exception as e:  # noqa: BLE001
        raise ToolError(f"faster-whisper fallo con el modelo {model_name!r}: {e}") from e
    return words


# ------------------------------------------------------------------------------- audio
def trim_silence(src: Path, dst: Path) -> None:
    """FALLBACK: recorta SOLO el silencio final del audio de una escena con `silenceremove`.

    Solo se usa cuando la escena no devolvio eventos `WordBoundary` (no hay un final de voz
    conocido). No se toca el silencio inicial a proposito: los offsets de `WordBoundary` de
    edge-tts se miden sobre el audio crudo de la escena, y recortar el arranque los desfasaria
    respecto al audio concatenado. Se invierte el audio, se recorta el silencio inicial (que era
    el final) y se vuelve a invertir.
    """
    af = (f"areverse,"
          f"silenceremove=start_periods=1:start_silence={SILENCE_TAIL_KEEP_SEC}"
          f":start_threshold={SILENCE_THRESHOLD},"
          f"areverse")
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
              "-af", af, "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(dst)])


def trim_to_word_end(src: Path, dst: Path, end_sec: float) -> None:
    """Recorta el clip de una escena EXACTAMENTE en `end_sec` segundos (determinista).

    Se usa cuando la escena devolvio `WordBoundary`: el final es `max_word_end + TAIL_PAD_SEC`,
    asi las pausas muertas entre escenas quedan iguales siempre (sin depender del detector de
    silencio). El inicio NO se toca (`atrim=start=0`) para no mover los offsets de las palabras.
    """
    if end_sec <= 0:
        raise ToolError(f"fin de recorte invalido para {src}: {end_sec}")
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
              "-af", f"atrim=start=0:end={float(end_sec):.3f}",
              "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(dst)])


def concat_audio(parts: list[Path], dst: Path, list_file: Path) -> None:
    list_file.write_text("".join(f"file '{p.name}'\n" for p in parts), encoding="utf-8")
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
              "-i", list_file.name, "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "1", dst.name],
             cwd=list_file.parent)


def make_silent_scene(dst: Path, duration_sec: float) -> None:
    """Escena sin voiceover_text: silencio del largo declarado, para no romper el ritmo."""
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
              "-i", f"anullsrc=r=48000:cl=mono", "-t", f"{max(0.05, duration_sec):.3f}",
              "-c:a", "pcm_s16le", str(dst)])


def bgm_loop_count(bgm_sec: float, total_sec: float,
                   crossfade: float = BGM_LOOP_CROSSFADE_SEC) -> int:
    """Cuantas copias de la pista BGM cubren `total_sec` con crossfades de `crossfade` segundos.

    Cada copia extra aporta `bgm_sec - crossfade` (el solape del acrossfade se consume dos veces),
    asi que se crece hasta que `n * bgm_sec - (n - 1) * crossfade >= total_sec`.
    """
    if bgm_sec <= 0:
        raise ToolError(f"duracion de BGM invalida: {bgm_sec}")
    if crossfade < 0:
        raise ToolError(f"crossfade invalido: {crossfade}")
    n = 1
    while n * bgm_sec - (n - 1) * crossfade < total_sec and n < BGM_MAX_LOOPS:
        n += 1
    return n


def bgm_mix_filtergraph(total_sec: float, bgm_sec: float, bgm_volume_db: float, *,
                        fade_in: float = BGM_FADE_IN_SEC,
                        fade_out: float = BGM_FADE_OUT_SEC,
                        crossfade: float = BGM_LOOP_CROSSFADE_SEC,
                        apply_loudnorm: bool = True) -> str:
    """Filtergraph voz(0) + BGM(1) -> [mix] con loop suave, fades y balance cinematografico.

    - Si la pista BGM es mas corta que el video, se extiende con `acrossfade` (loop sin corte seco)
      y se recorta determinista a `total_sec`.
    - `volume=<db>dB` fija el balance respecto a la voz; `amix=normalize=0` NO atenua la voz, asi
      que el valor de `bgm_volume_db` es la relacion real (aprox. -18 dB = cama calida bajo voz).
    - `afade=t=in` (0.8 s) y `afade=t=out` (2.5 s hasta el final) evitan entradas/salidas bruscas.
    - `alimiter` cierra la cadena para que ningun pico quede por encima de -1 dB.
    - `loudnorm` se omite cuando la voz ya viene normalizada (modo --reuse-run): normalizar dos
      veces un master ya a -14 LUFS solo cambia la senal sin ganar nada.
    """
    total = max(0.05, float(total_sec))
    fi = min(max(0.0, fade_in), total)
    fo = min(max(0.0, fade_out), max(0.0, total - fi))
    fo_start = max(0.0, total - fo)
    post = f",{LOUDNORM}" if apply_loudnorm else ""
    common = ("aformat=sample_rates=48000:channel_layouts=mono,"
              "atrim=0:{length:.3f},asetpts=N/SR/TB")

    if bgm_sec >= total:
        chain = f"[1:a]{common.format(length=total)}[bgbed];"
    else:
        n = bgm_loop_count(bgm_sec, total, crossfade)
        parts = [f"[1:a]asplit={n}" + "".join(f"[bgcopy{k}]" for k in range(n)) + ";"]
        for k in range(n):
            parts.append(f"[bgcopy{k}]{common.format(length=bgm_sec)}[loop{k}];")
        prev = "loop0"
        for k in range(1, n):
            label = f"joined{k}"
            parts.append(f"[{prev}][loop{k}]acrossfade=d={crossfade:.3f}:c1=tri:c2=tri[{label}];")
            prev = label
        parts.append(f"[{prev}]{common.format(length=total)}[bgbed];")
        chain = "".join(parts)

    return (
        f"{chain}"
        f"[bgbed]volume={float(bgm_volume_db):.1f}dB,"
        f"afade=t=in:st=0:d={fi:.3f},afade=t=out:st={fo_start:.3f}:d={fo:.3f}[bgmix];"
        f"[0:a][bgmix]amix=inputs=2:duration=first:normalize=0{post},{BGM_LIMITER}[mix]"
    )


def build_master_audio(voice_master: Path, dst: Path, *, bgm: Path | None = None,
                       bgm_volume_db: float = DEFAULT_BGM_VOLUME_DB,
                       duration_sec: float | None = None,
                       apply_loudnorm: bool = True,
                       bgm_duration_sec: float | None = None) -> list[str]:
    """Mezcla la musica de fondo opcional bajo la voz y normaliza a -14 LUFS (una sola vez).

    Sin `--bgm` el audio maestro solo pasa por loudnorm. Con `--bgm` la cama entra en loop suave
    con fade-in/out y balance `bgm_volume_db` (ver `bgm_mix_filtergraph`); `apply_loudnorm=False`
    se usa en `--reuse-run`, donde el master reutilizado ya esta normalizado.
    """
    if bgm is None:
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-i", str(voice_master),
               "-af", LOUDNORM, "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "1", str(dst)]
    else:
        total = float(duration_sec if duration_sec is not None else _ffprobe_duration(voice_master))
        bgm_sec = float(bgm_duration_sec if bgm_duration_sec is not None
                        else _ffprobe_duration(bgm))
        filtergraph = bgm_mix_filtergraph(total, bgm_sec, bgm_volume_db,
                                          apply_loudnorm=apply_loudnorm)
        cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
               "-i", str(voice_master),
               "-i", str(bgm),
               "-filter_complex", filtergraph, "-map", "[mix]",
               "-t", f"{total:.3f}", "-c:a", "pcm_s16le", "-ar", "48000", "-ac", "1", str(dst)]
    _run_cmd(cmd)
    return cmd


# ------------------------------------------------------------------------------- video
def build_image_clip(asset: Path, duration_sec: float, out: Path, *, zoom_in: bool) -> None:
    """Clip 1080x1920 a partir de una imagen real: zoompan alternado + viñeta de legibilidad."""
    frames = max(1, int(round(duration_sec * FPS)))
    if zoom_in:
        zexpr = f"min({ZOOM_MAX},1.0+{ZOOM_STEP}*on)"
    else:
        zexpr = f"max(1.0,{ZOOM_MAX}-{ZOOM_STEP}*on)"
    vf = (f"scale={WIDTH * 2}:{HEIGHT * 2}:force_original_aspect_ratio=increase,"
          f"crop={WIDTH * 2}:{HEIGHT * 2},"
          f"zoompan=z='{zexpr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
          f"d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS},setsar=1,"
          f"{VIGNETTE_FILTER},format=yuv420p")
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(asset),
              "-vf", vf, "-t", f"{duration_sec:.3f}", "-an",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", CRF, "-pix_fmt", "yuv420p",
              "-r", str(FPS), str(out)])


def build_video_clip(asset: Path, duration_sec: float, out: Path) -> None:
    """Clip 1080x1920 a partir de un video real (reciclado hasta llenar el audio) + viñeta."""
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
          f"crop={WIDTH}:{HEIGHT},fps={FPS},setsar=1,{VIGNETTE_FILTER},format=yuv420p")
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-stream_loop", "-1",
              "-i", str(asset), "-t", f"{duration_sec:.3f}", "-vf", vf, "-an",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", CRF, "-pix_fmt", "yuv420p",
              "-r", str(FPS), str(out)])


def build_placeholder_clip(scene: dict, duration_sec: float, out: Path, *, cwd: Path) -> None:
    """Tarjeta oscura 1080x1920 con indice de escena y on_screen_text (previsualizacion a $0)."""
    idx = int(scene["scene_index"])
    raw_text = str(scene.get("on_screen_text") or "").strip() or "(sin on_screen_text)"
    wrapped = textwrap.fill(raw_text.upper(), width=16)
    (cwd / f"ph_{idx:02d}_idx.txt").write_text(f"ESCENA {idx:02d}", encoding="utf-8")
    (cwd / f"ph_{idx:02d}_text.txt").write_text(wrapped, encoding="utf-8")
    font_opt = f"fontfile='{ffmpeg_filter_path(FONT_FILE)}':" if FONT_FILE else ""
    vf = ",".join([
        "drawbox=x=64:y=112:w=96:h=6:color=0x2DD4BF:t=fill",
        f"drawtext=textfile=ph_{idx:02d}_idx.txt:{font_opt}fontcolor=0x5EEAD4:fontsize=44:x=64:y=140",
        f"drawtext=textfile=ph_{idx:02d}_text.txt:{font_opt}fontcolor=0xF8FAFC:fontsize=88:line_spacing=20:"
        f"x=(w-text_w)/2:y=(h-text_h)/2:shadowcolor=black@0.75:shadowx=3:shadowy=3",
    ])
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi",
              "-i", f"color=c=0x0B0E14:s={WIDTH}x{HEIGHT}:r={FPS}",
              "-vf", vf, "-t", f"{duration_sec:.3f}", "-an",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", CRF, "-pix_fmt", "yuv420p",
              "-r", str(FPS), out.name], cwd=cwd)


def concat_video(clips: list[Path], dst: Path, list_file: Path) -> None:
    list_file.write_text("".join(f"file '{p.name}'\n" for p in clips), encoding="utf-8")
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
              "-i", list_file.name, "-fflags", "+genpts", "-c", "copy", dst.name], cwd=list_file.parent)


def burn_and_mux(video: Path, audio: Path, ass_name: str, out: Path, *, cwd: Path) -> list[str]:
    """Quema el .ass, mezcla el audio maestro (ya normalizado) y exporta el MP4 final."""
    ass_opt = f"ass={ass_name}"
    if FONT_FILE:
        ass_opt += f":fontsdir='{ffmpeg_filter_path(FONT_FILE.parent)}'"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-i", video.name, "-i", audio.name,
           "-vf", ass_opt,
           "-c:v", "libx264", "-preset", "medium", "-crf", CRF, "-pix_fmt", "yuv420p",
           "-r", str(FPS), "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
           "-shortest", "-movflags", "+faststart", str(out)]
    _run_cmd(cmd, cwd=cwd)
    return cmd


# ------------------------------------------------------------------------------- run
def parse_args(argv=None):
    p = argparse.ArgumentParser(
        description="Ensambla un script_storyboard.json en MP4 vertical 1080x1920 (Short) con edge-tts + "
                    "faster-whisper + ffmpeg, todo local.")
    p.add_argument("--script", default=None,
                   help="ruta a un script_storyboard.json valido (no hace falta con --reuse-run)")
    p.add_argument("--assets-dir", default=None,
                   help="carpeta con scene_01.(png|jpg|jpeg|webp|mp4) ... scene_NN.* "
                        "(con --reuse-run por defecto <run_dir>/assets_3d)")
    p.add_argument("--reuse-run", default=None,
                   help="ruta a runs/render_XXXX ya renderizado: reutiliza output/master.wav, el .ass "
                        "y timing_manifest.json SIN invocar Edge TTS ni crear un run_id nuevo")
    p.add_argument("--output-name", default=None,
                   help="nombre del mp4 dentro de <run_dir>/output (por defecto <script_id>.mp4): "
                        "permite no sobrescribir renders previos")
    p.add_argument("--placeholder-visuals", action="store_true",
                   help="sin --assets-dir: genera tarjetas oscuras 1080x1920 con scene_index y on_screen_text")
    p.add_argument("--voice", default="es-MX-JorgeNeural", help="voz de edge-tts (default es-MX-JorgeNeural)")
    p.add_argument("--rate", default="+10%", help="ritmo de la voz, p. ej. +10%% (default +10%%)")
    p.add_argument("--top-title", default=None,
                   help="barra fija superior; por defecto usa topic.upper() del guion")
    p.add_argument("--whisper-model", default="base", help="modelo de faster-whisper (default base)")
    p.add_argument("--language", default="es", help="idioma de la narracion para faster-whisper (default es)")
    p.add_argument("--export-timing-only", action="store_true",
                   help="puente Audio-First: genera audio por escena + maestro normalizado + .ass y "
                        "exporta runs/<run_id>/timing_manifest.json sin renderizar video ni exigir --assets-dir")
    p.add_argument("--bgm", default=None,
                   help="musica de fondo opcional (.mp3/.wav/.m4a): se mezcla en loop bajo la voz")
    p.add_argument("--bgm-volume-db", type=float, default=DEFAULT_BGM_VOLUME_DB,
                   help=f"atenuacion del BGM respecto a la voz en dB (default {DEFAULT_BGM_VOLUME_DB})")
    p.add_argument("--dry-run", action="store_true",
                   help="valida guion y activos e imprime el plan sin generar audio ni video")
    return p.parse_args(argv)


def _print_plan(script: dict, *, run_id: str, assets_mode: str, assets: dict[int, Path],
                args, top_title: str, root: Path) -> None:
    scenes = script["scenes"]
    total_declared = sum(float(s["duration_sec"]) for s in scenes)
    print(f"[dry-run] script_id={script['script_id']} escenas={len(scenes)} "
          f"duracion_declarada={total_declared:.2f}s")
    print(f"[dry-run] voice={args.voice} rate={args.rate} whisper={args.whisper_model} language={args.language}")
    print(f"[dry-run] top_title={top_title!r}")
    print(f"[dry-run] bgm={args.bgm or '(ninguno)'} bgm_volume_db={args.bgm_volume_db}")
    print(f"[dry-run] assets_mode={assets_mode} "
          f"assets_dir={args.assets_dir if args.assets_dir else '(ninguno)'}")
    if assets_mode == "timing_only":
        print("[dry-run] timing-only: sin clips de video; solo audio, .ass y timing_manifest.json")
    elif assets_mode == "assets":
        print(f"[dry-run] activos resueltos={len(assets)}/{len(scenes)}")
        for scene in scenes:
            idx = int(scene["scene_index"])
            print(f"[dry-run]   escena {idx:02d} -> {assets[idx]}")
    else:
        print("[dry-run] se generaran tarjetas placeholder 1080x1920 (indice + on_screen_text)")
    if assets_mode == "timing_only":
        print(f"[dry-run] manifiesto: runs/{run_id}/timing_manifest.json")
        print(f"[dry-run] audio maestro: runs/{run_id}/output/master.wav")
    else:
        print(f"[dry-run] salida planificada: runs/{run_id}/output/{script['script_id']}.mp4")
    print(f"[dry-run] salida planificada: runs/{run_id}/output/{script['script_id']}.ass")
    print(f"[dry-run] resumen: {root / 'runs' / run_id / 'render_summary.json'}")
    print("[dry-run] intermedios: data/tmp_media/<script_id>/ (se borran siempre)")
    print("[dry-run] sin audio, sin video, sin red: nada escrito en disco")


def _expected_asset_filename(scene_index: int) -> str:
    """Nombre de clip que Blender/Remotion deben entregar para la escena (scene_01.mp4 ...)."""
    return f"scene_{int(scene_index):02d}.mp4"


def _distribute_words_to_scenes(words: list[dict], scene_rows: list[dict]) -> list[list[dict]]:
    """Reparte palabras globales (fallback whisper sobre el audio maestro) por ventana de escena."""
    buckets: list[list[dict]] = [[] for _ in scene_rows]
    spans = [(float(r["start_sec"]), float(r["end_sec"])) for r in scene_rows]
    for w in words:
        start = float(w["start"])
        end = max(float(w["end"]), start + SUBTITLE_MIN_WORD_SEC)
        target = len(buckets) - 1
        for i, (s, e) in enumerate(spans):
            if s <= start < e:
                target = i
                break
        buckets[target].append({"word": str(w.get("word", "")).strip(), "start": start, "end": end})
    return buckets


def build_timing_manifest(script: dict, scene_rows: list[dict], scene_words: list[list[dict]],
                          scene_durations: list[float], *, root: Path, out_dir: Path,
                          ass_out: Path, master_out: Path) -> dict:
    """Manifiesto Audio-First para Blender/Remotion: timing exacto por escena y por palabra."""
    by_index = {int(s["scene_index"]): s for s in script["scenes"]}
    manifest_scenes: list[dict] = []
    total_frames = 0
    cursor = 0.0
    for i, row in enumerate(scene_rows):
        idx = int(row["scene_index"])
        scene = by_index.get(idx, {})
        dur = float(scene_durations[i])
        frames = int(round(dur * FPS))
        total_frames += frames
        words = scene_words[i] if i < len(scene_words) else []
        manifest_scenes.append({
            "scene_index": idx,
            "expected_asset_filename": _expected_asset_filename(idx),
            "start_sec": round(cursor, 3),
            "end_sec": round(cursor + dur, 3),
            "duration_sec": round(dur, 3),
            "frames": frames,
            "voiceover_text": str(scene.get("voiceover_text") or ""),
            "on_screen_text": str(scene.get("on_screen_text") or ""),
            "visual_prompt": str(scene.get("visual_prompt") or ""),
            "audio_sfx": str(scene.get("audio_sfx") or ""),
            "camera_or_transition": str(scene.get("camera_or_transition") or ""),
            "word_timings": [{"word": w["word"], "start_sec": round(w["start"], 3),
                              "end_sec": round(w["end"], 3)} for w in words],
        })
        cursor += dur
    return {
        "script_id": str(script["script_id"]),
        "fps": FPS,
        "total_duration_sec": round(cursor, 3),
        "total_frames": total_frames,
        "master_audio_path": Path(master_out).relative_to(root).as_posix(),
        "ass_path": Path(ass_out).relative_to(root).as_posix(),
        "scenes": manifest_scenes,
    }


# ------------------------------------------------------------------------------- reuse-run
# Ensamblado desde un run YA renderizado: se reutilizan timing_manifest.json, output/master.wav y
# el .ass existente. No se llama a Edge TTS, no se recalcula ningun timestamp y no se crea un
# run_id nuevo: solo se construyen los clips desde --assets-dir y se quema el .ass reutilizado.
def resolve_run_dir(value, root: Path) -> Path:
    """Ruta del run reutilizado; si es relativa se interpreta respecto de la raiz del proyecto."""
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path(root) / path
    return path.resolve()


def load_reuse_manifest(run_dir: Path) -> dict:
    """Lee y valida (minimamente) el timing_manifest.json de un run previo."""
    manifest_path = Path(run_dir) / "timing_manifest.json"
    if not manifest_path.is_file():
        raise ConfigError(f"--reuse-run no tiene timing_manifest.json: {manifest_path}")
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ConfigError(f"timing_manifest.json invalido en {run_dir}: {e}") from e
    if not isinstance(manifest, dict) or not manifest.get("scenes"):
        raise ConfigError(f"timing_manifest.json sin escenas utilizables en {run_dir}")
    return manifest


def reuse_scene_rows(manifest: dict) -> list[dict]:
    """Filas de escena del manifiesto en su orden exacto (start/end son la fuente de la verdad)."""
    rows = []
    for scene in manifest["scenes"]:
        idx = int(scene["scene_index"])
        start = float(scene["start_sec"])
        end = float(scene["end_sec"])
        rows.append({
            "scene_index": idx,
            "start_sec": start,
            "end_sec": end,
            "duration_sec": round(end - start, 3),
            "frames": int(scene.get("frames") or round((end - start) * FPS)),
            "expected_asset_filename": str(scene.get("expected_asset_filename")
                                           or _expected_asset_filename(idx)),
        })
    rows.sort(key=lambda r: r["scene_index"])
    return rows


def manifest_artifact(manifest: dict, key: str, run_dir: Path, root: Path,
                      fallback: Path, label: str) -> Path:
    """Resuelve un artefacto del run previo (master.wav/.ass) desde el manifiesto o por defecto."""
    candidates: list[Path] = []
    rel = manifest.get(key)
    if rel:
        path = Path(str(rel))
        candidates.append(path if path.is_absolute() else Path(root) / path)
    candidates.append(fallback)
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    raise ConfigError(f"--reuse-run no encuentra {label}; se probo: "
                      + ", ".join(str(c) for c in candidates))


def single_ass_in(run_dir: Path, script_id: str) -> Path:
    """Ultimo recurso para el .ass: el unico .ass del output/ del run."""
    out_dir = Path(run_dir) / "output"
    hits = sorted(out_dir.glob("*.ass")) if out_dir.is_dir() else []
    if not hits:
        raise ConfigError(f"--reuse-run no encuentra ningun .ass en {out_dir}")
    if len(hits) > 1:
        named = out_dir / f"{script_id}.ass"
        if named.is_file():
            return named.resolve()
        raise ConfigError(f"--reuse-run: hay {len(hits)} .ass en {out_dir} y el manifiesto no dice "
                          f"cual usar: {', '.join(h.name for h in hits)}")
    return hits[0].resolve()


def resolve_reuse_assets(assets_dir: Path, rows: list[dict]) -> tuple[dict[int, Path], list[int]]:
    """Activos por escena respetando el orden del manifiesto y su `expected_asset_filename`."""
    found: dict[int, Path] = {}
    missing: list[int] = []
    for row in rows:
        idx = row["scene_index"]
        expected = assets_dir / row["expected_asset_filename"]
        cands = [expected] + [p for p in scene_asset_candidates(assets_dir, idx) if p != expected]
        hit = next((p for p in cands if p.is_file()), None)
        if hit is None:
            missing.append(idx)
        else:
            found[idx] = hit
    return found, missing


def _relative_to_root(path: Path, root: Path) -> str:
    try:
        return str(Path(path).resolve().relative_to(Path(root).resolve()))
    except ValueError:
        return str(Path(path).resolve())


def run_reuse(args, *, root: Path = PROJECT_ROOT) -> int:
    """Ensambla reutilizando audio/.ass/manifiesto de un run previo (sin Edge TTS)."""
    root = Path(root)
    run_dir = resolve_run_dir(args.reuse_run, root)
    if not run_dir.is_dir():
        print(f"ERROR de configuracion: --reuse-run no existe o no es carpeta: {run_dir}",
              file=sys.stderr)
        return EXIT_CONFIG
    run_id = run_dir.name
    try:
        manifest = load_reuse_manifest(run_dir)
        script_id = str(manifest.get("script_id") or "short")
        total = float(manifest["total_duration_sec"])
        rows = reuse_scene_rows(manifest)

        bgm: Path | None = None
        if args.bgm:
            bgm = Path(args.bgm).resolve()
            if not bgm.is_file():
                raise ConfigError(f"--bgm no existe o no es un archivo: {args.bgm}")
            if float(args.bgm_volume_db) > 0:
                raise ConfigError("--bgm-volume-db debe ser <= 0 (es atenuacion respecto a la voz): "
                                  f"{args.bgm_volume_db}")

        voice = manifest_artifact(manifest, "master_audio_path", run_dir, root,
                                  run_dir / "output" / "master.wav", "output/master.wav")
        try:
            ass_src = manifest_artifact(manifest, "ass_path", run_dir, root,
                                        run_dir / "output" / f"{script_id}.ass", "el .ass")
        except ConfigError:
            ass_src = single_ass_in(run_dir, script_id)

        if args.assets_dir:
            assets_dir = Path(args.assets_dir).expanduser()
            assets_dir = assets_dir if assets_dir.is_absolute() else (Path.cwd() / assets_dir)
            assets_dir = assets_dir.resolve()
        else:
            assets_dir = run_dir / "assets_3d"
        if not assets_dir.is_dir():
            raise ConfigError(f"--reuse-run: la carpeta de activos no existe: {assets_dir}")

        assets, missing = resolve_reuse_assets(assets_dir, rows)
        if missing:
            wanted = ", ".join(f"scene_{i:02d}.*" for i in missing)
            raise ConfigError(f"faltan activos para {len(missing)} escena(s): "
                              f"{', '.join(str(i) for i in missing)} (esperado {wanted} "
                              f"en {assets_dir})")

        output_name = str(args.output_name or f"{script_id}.mp4")
        if Path(output_name).name != output_name or not output_name.lower().endswith(".mp4"):
            raise ConfigError("--output-name debe ser un nombre de archivo .mp4 sin carpetas: "
                              f"{output_name!r}")

        if args.dry_run:
            print(f"[dry-run] modo=reuse-run run_dir={run_dir}")
            print(f"[dry-run] script_id={script_id} escenas={len(rows)} "
                  f"duracion_manifiesto={total:.3f}s")
            print(f"[dry-run] reutiliza master={voice}")
            print(f"[dry-run] reutiliza ass={ass_src} (timestamps intactos)")
            print(f"[dry-run] assets_dir={assets_dir} activos={len(assets)}/{len(rows)}")
            print(f"[dry-run] bgm={bgm or '(ninguno)'} "
                  f"bgm_volume_db={float(args.bgm_volume_db) if bgm else None}")
            print(f"[dry-run] salida planificada: {run_dir / 'output' / output_name}")
            print(f"[dry-run] edge-tts: NO se invoca; run_id nuevo: NO")
            emit_event("cabina_audio", "assemble_short", "DONE", "reuse-run: audio reutilizado",
                       run_id=run_id)
            emit_event("despacho", "assemble_short", "DONE", "reuse-run dry-run",
                       run_id=run_id)
            return 0

        out_dir = run_dir / "output"
        out_dir.mkdir(parents=True, exist_ok=True)
        mp4_out = out_dir / output_name
        tmp = root / "data" / "tmp_media" / f"reuse_{script_id}"
        if tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(parents=True, exist_ok=True)
        emit_event("cabina_audio", "assemble_short", "DONE", "audio reutilizado (sin Edge TTS)",
                   run_id=run_id)
        master_cmd: list[str] | None = None
        try:
            shutil.copyfile(ass_src, tmp / "subs.ass")
            audio_path = tmp / "master_norm.wav"
            if bgm is None:
                shutil.copyfile(voice, audio_path)
            else:
                master_cmd = build_master_audio(voice, audio_path, bgm=bgm,
                                                bgm_volume_db=float(args.bgm_volume_db),
                                                duration_sec=total, apply_loudnorm=False)

            emit_event("despacho", "assemble_short", "WORKING", "Ensamblando video final (reuse)",
                       run_id=run_id)
            clips: list[Path] = []
            for row in rows:
                idx = row["scene_index"]
                dur = float(row["duration_sec"])
                asset = assets[idx]
                clip = tmp / f"clip_{idx:02d}.mp4"
                if asset.suffix.lower() in VIDEO_EXTS:
                    build_video_clip(asset, dur, clip)
                else:
                    build_image_clip(asset, dur, clip, zoom_in=(idx % 2 == 1))
                clips.append(clip)

            concat_video(clips, tmp / "concat.mp4", tmp / "video_list.txt")
            final_cmd = burn_and_mux(tmp / "concat.mp4", audio_path, "subs.ass", mp4_out, cwd=tmp)

            total_video = _ffprobe_duration(mp4_out)
            summary = {
                "mode": "reuse-run",
                "run_dir": str(run_dir),
                "script_id": script_id,
                "captured_at": utc_iso(datetime.now(timezone.utc)),
                "edge_tts_invoked": False,
                "new_run_id": None,
                "reused": {"timing_manifest": str(run_dir / "timing_manifest.json"),
                           "master_wav": str(voice), "ass": str(ass_src)},
                "assets_dir": str(assets_dir),
                "bgm": str(bgm) if bgm else None,
                "bgm_volume_db": float(args.bgm_volume_db) if bgm else None,
                "bgm_loudnorm": False if bgm else None,
                "output_name": output_name,
                "scene_count": len(rows),
                "manifest_duration_sec": round(total, 3),
                "total_duration_sec": round(total_video, 3),
                "scenes": rows,
                "output_mp4": _relative_to_root(mp4_out, root),
                "mp4_size_bytes": mp4_out.stat().st_size,
                "commands": {"final_ffmpeg": shlex.join([str(c) for c in final_cmd]),
                             "audio_master": (shlex.join([str(c) for c in master_cmd])
                                              if master_cmd else None),
                             "cwd": str(tmp)},
            }
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

        summary_text = json.dumps(summary, ensure_ascii=False, indent=2) + "\n"
        # Resumen POR ARCHIVO DE SALIDA: varios ensamblados del mismo run acumulan MP4 en
        # output/ sin pisarse el resumen de cada uno.
        output_stem = Path(output_name).stem
        per_output_path = run_dir / f"reuse_summary_{output_stem}.json"
        per_output_path.write_text(summary_text, encoding="utf-8")
        # Copia canonica para consumidores que ya leian un unico reuse_summary.json.
        summary_path = run_dir / "reuse_summary.json"
        summary_path.write_text(summary_text, encoding="utf-8")
        print(f"[ok] {mp4_out} ({summary['mp4_size_bytes']} bytes, "
              f"{summary['total_duration_sec']}s, sin Edge TTS)")
        print(f"[ok] {per_output_path}")
        print(f"[ok] {summary_path} (copia de compatibilidad)")
        emit_event("despacho", "assemble_short", "DONE",
                   f"short exportado reuse-run ({summary['total_duration_sec']}s)", run_id=run_id,
                   meta={"mp4_size_bytes": summary["mp4_size_bytes"]})
        return 0
    except ConfigError as e:
        print(f"ERROR de configuracion: {e}", file=sys.stderr)
        return EXIT_CONFIG


def run(args, *, now_fn=lambda: datetime.now(timezone.utc), root: Path = PROJECT_ROOT) -> int:
    # Modo reutilizacion (--reuse-run): ni TTS, ni whisper, ni run_id nuevo (ver run_reuse).
    if getattr(args, "reuse_run", None):
        return run_reuse(args, root=root)
    root = Path(root)
    started = now_fn()
    run_id = "render_" + started.strftime("%Y%m%dT%H%M%SZ")

    bgm: Path | None = None
    try:
        validate_rate(args.rate)
        if not args.script:
            raise ConfigError("se requiere --script <script_storyboard.json> "
                              "(o --reuse-run <run_dir> para reutilizar un render previo)")
        script = load_script(Path(args.script))
        validate_script(script, root / SCRIPT_SCHEMA_REL)
        if args.bgm:
            bgm = Path(args.bgm).resolve()
            if not bgm.is_file():
                raise ConfigError(f"--bgm no existe o no es un archivo: {args.bgm}")
        if float(args.bgm_volume_db) > 0:
            raise ConfigError(f"--bgm-volume-db debe ser <= 0 (es atenuacion respecto a la voz): "
                              f"{args.bgm_volume_db}")
    except ConfigError as e:
        print(f"ERROR de configuracion: {e}", file=sys.stderr)
        return EXIT_CONFIG

    scenes = script["scenes"]
    script_id = str(script["script_id"])
    # la barra superior va SIEMPRE en mayusculas: el default es topic.upper() y un --top-title
    # explicito se normaliza igual para que el estilo no dependa de como lo escriba el operador.
    raw_title = (args.top_title if args.top_title is not None else str(script["topic"])).strip()
    top_title = ass_escape(raw_title).upper()[:TOP_TITLE_MAX_CHARS]
    if not top_title:
        print("ERROR de configuracion: --top-title vacio y el guion no tiene topic utilizable", file=sys.stderr)
        return EXIT_CONFIG

    # texto original del guion (con puntuacion) para cerrar bloques al final de frase: los
    # tokens de edge-tts/whisper llegan sin el punto, la coma o el signo de interrogacion.
    punctuation_text = " ".join(str(s.get("voiceover_text") or "") for s in scenes)

    assets: dict[int, Path] = {}
    if args.export_timing_only:
        assets_mode = "timing_only"
    elif args.placeholder_visuals:
        assets_mode = "placeholder"
    else:
        if not args.assets_dir:
            print("ERROR de configuracion: sin --placeholder-visuals se requiere --assets-dir "
                  "(o usa --placeholder-visuals para previsualizar a $0, o --export-timing-only)",
                  file=sys.stderr)
            return EXIT_CONFIG
        assets_dir = Path(args.assets_dir)
        if not assets_dir.is_dir():
            print(f"ERROR de configuracion: --assets-dir no existe o no es carpeta: {assets_dir}",
                  file=sys.stderr)
            return EXIT_CONFIG
        assets, missing = resolve_scene_assets(assets_dir, scenes)
        if missing:
            wanted = ", ".join(f"scene_{i:02d}.*" for i in missing)
            print(f"ERROR de configuracion: faltan activos para {len(missing)} escena(s): "
                  f"{', '.join(str(i) for i in missing)} (esperado {wanted} en {assets_dir})",
                  file=sys.stderr)
            return EXIT_CONFIG
        assets_mode = "assets"

    if args.dry_run:
        _print_plan(script, run_id=run_id, assets_mode=assets_mode, assets=assets,
                    args=args, top_title=top_title, root=root)
        emit_event("cabina_audio", "cabina", "DONE", "dry-run (sin TTS)", run_id=run_id,
                   meta={"dry_run": True})
        emit_event("despacho", "assemble_short", "DONE", "dry-run (sin ensamble)", run_id=run_id,
                   meta={"dry_run": True})
        return 0

    out_dir = root / "runs" / run_id / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = root / "data" / "tmp_media" / script_id
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)

    declared = {int(s["scene_index"]): float(s["duration_sec"]) for s in scenes}
    try:
        # 1) audio por escena (WordBoundary de edge-tts) -> recorte de silencio final -> maestro
        audio_parts: list[Path] = []
        scene_rows: list[dict] = []
        scene_words: list[list[dict]] = []
        scene_durations: list[float] = []
        cursor = 0.0
        boundary_events = 0
        emit_event("cabina_audio", "assemble_short", "WORKING",
                   f"TTS edge-tts por escena ({len(scenes)} escenas)", run_id=run_id)
        for pos, scene in enumerate(scenes, start=1):
            idx = int(scene["scene_index"])
            emit_event("cabina_audio", "assemble_short", "WORKING", f"Escena {idx:02d}",
                       run_id=run_id, progress=pos / len(scenes))
            text = str(scene.get("voiceover_text") or "").strip()
            wav = tmp / f"scene_{idx:02d}.wav"
            local_words: list[dict] = []
            if text:
                mp3 = tmp / f"scene_{idx:02d}.mp3"
                local_words = _tts_synthesize(text, args.voice, args.rate, mp3) or []
                if local_words:
                    # recorte determinista: corta exacto en la ultima palabra + colchon
                    word_end = max(float(w["end"]) for w in local_words)
                    trim_to_word_end(mp3, wav, word_end + TAIL_PAD_SEC)
                else:
                    trim_silence(mp3, wav)
            else:
                make_silent_scene(wav, declared[idx])
            dur = _ffprobe_duration(wav)
            # el offset de cada escena en el maestro es el cursor real (medido con ffprobe)
            global_words: list[dict] = []
            for w in local_words:
                start = cursor + float(w["start"])
                end = cursor + float(w["end"])
                end = max(end, start + SUBTITLE_MIN_WORD_SEC)
                if dur > 0:
                    end = min(end, cursor + dur)
                    end = max(end, start + SUBTITLE_MIN_WORD_SEC)
                global_words.append({"word": str(w.get("word", "")).strip(),
                                     "start": start, "end": end})
            boundary_events += len(local_words)
            scene_words.append(global_words)
            scene_durations.append(dur)
            audio_parts.append(wav)
            scene_rows.append({"scene_index": idx, "voiceover_text": text,
                               "audio_duration_sec": round(dur, 3),
                               "start_sec": round(cursor, 3),
                               "end_sec": round(cursor + dur, 3)})
            cursor += dur

        master = tmp / "master.wav"
        concat_audio(audio_parts, master, tmp / "audio_list.txt")
        total_audio = _ffprobe_duration(master)

        # 2) palabras: WordBoundary de edge-tts (sin Whisper); fallback automatico si hubo 0 eventos
        whisper_fallback = boundary_events == 0
        if whisper_fallback:
            whisper_words = _whisper_words(master, args.whisper_model, args.language)
            scene_words = _distribute_words_to_scenes(whisper_words, scene_rows)
            word_source = "faster-whisper"
        else:
            word_source = "edge-tts-wordboundary"
        words = [w for sw in scene_words for w in sw]

        ass_text = build_ass(script_id, top_title, words, total_audio,
                             punctuation_text=punctuation_text)
        ass_out = out_dir / f"{script_id}.ass"
        ass_out.write_text(ass_text, encoding="utf-8")
        (tmp / "subs.ass").write_text(ass_text, encoding="utf-8")
        emit_event("cabina_audio", "assemble_short", "DONE",
                   f"audio maestro + subtitulos ({word_source})", run_id=run_id,
                   meta={"word_source": word_source, "words": len(words)})

        # 3) audio maestro final: BGM opcional en loop con fade-out + loudnorm (-14 LUFS)
        master_norm = tmp / "master_norm.wav"
        master_cmd = build_master_audio(master, master_norm, bgm=bgm,
                                        bgm_volume_db=float(args.bgm_volume_db),
                                        duration_sec=total_audio)
        master_out = out_dir / "master.wav"
        shutil.copyfile(master_norm, master_out)

        if args.export_timing_only:
            manifest = build_timing_manifest(
                script, scene_rows, scene_words, scene_durations, root=root,
                out_dir=out_dir, ass_out=ass_out, master_out=master_out)
            manifest_path = root / "runs" / run_id / "timing_manifest.json"
            manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                                     encoding="utf-8")
            print(f"[ok] {manifest_path} ({manifest['total_frames']} frames @ {FPS}fps, "
                  f"{manifest['total_duration_sec']}s)")
            print(f"[ok] {master_out}")
            print(f"[ok] {ass_out} ({len(group_word_blocks(words, punctuation_text=punctuation_text))} "
                  f"bloques de subtitulo, {word_source})")
            return 0

        # 4) clips de video por escena (despacho)
        emit_event("despacho", "assemble_short", "WORKING", "Ensamblando video final",
                   run_id=run_id)
        clips: list[Path] = []
        for row in scene_rows:
            idx = row["scene_index"]
            dur = row["audio_duration_sec"]
            clip = tmp / f"clip_{idx:02d}.mp4"
            if assets_mode == "placeholder":
                build_placeholder_clip(next(s for s in scenes if int(s["scene_index"]) == idx),
                                       dur, clip, cwd=tmp)
            else:
                asset = assets[idx]
                if asset.suffix.lower() in VIDEO_EXTS:
                    build_video_clip(asset, dur, clip)
                else:
                    # alternado POR ESCENA (impar acerca, par aleja): independiente del tipo de activo
                    build_image_clip(asset, dur, clip, zoom_in=(idx % 2 == 1))
            row["clip_duration_sec"] = dur
            row["asset"] = "placeholder" if assets_mode == "placeholder" else asset.name
            clips.append(clip)

        # 5) concatenar, quemar subtitulos, mezclar audio normalizado y exportar
        concat_video(clips, tmp / "concat.mp4", tmp / "video_list.txt")
        mp4_out = out_dir / f"{script_id}.mp4"
        final_cmd = burn_and_mux(tmp / "concat.mp4", master_norm, "subs.ass", mp4_out, cwd=tmp)

        total_video = _ffprobe_duration(mp4_out)
        summary = {
            "run_id": run_id,
            "status": "ok",
            "script_id": script_id,
            "captured_at": utc_iso(now_fn()),
            "assets_mode": assets_mode,
            "voice": args.voice,
            "rate": args.rate,
            "whisper_model": args.whisper_model,
            "language": args.language,
            "top_title": top_title,
            "bgm": str(bgm) if bgm else None,
            "bgm_volume_db": float(args.bgm_volume_db) if bgm else None,
            "scene_count": len(scene_rows),
            "total_duration_sec": round(total_video, 3),
            "audio_duration_sec": round(total_audio, 3),
            "declared_duration_sec": round(sum(declared.values()), 3),
            "scenes": scene_rows,
            "subtitles": {"style": "ass",
                          "word_blocks": len(group_word_blocks(words, punctuation_text=punctuation_text)),
                          "words": len(words), "word_source": word_source,
                          "whisper_fallback": whisper_fallback},
            "output_mp4": str(mp4_out.relative_to(root)),
            "output_ass": str(ass_out.relative_to(root)),
            "master_audio": str(master_out.relative_to(root)),
            "mp4_size_bytes": mp4_out.stat().st_size,
            "command": {"final_ffmpeg": shlex.join([str(c) for c in final_cmd]),
                        "audio_master": shlex.join([str(c) for c in master_cmd]),
                        "cwd": str(tmp), "status": "ok"},
        }
        (root / "runs" / run_id / "render_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[ok] {mp4_out} ({summary['mp4_size_bytes']} bytes, {summary['total_duration_sec']}s)")
        print(f"[ok] {ass_out} ({summary['subtitles']['word_blocks']} bloques de subtitulo, {word_source})")
        print(f"[ok] {root / 'runs' / run_id / 'render_summary.json'}")
        emit_event("despacho", "assemble_short", "DONE",
                   f"short exportado ({summary['total_duration_sec']}s)", run_id=run_id,
                   meta={"mp4_size_bytes": summary["mp4_size_bytes"]})
        return 0
    except Exception:
        emit_event("despacho", "assemble_short", "ERROR", "fallo en el ensamble final",
                   run_id=run_id)
        raise
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return run(args)
    except ConfigError as e:
        print(f"ERROR de configuracion: {e}", file=sys.stderr)
        return EXIT_CONFIG
    except ToolError as e:
        print(f"ERROR de herramienta: {e}", file=sys.stderr)
        return EXIT_TOOL


if __name__ == "__main__":
    sys.exit(main())

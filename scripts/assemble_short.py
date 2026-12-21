#!/usr/bin/env python3
"""short-assembler: script_storyboard.json -> MP4 vertical 1080x1920 (YouTube Shorts), 100% local ($0).

Cadena de montaje:
1. Valida el guion contra schemas/script_storyboard.json y resuelve activos (o tarjetas placeholder).
2. Sintetiza la voz ESCENA POR ESCENA con edge-tts (asi cada cambio de escena cae exacto en el
   cambio de frase), recorta silencios de borde con ffmpeg (silenceremove) y concatena el audio maestro.
3. Transcribe el audio maestro con faster-whisper (word_timestamps) y escribe un .ass con barra de
   titulo fija arriba + subtitulos dinamicos abajo (bloques de 1-2 palabras), sincronizados al ms.
4. Construye un clip 1080x1920@30fps por escena (imagen con zoompan alternado, video .mp4 recortado
   al audio, o tarjeta oscura de previsualizacion).
5. Concatena, normaliza el audio (loudnorm, -14 LUFS), quema los subtitulos y exporta a
   runs/<run_id>/output/{<script_id>.mp4, <script_id>.ass} + runs/<run_id>/render_summary.json.
6. Los intermedios viven en data/tmp_media/<script_id>/ y se borran SIEMPRE (try/finally).

Uso:
    .venv/bin/python scripts/assemble_short.py --script runs/script_.../scripts/x.json \
        --placeholder-visuals --dry-run
    .venv/bin/python scripts/assemble_short.py --script ... --assets-dir assets/mi_short \
        --top-title "MI TITULAR"
"""
from __future__ import annotations

import argparse
import json
import math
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

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_SCHEMA_REL = Path("schemas") / "script_storyboard.json"

WIDTH = 1080
HEIGHT = 1920
FPS = 30
SILENCE_THRESHOLD = "-45dB"
SILENCE_HEAD_KEEP_SEC = 0.05
SILENCE_TAIL_KEEP_SEC = 0.08
LOUDNORM = "loudnorm=I=-14:TP=-1.5:LRA=11"
CRF = "20"
ASS_FONT = "DejaVu Sans"
TOP_TITLE_MAX_CHARS = 70
ASS_MIN_BLOCK_SEC = 0.12
ZOOM_STEP = 0.0010
ZOOM_MAX = 1.10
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


def group_word_blocks(words: list[dict], max_words: int = 2, max_span_sec: float = 1.1) -> list[dict]:
    """Agrupa palabras de whisper en bloques de 1-2 palabras con timestamps en segundos."""
    cleaned = []
    for w in words:
        text = str(w.get("word", w.get("text", ""))).strip()
        if not text:
            continue
        start = float(w["start"])
        end = float(w["end"]) if w.get("end") is not None else start + ASS_MIN_BLOCK_SEC
        cleaned.append({"text": text, "start": start, "end": max(end, start + 0.01)})
    cleaned.sort(key=lambda w: w["start"])

    blocks: list[list[dict]] = []
    current: list[dict] = []
    for w in cleaned:
        if not current:
            current = [w]
            continue
        span = w["end"] - current[0]["start"]
        if len(current) < max_words and span <= max_span_sec:
            current.append(w)
        else:
            blocks.append(current)
            current = [w]
    if current:
        blocks.append(current)

    out = []
    for i, block in enumerate(blocks):
        start = block[0]["start"]
        end = max(block[-1]["end"], start + ASS_MIN_BLOCK_SEC)
        if i + 1 < len(blocks):
            end = min(end, max(blocks[i + 1][0]["start"], start + ASS_MIN_BLOCK_SEC))
        out.append({"start": start, "end": end, "text": " ".join(b["text"] for b in block)})
    return out


ASS_HEADER_TMPL = """[Script Info]
Title: {title}
ScriptType: v4.00+
WrapStyle: 0
ScaledBorderAndShadow: yes
PlayResX: {width}
PlayResY: {height}

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: TopTitle,{font},44,&H00FFFFFF,&H000000FF,&H00000000,&H8C000000,-1,0,0,0,100,100,1,0,3,14,0,8,50,50,36,1
Style: Words,{font},92,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,-1,0,0,0,100,100,1,0,1,8,0,2,80,80,240,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def build_ass(script_id: str, top_title: str, words: list[dict], total_duration_sec: float) -> str:
    """Genera el .ass: barra de titulo fija arriba + subtitulos por bloques de 1-2 palabras abajo."""
    title = ass_escape(top_title)[:TOP_TITLE_MAX_CHARS] or ass_escape(script_id)
    lines = [ASS_HEADER_TMPL.format(title=ass_escape(script_id), width=WIDTH, height=HEIGHT, font=ASS_FONT)]
    end_total = fmt_ass_time(total_duration_sec)
    lines.append(f"Dialogue: 0,{fmt_ass_time(0.0)},{end_total},TopTitle,,0,0,0,,{title}")
    for block in group_word_blocks(words):
        text = ass_escape(block["text"])
        if not text:
            continue
        lines.append(f"Dialogue: 0,{fmt_ass_time(block['start'])},{fmt_ass_time(block['end'])},"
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


def _tts_synthesize(text: str, voice: str, rate: str, out_path: Path) -> None:
    """Voz neuronal de edge-tts (red). Aislado para poder mockearlo en tests offline."""
    import asyncio

    import edge_tts  # import perezoso: dry-run y tests no lo necesitan

    async def _go() -> None:
        communicate = edge_tts.Communicate(text, voice, rate=rate)
        await communicate.save(str(out_path))

    try:
        asyncio.run(_go())
    except Exception as e:  # noqa: BLE001 - se re-empaqueta con contexto
        raise ToolError(f"edge-tts fallo al sintetizar la voz {voice!r}: {e}") from e
    if not out_path.is_file() or out_path.stat().st_size == 0:
        raise ToolError(f"edge-tts no genero audio para {out_path}")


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
    """Recorta silencios excesivos en los bordes del audio de una escena (conserva respiracion breve)."""
    af = (f"silenceremove=start_periods=1:start_threshold={SILENCE_THRESHOLD}"
          f":start_silence={SILENCE_HEAD_KEEP_SEC},"
          f"areverse,"
          f"silenceremove=start_periods=1:start_threshold={SILENCE_THRESHOLD}"
          f":start_silence={SILENCE_TAIL_KEEP_SEC},"
          f"areverse")
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src),
              "-af", af, "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le", str(dst)])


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


# ------------------------------------------------------------------------------- video
def build_image_clip(asset: Path, duration_sec: float, out: Path, *, zoom_in: bool) -> None:
    frames = max(1, int(round(duration_sec * FPS)))
    if zoom_in:
        zexpr = f"min({ZOOM_MAX},1.0+{ZOOM_STEP}*on)"
    else:
        zexpr = f"max(1.0,{ZOOM_MAX}-{ZOOM_STEP}*on)"
    vf = (f"scale={WIDTH * 2}:{HEIGHT * 2}:force_original_aspect_ratio=increase,"
          f"crop={WIDTH * 2}:{HEIGHT * 2},"
          f"zoompan=z='{zexpr}':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)':"
          f"d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS},setsar=1,format=yuv420p")
    _run_cmd(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(asset),
              "-vf", vf, "-t", f"{duration_sec:.3f}", "-an",
              "-c:v", "libx264", "-preset", "veryfast", "-crf", CRF, "-pix_fmt", "yuv420p",
              "-r", str(FPS), str(out)])


def build_video_clip(asset: Path, duration_sec: float, out: Path) -> None:
    vf = (f"scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=increase,"
          f"crop={WIDTH}:{HEIGHT},fps={FPS},setsar=1,format=yuv420p")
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
    vf = ",".join([
        "drawbox=x=64:y=112:w=96:h=6:color=0x2DD4BF:t=fill",
        f"drawtext=textfile=ph_{idx:02d}_idx.txt:fontcolor=0x5EEAD4:fontsize=44:x=64:y=140",
        f"drawtext=textfile=ph_{idx:02d}_text.txt:fontcolor=0xF8FAFC:fontsize=88:line_spacing=20:"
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
    """Quema el .ass, mezcla el audio maestro normalizado y exporta el MP4 final."""
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
           "-i", video.name, "-i", audio.name,
           "-vf", f"ass={ass_name}",
           "-af", LOUDNORM,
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
    p.add_argument("--script", required=True, help="ruta a un script_storyboard.json valido")
    p.add_argument("--assets-dir", default=None,
                   help="carpeta con scene_01.(png|jpg|jpeg|webp|mp4) ... scene_NN.*")
    p.add_argument("--placeholder-visuals", action="store_true",
                   help="sin --assets-dir: genera tarjetas oscuras 1080x1920 con scene_index y on_screen_text")
    p.add_argument("--voice", default="es-MX-JorgeNeural", help="voz de edge-tts (default es-MX-JorgeNeural)")
    p.add_argument("--rate", default="+10%", help="ritmo de la voz, p. ej. +10%% (default +10%%)")
    p.add_argument("--top-title", default=None,
                   help="barra fija superior; por defecto usa topic.upper() del guion")
    p.add_argument("--whisper-model", default="base", help="modelo de faster-whisper (default base)")
    p.add_argument("--language", default="es", help="idioma de la narracion para faster-whisper (default es)")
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
    print(f"[dry-run] assets_mode={assets_mode} "
          f"assets_dir={args.assets_dir if args.assets_dir else '(ninguno)'}")
    if assets_mode == "assets":
        print(f"[dry-run] activos resueltos={len(assets)}/{len(scenes)}")
        for scene in scenes:
            idx = int(scene["scene_index"])
            print(f"[dry-run]   escena {idx:02d} -> {assets[idx]}")
    else:
        print("[dry-run] se generaran tarjetas placeholder 1080x1920 (indice + on_screen_text)")
    print(f"[dry-run] salida planificada: runs/{run_id}/output/{script['script_id']}.mp4")
    print(f"[dry-run] salida planificada: runs/{run_id}/output/{script['script_id']}.ass")
    print(f"[dry-run] resumen: {root / 'runs' / run_id / 'render_summary.json'}")
    print("[dry-run] intermedios: data/tmp_media/<script_id>/ (se borran siempre)")
    print("[dry-run] sin audio, sin video, sin red: nada escrito en disco")


def run(args, *, now_fn=lambda: datetime.now(timezone.utc), root: Path = PROJECT_ROOT) -> int:
    root = Path(root)
    started = now_fn()
    run_id = "render_" + started.strftime("%Y%m%dT%H%M%SZ")

    try:
        validate_rate(args.rate)
        script = load_script(Path(args.script))
        validate_script(script, root / SCRIPT_SCHEMA_REL)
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

    assets: dict[int, Path] = {}
    if args.placeholder_visuals:
        assets_mode = "placeholder"
    else:
        if not args.assets_dir:
            print("ERROR de configuracion: sin --placeholder-visuals se requiere --assets-dir "
                  "(o usa --placeholder-visuals para previsualizar a $0)", file=sys.stderr)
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
        return 0

    out_dir = root / "runs" / run_id / "output"
    out_dir.mkdir(parents=True, exist_ok=True)
    tmp = root / "data" / "tmp_media" / script_id
    if tmp.exists():
        shutil.rmtree(tmp, ignore_errors=True)
    tmp.mkdir(parents=True, exist_ok=True)

    declared = {int(s["scene_index"]): float(s["duration_sec"]) for s in scenes}
    try:
        # 1) audio por escena -> recorte de silencios -> audio maestro
        audio_parts: list[Path] = []
        scene_rows: list[dict] = []
        for scene in scenes:
            idx = int(scene["scene_index"])
            text = str(scene.get("voiceover_text") or "").strip()
            wav = tmp / f"scene_{idx:02d}.wav"
            if text:
                mp3 = tmp / f"scene_{idx:02d}.mp3"
                _tts_synthesize(text, args.voice, args.rate, mp3)
                trim_silence(mp3, wav)
            else:
                make_silent_scene(wav, declared[idx])
            audio_parts.append(wav)
            scene_rows.append({"scene_index": idx, "voiceover_text": text,
                               "audio_duration_sec": round(_ffprobe_duration(wav), 3)})

        master = tmp / "master.wav"
        concat_audio(audio_parts, master, tmp / "audio_list.txt")
        total_audio = _ffprobe_duration(master)

        # 2) subtitulos desde el audio maestro
        words = _whisper_words(master, args.whisper_model, args.language)
        ass_text = build_ass(script_id, top_title, words, total_audio)
        ass_out = out_dir / f"{script_id}.ass"
        ass_out.write_text(ass_text, encoding="utf-8")
        (tmp / "subs.ass").write_text(ass_text, encoding="utf-8")

        # 3) clips por escena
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

        # 4) concatenar, quemar subtitulos, normalizar audio y exportar
        concat_video(clips, tmp / "concat.mp4", tmp / "video_list.txt")
        mp4_out = out_dir / f"{script_id}.mp4"
        final_cmd = burn_and_mux(tmp / "concat.mp4", master, "subs.ass", mp4_out, cwd=tmp)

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
            "scene_count": len(scene_rows),
            "total_duration_sec": round(total_video, 3),
            "audio_duration_sec": round(total_audio, 3),
            "declared_duration_sec": round(sum(declared.values()), 3),
            "scenes": scene_rows,
            "subtitles": {"style": "ass", "word_blocks": len(group_word_blocks(words)),
                          "words": len(words)},
            "output_mp4": str(mp4_out.relative_to(root)),
            "output_ass": str(ass_out.relative_to(root)),
            "mp4_size_bytes": mp4_out.stat().st_size,
            "command": {"final_ffmpeg": shlex.join([str(c) for c in final_cmd]),
                        "cwd": str(tmp), "status": "ok"},
        }
        (root / "runs" / run_id / "render_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[ok] {mp4_out} ({summary['mp4_size_bytes']} bytes, {summary['total_duration_sec']}s)")
        print(f"[ok] {ass_out} ({summary['subtitles']['word_blocks']} bloques de subtitulo)")
        print(f"[ok] {root / 'runs' / run_id / 'render_summary.json'}")
        return 0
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

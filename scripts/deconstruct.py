#!/usr/bin/env python3
"""multimodal-deconstructor: extrae senales fisicas + 3 keyframes y genera una pattern_card.

Etapa 1 (fisica, Python puro): descarga temporal, cortes de escena, silencio, transcripcion
local y keyframes exactos. Etapa 2 (multimodal): clasificacion via OpenRouter + auditoria de
plagio (max_verbatim_words) + validacion contra schemas/pattern_card.json.

Uso:
    .venv/bin/python scripts/deconstruct.py --video-id <id> --dry-run
    .venv/bin/python scripts/deconstruct.py --video-id <id> --extract-only
    .venv/bin/python scripts/deconstruct.py --video-id <id>
"""
from __future__ import annotations

import argparse
import base64
import json
import math
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv
from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import db  # noqa: E402
import schema_utils  # noqa: E402
from llm_client import ConfigError, call_llm, resolve_provider  # noqa: E402

try:  # telemetria de fabrica (opcional): jamas debe romper el pipeline
    from factory_events import emit_event  # noqa: E402
except Exception:  # pragma: no cover
    def emit_event(*a, **k):  # type: ignore[misc]
        return None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_PATH = PROJECT_ROOT / "schemas" / "pattern_card.json"
SCHEMA_VERSION = "1.0"
SOURCE = "deconstruct/1.0"
MIN_DURATION = 3.5
MAX_VERBATIM = 15
KEYFRAME_TOKEN_ESTIMATE = 3000   # tokens de entrada estimados de los 3 keyframes
OUTPUT_TOKEN_ESTIMATE = 1100     # tokens de salida estimados (pattern_card)

# USD por 1M tokens (input, output). Precios reales de OpenRouter.
MODEL_PRICES = {
    "google/gemini-3.7-flash": (0.75, 3.75),
    "google/gemini-3.8-flash": (0.83, 4.12),
}

# Override opcional de precios por entorno.
LLM_PRICES_ENV = "LLM_MODEL_PRICES_JSON"

HOOK_TYPES = ["pregunta", "afirmacion_polemica", "promesa_de_resultado", "curiosidad_abierta",
              "demostracion_visual", "historia_en_media_res", "dato_sorprendente", "otro"]
NARRATIVE_ARCS = ["problema_solucion", "lista_pasos", "antes_despues", "historia_giro",
                  "mito_realidad", "demostracion_continua", "otro"]
CLOSING_TYPES = ["cta_explicito", "bucle_al_inicio", "cierre_abierto", "resumen",
                 "giro_final", "sin_cierre_claro", "otro"]

SYSTEM_PROMPT = (
    "Eres un analista de retencion de videos cortos. Devuelve JSON estricto (sin markdown) con dos claves:\n"
    "- visual_hook_keyframes: objeto con frame_0_5s, frame_1_5s, frame_3_0s; cada uno una descripcion "
    "objetiva (<=400 caracteres) de lo que se ve en ese frame exacto.\n"
    "- narrative_structure: objeto con hook_type (uno de: " + ", ".join(HOOK_TYPES) + "), "
    "narrative_arc (uno de: " + ", ".join(NARRATIVE_ARCS) + "), closing_type (uno de: " + ", ".join(CLOSING_TYPES) + "), "
    "y retention_hypothesis con label exactamente \"[HIPÓTESIS]\" y text (<=600 caracteres).\n"
    "No inventes contenido que no este en los frames o en la transcripcion. No copies frases literales largas de la transcripcion."
)


class SchemaValidationError(Exception):
    """Un registro no cumple schemas/pattern_card.json."""


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------------------- funciones puras
def normalize_words(text: str) -> list[str]:
    return re.findall(r"[a-z0-9áéíóúüñ]+", text.lower())


def _longest_common_word_run(a: list[str], b: list[str]) -> int:
    m, n = len(a), len(b)
    if m == 0 or n == 0:
        return 0
    prev = [0] * (n + 1)
    best = 0
    for i in range(1, m + 1):
        curr = [0] * (n + 1)
        for j in range(1, n + 1):
            if a[i - 1] == b[j - 1]:
                curr[j] = prev[j - 1] + 1
                best = max(best, curr[j])
        prev = curr
    return best


def compute_max_verbatim_words(transcript_text: str, generated_texts) -> int:
    """Racha maxima de palabras consecutivas exactas compartidas entre el texto generado y la transcripcion."""
    if isinstance(generated_texts, str):
        generated_texts = [generated_texts]
    t = normalize_words(transcript_text)
    if not t:
        return 0
    best = 0
    for g in generated_texts:
        best = max(best, _longest_common_word_run(t, normalize_words(g)))
    return best


def compute_cuts_metrics(cut_times: list[float], duration_sec: float) -> tuple[float, float]:
    n = len(cut_times)
    if n == 0:
        return 0.0, duration_sec
    avg_shot = duration_sec / (n + 1)
    cuts_per_10s = (n / duration_sec) * 10.0
    return cuts_per_10s, avg_shot


def compute_silence_ratio(silence_durations: list[float], duration_sec: float) -> float:
    if duration_sec <= 0:
        return 0.0
    return min(1.0, max(0.0, sum(silence_durations) / duration_sec))


def compute_wpm_first_3s(word_timestamps) -> float:
    count = sum(1 for (start, _end, _word) in word_timestamps if start < 3.0)
    return (count / 3.0) * 60.0


def estimate_tokens(text: str) -> int:
    return max(1, math.ceil(len(text) / 4))


def estimate_usd(model: str, tokens_in: int, tokens_out: int, prices: dict | None = None) -> float:
    prices = prices or MODEL_PRICES
    if model not in prices:
        raise ConfigError(f"modelo {model!r} no registrado en MODEL_PRICES: no se puede estimar el costo")
    pin, pout = prices[model]
    return (tokens_in * pin + tokens_out * pout) / 1_000_000.0


def load_model_prices(env: dict | None = None) -> dict:
    """MODEL_PRICES + extras de LLM_MODEL_PRICES_JSON ({'modelo': [usd_1m_in, usd_1m_out]})."""
    env = os.environ if env is None else env
    prices = dict(MODEL_PRICES)
    raw = env.get(LLM_PRICES_ENV)
    if not raw:
        return prices
    try:
        extra = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{LLM_PRICES_ENV} no es JSON valido: {exc}") from exc
    if not isinstance(extra, dict):
        raise ConfigError(f"{LLM_PRICES_ENV} debe ser un objeto {{modelo: [usd_in, usd_out]}}")
    for model, pair in extra.items():
        if (not isinstance(pair, (list, tuple)) or len(pair) != 2
                or not all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in pair)):
            raise ConfigError(f"{LLM_PRICES_ENV}[{model!r}] debe ser [usd_in, usd_out] numericos")
        prices[str(model)] = (float(pair[0]), float(pair[1]))
    return prices


# ----------------------------------------------------------------------------- config / env
def load_config(path: Path) -> dict:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ConfigError("config debe ser un mapa")
    return data


def resolve_max_usd(args_max_usd, cfg: dict, env_max_usd) -> float:
    if args_max_usd is not None:
        val = float(args_max_usd)
    else:
        vals = []
        lb = (cfg.get("llm_budget") or {}).get("max_daily_usd")
        if lb is not None:
            vals.append(float(lb))
        if env_max_usd is not None:
            vals.append(float(env_max_usd))
        if not vals:
            raise ConfigError("sin tope de presupuesto: define --max-usd, llm_budget.max_daily_usd o MAX_DAILY_USD")
        val = min(vals)
    if val <= 0:
        raise ConfigError(f"--max-usd debe ser > 0 (es {val})")
    return val


# ----------------------------------------------------------------------------- operaciones externas (mockeables)
def default_ydl_factory(opts):
    import yt_dlp
    return yt_dlp.YoutubeDL(opts)


def download_video(ydl_factory, video_url: str, out_path: Path) -> Path:
    """Descarga y devuelve el Path real del archivo de video descargado."""
    opts = {"format": "bv*[height<=720]+ba/b[height<=720]/b",
            "outtmpl": str(out_path.with_suffix(".%(ext)s")),
            "merge_output_format": "mp4", "quiet": True, "no_warnings": True}
    with ydl_factory(opts) as ydl:
        ydl.download([video_url])
    candidates = [p for p in out_path.parent.iterdir()
                  if p.is_file() and p.suffix.lower() in (".mp4", ".mkv", ".webm", ".mov")]
    if len(candidates) != 1:
        raise RuntimeError(f"no se encontro un unico archivo de video descargado en {out_path.parent}")
    return candidates[0]


def run_ffmpeg(args: list[str], **kw) -> subprocess.CompletedProcess:
    proc = subprocess.run(["ffmpeg", *args], capture_output=True, text=True, **kw)
    if proc.returncode != 0:
        tail = "\n".join((proc.stderr or "").splitlines()[-5:])
        raise RuntimeError(f"ffmpeg fallo (returncode={proc.returncode}): {tail}")
    return proc


def detect_scene_cuts(video_path: Path) -> list[float]:
    from scenedetect import ContentDetector, SceneManager, open_video
    video = open_video(str(video_path))
    sm = SceneManager()
    sm.add_detector(ContentDetector())
    sm.detect_scenes(video)
    scenes = sm.get_scene_list()
    return [scene[0].seconds for scene in scenes[1:]]


def measure_silence(video_path: Path) -> list[float]:
    proc = run_ffmpeg(["-i", str(video_path), "-af", "silencedetect=noise=-35dB:d=0.35",
                       "-f", "null", "-"])
    durations = []
    for line in proc.stderr.splitlines():
        m = re.search(r"silence_duration:\s*([\d.]+)", line)
        if m:
            durations.append(float(m.group(1)))
    return durations


def extract_audio(video_path: Path, wav_path: Path) -> None:
    run_ffmpeg(["-y", "-i", str(video_path), "-vn", "-ac", "1", "-ar", "16000",
                "-f", "wav", str(wav_path)])
    if not wav_path.exists() or wav_path.stat().st_size <= 0:
        raise RuntimeError(f"audio no generado o vacio: {wav_path}")


def make_whisper_model(model_name: str):
    from faster_whisper import WhisperModel
    return WhisperModel(model_name, device="cpu", compute_type="int8")


def transcribe_audio(whisper_model, wav_path: Path) -> tuple[str, list]:
    """Devuelve (transcript_text, word_timestamps). word_timestamps: lista de (start, end, word)."""
    segments, _info = whisper_model.transcribe(str(wav_path), word_timestamps=True)
    text_parts = []
    words = []
    for seg in segments:
        text_parts.append(seg.text.strip())
        for w in (seg.words or []):
            words.append((w.start, w.end, w.word))
    return " ".join(t for t in text_parts if t), words


def extract_keyframes(video_path: Path, out_dir: Path) -> list[Path]:
    paths = []
    for label, t in (("frame_0_5s", 0.5), ("frame_1_5s", 1.5), ("frame_3_0s", 3.0)):
        out = out_dir / f"{label}.jpg"
        run_ffmpeg(["-y", "-ss", str(t), "-i", str(video_path), "-frames:v", "1",
                    "-vf", "scale='min(512,iw)':-2", "-q:v", "3", str(out)])
        if not out.exists() or out.stat().st_size <= 0:
            raise RuntimeError(f"keyframe no generado o vacio: {out}")
        paths.append(out)
    return paths


def encode_keyframe(path: Path) -> str:
    data = base64.b64encode(Path(path).read_bytes()).decode()
    return f"data:image/jpeg;base64,{data}"


# ----------------------------------------------------------------------------- validacion
def load_validator() -> Draft202012Validator:
    schema = json.loads(SCHEMA_PATH.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=schema_utils.make_format_checker())


def validate_record(validator, record) -> None:
    errors = sorted(validator.iter_errors(record), key=lambda e: list(e.path))
    if errors:
        detail = "; ".join(f"{'/'.join(map(str, e.path)) or '<raiz>'}: {e.message}" for e in errors[:5])
        raise SchemaValidationError(f"video_id={record.get('video_id')!r}: {detail}")


# ----------------------------------------------------------------------------- LLM
def build_user_text(transcript_text: str, physical_metrics: dict) -> str:
    return (f"Transcripcion:\n{transcript_text}\n\n"
            f"Metricas fisicas:\n{json.dumps(physical_metrics, ensure_ascii=False)}")


def build_payload(model: str, transcript_text: str, physical_metrics: dict, data_urls: list[str]) -> dict:
    content = [{"type": "text", "text": build_user_text(transcript_text, physical_metrics)}]
    for url in data_urls:
        content.append({"type": "image_url", "image_url": {"url": url}})
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": content},
        ],
        "response_format": {"type": "json_object"},
    }


def parse_llm_response(resp: dict) -> dict:
    content = resp["choices"][0]["message"]["content"]
    if isinstance(content, str):
        s = content.strip()
        if s.startswith("```"):
            s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
            s = re.sub(r"\s*```$", "", s)
        return json.loads(s)
    return content


def collect_generated_texts(data: dict) -> list[str]:
    texts = []
    v = data.get("visual_hook_keyframes") or {}
    for k in ("frame_0_5s", "frame_1_5s", "frame_3_0s"):
        if v.get(k):
            texts.append(v[k])
    n = data.get("narrative_structure") or {}
    rh = n.get("retention_hypothesis") or {}
    if rh.get("text"):
        texts.append(rh["text"])
    return texts


# ----------------------------------------------------------------------------- orquestacion
def run(args, *, now_fn=lambda: datetime.now(timezone.utc), root: Path = PROJECT_ROOT,
        db_path: Path | None = None, env: dict | None = None) -> int:
    env = os.environ if env is None else env
    cfg = load_config(Path(args.config))
    max_usd = resolve_max_usd(args.max_usd, cfg, env.get("MAX_DAILY_USD"))

    started = now_fn()
    run_id = "deconstruct_" + started.strftime("%Y%m%dT%H%M%SZ")
    captured_at = utc_iso(started)
    emit_event("cirujano", "deconstruct", "WORKING",
               f"Deconstruccion multimodal de {args.platform}/{args.video_id}",
               run_id=run_id, meta={"model": args.model})

    dbp = db_path or (Path(args.db) if Path(args.db).is_absolute() else root / args.db)
    conn = db.connect(dbp)
    row = conn.execute(
        "SELECT * FROM video_snapshots WHERE platform=? AND video_id=? ORDER BY captured_at DESC LIMIT 1",
        (args.platform, args.video_id)).fetchone()
    if row is None:
        conn.close()
        print(f"ERROR: video {args.platform}/{args.video_id} no existe en SQLite", file=sys.stderr)
        emit_event("cirujano", "deconstruct", "ERROR",
                   f"video {args.platform}/{args.video_id} no existe en SQLite", run_id=run_id)
        return 2
    duration = row["duration_sec"]
    video_url = row["url"]
    conn.close()  # ya no se necesita SQLite

    if duration < MIN_DURATION:
        print(f"ERROR: video demasiado corto para extraer keyframes a 0.5s, 1.5s y 3.0s "
              f"(duration_sec={duration})", file=sys.stderr)
        emit_event("cirujano", "deconstruct", "ERROR",
                   f"video demasiado corto (duration_sec={duration})", run_id=run_id)
        return 2

    if args.dry_run:
        est_tokens_in = estimate_tokens(SYSTEM_PROMPT) + max(1, int(duration * 3)) + KEYFRAME_TOKEN_ESTIMATE
        est_usd = estimate_usd(args.model, est_tokens_in, OUTPUT_TOKEN_ESTIMATE, prices=load_model_prices(env))
        print(f"[dry-run] video_id={args.video_id} platform={args.platform} duration_sec={duration}")
        print(f"[dry-run] model={args.model} whisper_model={args.whisper_model}")
        print(f"[dry-run] max_usd={max_usd} estimado={est_usd:.6f} USD (tokens_in~{est_tokens_in}, tokens_out~{OUTPUT_TOKEN_ESTIMATE})")
        print("[dry-run] plan: descargar -> cortes/silencio/transcripcion -> 3 keyframes -> OpenRouter -> pattern_card")
        emit_event("cirujano", "deconstruct", "DONE", "dry-run (sin descarga ni LLM)",
                   run_id=run_id, meta={"dry_run": True})
        return 0

    tmp_dir = root / "data" / "tmp_media" / args.video_id
    tmp_dir.mkdir(parents=True, exist_ok=True)
    try:
        video_path = download_video(default_ydl_factory, video_url, tmp_dir / "video.mp4")

        cut_times = detect_scene_cuts(video_path)
        cuts_per_10s, avg_shot_sec = compute_cuts_metrics(cut_times, duration)
        silence_ratio = compute_silence_ratio(measure_silence(video_path), duration)

        wav_path = tmp_dir / "audio.wav"
        extract_audio(video_path, wav_path)
        whisper_model = make_whisper_model(args.whisper_model)
        transcript_text, word_timestamps = transcribe_audio(whisper_model, wav_path)
        wpm_first_3s = compute_wpm_first_3s(word_timestamps)

        keyframe_paths = extract_keyframes(video_path, tmp_dir)

        physical_metrics = {
            "cuts_per_10s": cuts_per_10s,
            "avg_shot_sec": avg_shot_sec,
            "wpm_first_3s": wpm_first_3s,
            "silence_ratio": silence_ratio,
        }
        emit_event("cirujano", "deconstruct", "WORKING",
                   "Transcripcion + keyframes listos", run_id=run_id, progress=0.6,
                   meta={"keyframes": len(keyframe_paths)})

        if args.extract_only:
            runs_dir = root / "runs" / run_id
            kf_dir = runs_dir / "keyframes"
            kf_dir.mkdir(parents=True, exist_ok=True)
            saved = []
            for p in keyframe_paths:
                dst = kf_dir / p.name
                shutil.copy2(p, dst)
                saved.append(str(dst.relative_to(root)))
            report = {"run_id": run_id, "video_id": args.video_id, "platform": args.platform,
                      "duration_sec": duration, "physical_metrics": physical_metrics,
                      "transcript_text": transcript_text, "keyframes": saved}
            (runs_dir / "extract_report.json").write_text(
                json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            print(f"[extract-only] reporte en runs/{run_id}/extract_report.json")
            emit_event("cirujano", "deconstruct", "DONE", "extract-only (sin LLM)",
                       run_id=run_id, meta={"extract_only": True})
            return 0

        # Etapa 2: presupuesto antes de llamar
        prompt_text = build_user_text(transcript_text, physical_metrics)
        est_tokens_in = estimate_tokens(SYSTEM_PROMPT) + estimate_tokens(prompt_text) + KEYFRAME_TOKEN_ESTIMATE
        est_usd = estimate_usd(args.model, est_tokens_in, OUTPUT_TOKEN_ESTIMATE, prices=load_model_prices(env))
        if est_usd > max_usd:
            print(f"ERROR: costo estimado {est_usd:.6f} USD supera --max-usd {max_usd}", file=sys.stderr)
            emit_event("cirujano", "deconstruct", "ERROR",
                       f"presupuesto excedido: {est_usd:.6f} > {max_usd}", run_id=run_id)
            return 2
        provider_cfg = resolve_provider(env, args.provider)

        data_urls = [encode_keyframe(p) for p in keyframe_paths]
        payload = build_payload(args.model, transcript_text, physical_metrics, data_urls)
        resp = call_llm(provider_cfg, args.model, payload)
        llm_data = parse_llm_response(resp)
        tokens_in = resp.get("usage", {}).get("prompt_tokens", est_tokens_in)
        tokens_out = resp.get("usage", {}).get("completion_tokens", OUTPUT_TOKEN_ESTIMATE)
        actual_usd = resp.get("usage", {}).get("cost")
        if actual_usd is None:
            actual_usd = estimate_usd(args.model, tokens_in, tokens_out, prices=load_model_prices(env))

        mvw = compute_max_verbatim_words(transcript_text, collect_generated_texts(llm_data))
        narrative = llm_data.get("narrative_structure") or {}
        narrative["max_verbatim_words"] = mvw
        if mvw > MAX_VERBATIM:
            print(f"ERROR: max_verbatim_words={mvw} supera {MAX_VERBATIM}: posible plagio", file=sys.stderr)
            emit_event("cirujano", "deconstruct", "ERROR",
                       f"posible plagio: max_verbatim_words={mvw} > {MAX_VERBATIM}", run_id=run_id)
            return 2

        pattern_card = {
            "schema_version": SCHEMA_VERSION,
            "captured_at": captured_at,
            "source": SOURCE,
            "video_id": args.video_id,
            "platform": args.platform,
            "physical_metrics": physical_metrics,
            "visual_hook_keyframes": llm_data.get("visual_hook_keyframes"),
            "narrative_structure": narrative,
        }
        validator = load_validator()
        try:
            validate_record(validator, pattern_card)
        except SchemaValidationError as e:
            print(f"ERROR: pattern_card no valida: {e}", file=sys.stderr)
            emit_event("cirujano", "deconstruct", "ERROR",
                       f"pattern_card no valida: {e}", run_id=run_id)
            return 2

        runs_dir = root / "runs" / run_id
        (runs_dir / "pattern_cards").mkdir(parents=True, exist_ok=True)
        (runs_dir / "pattern_cards" / f"{args.video_id}.json").write_text(
            json.dumps(pattern_card, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        summary = {"run_id": run_id, "video_id": args.video_id, "platform": args.platform,
                   "model": args.model, "whisper_model": args.whisper_model,
                   "tokens_in": tokens_in, "tokens_out": tokens_out,
                   "estimated_usd": est_usd, "actual_usd": actual_usd, "status": "ok"}
        (runs_dir / "deconstruct_summary.json").write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        print(f"[ok] pattern_card en runs/{run_id}/pattern_cards/{args.video_id}.json")
        emit_event("cirujano", "deconstruct", "DONE",
                   f"pattern_card generado para {args.video_id}", run_id=run_id,
                   meta={"tokens_in": tokens_in, "tokens_out": tokens_out, "actual_usd": actual_usd})
        return 0
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Deconstructor multimodal de un video (fisico + LLM).")
    p.add_argument("--video-id", required=True, help="video_id a analizar")
    p.add_argument("--platform", default="youtube", help="plataforma (default youtube)")
    p.add_argument("--db", default="data/db/radar.sqlite", help="ruta a radar.sqlite")
    p.add_argument("--config", default=str(PROJECT_ROOT / "config" / "scoring.yaml"), help="ruta a scoring.yaml")
    p.add_argument("--model", default="google/gemini-3.7-flash", help="modelo OpenRouter")
    p.add_argument("--whisper-model", default="base", help="modelo faster-whisper")
    p.add_argument("--max-usd", type=float, default=None, help="tope de gasto (default: min(config, env))")
    p.add_argument("--provider", default="auto", choices=["auto", "openrouter", "nous"], help="proveedor LLM (auto: OpenRouter si hay OPENROUTER_API_KEY, si no Nous)")
    p.add_argument("--extract-only", action="store_true", help="solo Etapa 1 + keyframes, sin LLM")
    p.add_argument("--dry-run", action="store_true", help="valida y muestra plan sin descargar ni llamar APIs")
    return p.parse_args(argv)


def main(argv=None) -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    args = parse_args(argv)
    try:
        return run(args)
    except ConfigError as e:
        print(f"ERROR de configuracion: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
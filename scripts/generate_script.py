#!/usr/bin/env python3
"""script-architect: generador de guion/storyboard a partir de pattern_cards + auditor adversarial.

Flujo:
1. Valida modelos (distintos y registrados en MODEL_PRICES) y pattern_cards de entrada.
2. Calcula target_constraints en Python (mediana de physical_metrics de las referencias).
3. Estima el coste combinado (guionista + auditor) ANTES de llamar a OpenRouter.
4. Guionista (via OpenRouter) => hook_variant, hypothesis_tested y scenes.
5. Verifica en Python la linea de tiempo, el anti-plagio y las metricas (nunca confia en el LLM).
6. Auditor adversarial (modelo distinto) => adversarial_audit.
7. Valida el objeto final contra schemas/script_storyboard.json y guarda en runs/<run_id>/.

Uso:
    .venv/bin/python scripts/generate_script.py --pattern-cards a.json b.json --topic "..." --niche x --angle "..."
    .venv/bin/python scripts/generate_script.py --pattern-cards a.json --topic "..." --niche x --angle "..." --dry-run
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path

import yaml
from dotenv import load_dotenv
from jsonschema import Draft202012Validator

sys.path.insert(0, str(Path(__file__).resolve().parent))
import schema_utils  # noqa: E402
from llm_client import ConfigError, call_llm, resolve_provider, resolve_provider_name  # noqa: E402
from deconstruct import (  # noqa: E402
    collect_generated_texts,
    compute_max_verbatim_words,
    estimate_tokens,
)

try:  # telemetria de fabrica (opcional): jamas debe romper el pipeline
    from factory_events import emit_event  # noqa: E402
except Exception:  # pragma: no cover
    def emit_event(*a, **k):  # type: ignore[misc]
        return None

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_SCHEMA_PATH = PROJECT_ROOT / "schemas" / "script_storyboard.json"
PATTERN_SCHEMA_PATH = PROJECT_ROOT / "schemas" / "pattern_card.json"
SCHEMA_VERSION = "1.0"
SOURCE = "script-architect/1.0"
MAX_VERBATIM = 15
TIMELINE_TOL = 1e-6

# El esquema exige `hypothesis_tested.label` EXACTO con tilde. El LLM a veces lo omite
# ("[HIPOTESIS]", "[hipotesis]"): se normaliza antes de validar en vez de abortar por un acento.
HYPOTHESIS_LABEL = "HIPÓTESIS"

# Separadores y acentos que llegan del LLM en el label, normalizados a ASCII mayusculas.
_ACCENT_TABLE = str.maketrans("ÁÉÍÓÚÜáéíóúü", "AEIOUUaeiouu")


def normalize_hypothesis_label(hypothesis_tested):
    """Devuelve una copia con `label` = [HIPÓTESIS] si el LLM omitió la tilde.

    El contrato del esquema es `const "[HIPÓTESIS]"`; aceptar "[HIPOTESIS]"/"[hipotesis]"
    (con o sin corchetes) evita abortar por un acento. Si el label no es reconocible se
    deja intacto y la validación del esquema fallará como antes (no se enmascara basura).
    """
    if not isinstance(hypothesis_tested, dict):
        return hypothesis_tested
    label = hypothesis_tested.get("label")
    if not isinstance(label, str):
        return hypothesis_tested
    core = label.strip().strip("[]").strip().translate(_ACCENT_TABLE).upper()
    if core != "HIPOTESIS":
        return hypothesis_tested
    normalized = dict(hypothesis_tested)
    normalized["label"] = f"[{HYPOTHESIS_LABEL}]"
    return normalized

# USD por 1M tokens (input, output), por proveedor. Precios reales de lista.
# Nous: tomados de /v1/models (pricing.prompt / pricing.completion).
MODEL_PRICES_BY_PROVIDER = {
    "openrouter": {
        "deepseek/deepseek-v4-pro-0813": (0.66, 1.98),
        "deepseek/deepseek-v4.1-flash-1214": (0.13, 0.62),
        "google/gemini-3.7-flash": (0.75, 3.75),
        "anthropic/claude-haiku-5.5": (0.10, 0.50),
        "anthropic/claude-sonnet-5.5": (2.00, 10.00),
    },
    "nous": {
        "deepseek/deepseek-v4-pro-0813": (0.66, 1.98),
        "deepseek/deepseek-v4.1-flash-1214": (0.1272, 0.6156),
        "google/gemini-3.7-flash": (0.75, 3.75),
        "anthropic/claude-haiku-5.5": (0.10, 0.50),
        "anthropic/claude-sonnet-5.5": (2.00, 10.00),
    },
}


def get_model_prices(provider: str = "openrouter") -> dict:
    return MODEL_PRICES_BY_PROVIDER.get(provider, MODEL_PRICES_BY_PROVIDER["openrouter"])

# Estimados de tokens para el control de presupuesto previo a las llamadas.
WRITER_OUTPUT_TOKENS_EST = 2500    # storyboard JSON del guionista (incluye razonamiento)
AUDITOR_OUTPUT_TOKENS_EST = 1100   # adversarial_audit JSON del auditor
AUDITOR_INPUT_DRAFT_EST = 900      # ~ tamanio del borrador que se reenvia al auditor

# Multiplicador sobre WRITER_OUTPUT_TOKENS_EST por nivel de razonamiento. El guionista
# razona mas -> mas tokens de salida (y mas coste), asi que la estimacion debe reflejarlo.
REASONING_EFFORT_MULTIPLIERS = {
    "none": 1.0,
    "low": 1.8,
    "high": 4.0,
}

# Modelos razonadores que aceptan el parametro `reasoning` de Nous Portal.
# El flash de DeepSeek V4 no razona: no se le debe enviar el parametro.
REASONING_MODEL_PATTERNS = (
    "deepseek-r1",
    "deepseek-r2",
    "deepseek-reasoner",
    "deepseek-v4-pro",
    "o1",
    "o3",
    "o4",
)

# Fallbacks seguros si una physical_metric viene null en todas las referencias.
DEFAULT_CONSTRAINT_FALLBACKS = {
    "max_avg_shot_sec": 3.0,
    "target_wpm_first_3s": 180.0,
    "max_silence_ratio": 0.1,
}

WRITER_SYSTEM_PROMPT = (
    "Eres un guionista de video corto especializado en retencion. Devuelve JSON estricto "
    "(sin markdown) con tres claves:\n"
    "- hook_variant: string corto que describe la variante de gancho.\n"
    "- hypothesis_tested: objeto con label exactamente \"[HIPÓTESIS]\" y text (<=600 caracteres).\n"
    "- scenes: array de escenas. Cada escena lleva scene_index (entero desde 1), start_sec, "
    "end_sec, duration_sec, voiceover_text, on_screen_text, visual_prompt, audio_sfx y "
    "camera_or_transition.\n"
    "La linea de tiempo debe ser continua desde 0.0 (start de una escena = end de la anterior) "
    "y duration_sec = end_sec - start_sec. Respeta target_constraints y el angle_original indicado. "
    "No copies frases literales largas de las referencias.\n"
    "Concision: visual_prompt, audio_sfx y camera_or_transition deben ser breves (<=20 palabras cada uno). "
    "El numero de escenas debe quedar dentro del rango target_scenes indicado en el prompt del usuario. "
    "Los primeros 3 segundos deben ajustarse a target_wpm_first_3s con un margen de ±15% "
    "(para 220 WPM, unas 9-12 palabras en los primeros 3 segundos). "
    "Prohibido tono de documental escolar, nostalgia repetitiva o moralejas genéricas al final; "
    "cada bloque debe escalar el conflicto principal sin retroceder.\n"
    "Varía la duración de las escenas según la tensión (cortes rápidos de 1.5–2.0s en acción/amenazas "
    "y 3.0–4.0s en revelaciones o remates); evita clavar todas las escenas en la misma duración exacta.\n"
)

AUDITOR_SYSTEM_PROMPT = (
    "Eres un auditor adversarial de guiones de video corto. Tu unica mision es encontrar fallos "
    "de retencion. Se esceptico y exigente: busca el segundo exacto de mayor riesgo de swipe (donde "
    "el espectador abandona), senala los defectos fatales y concreta arreglos accionables. "
    "Devuelve JSON estricto (sin markdown) con: verdict (uno de: aprobado, revisar, rechazado), "
    "predicted_swipe_risk_sec (numero >= 0), retention_score_1_to_10 (entero 1..10), "
    "fatal_flaws (array de strings) y concrete_fixes (array de strings)."
)


class SchemaValidationError(Exception):
    """Un registro no cumple su esquema JSON."""


class TimeLineError(Exception):
    """El LLM rompio la linea de tiempo de escenas."""


def utc_iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# ----------------------------------------------------------------------------- modelos / presupuesto
def validate_models(writer_model: str, auditor_model: str, provider: str = "openrouter") -> None:
    prices = get_model_prices(provider)
    for m in (writer_model, auditor_model):
        if m not in prices:
            raise ConfigError(f"modelo {m!r} no registrado en MODEL_PRICES_BY_PROVIDER[{provider!r}]: no se puede estimar el costo")
    if writer_model == auditor_model:
        raise ConfigError("el auditor debe ser distinto del guionista (anti-eco)")


def estimate_usd(model: str, tokens_in: int, tokens_out: int, provider: str = "openrouter") -> float:
    prices = get_model_prices(provider)
    if model not in prices:
        raise ConfigError(f"modelo {model!r} no registrado en MODEL_PRICES_BY_PROVIDER[{provider!r}]")
    pin, pout = prices[model]
    return (tokens_in * pin + tokens_out * pout) / 1_000_000.0


def is_reasoning_model(model: str) -> bool:
    """True si el modelo razona y por tanto acepta el parametro de esfuerzo."""
    m = model.lower()
    return any(pattern in m for pattern in REASONING_MODEL_PATTERNS)


def writer_output_tokens_est(reasoning_effort: str) -> int:
    """Tokens de salida estimados del guionista para un nivel de reasoning."""
    if reasoning_effort not in REASONING_EFFORT_MULTIPLIERS:
        raise ValueError(f"reasoning_effort invalido: {reasoning_effort!r}")
    return int(round(WRITER_OUTPUT_TOKENS_EST * REASONING_EFFORT_MULTIPLIERS[reasoning_effort]))


def build_reasoning_param(model: str, reasoning_effort: str | None) -> dict | None:
    """Valor del parametro `reasoning` para Nous Portal, o None si el modelo no razona.

    Devuelve el objeto que va bajo la clave `reasoning` del payload (p. ej.
    {"effort": "low"}), NO la clave completa: invoke_llm lo asigna a payload["reasoning"].
    """
    if not reasoning_effort or not is_reasoning_model(model):
        return None
    return {"effort": reasoning_effort}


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


# ----------------------------------------------------------------------------- carga / validacion
def load_config(path: Path) -> dict:
    data = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ConfigError("config debe ser un mapa")
    return data


def _make_validator(schema_path: Path) -> Draft202012Validator:
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    Draft202012Validator.check_schema(schema)
    return Draft202012Validator(schema, format_checker=schema_utils.make_format_checker())


def load_pattern_cards(paths) -> list[dict]:
    validator = _make_validator(PATTERN_SCHEMA_PATH)
    cards = []
    for p in paths:
        path = Path(p)
        if not path.is_file():
            raise ConfigError(f"pattern_card no encontrado: {p}")
        data = json.loads(path.read_text(encoding="utf-8"))
        errors = sorted(validator.iter_errors(data), key=lambda e: list(e.path))
        if errors:
            detail = "; ".join(f"{'/'.join(map(str, e.path)) or '<raiz>'}: {e.message}" for e in errors[:5])
            raise SchemaValidationError(f"pattern_card {p!r} invalida: {detail}")
        cards.append(data)
    return cards


# ----------------------------------------------------------------------------- restricciones
def _median_nonnull(values) -> float | None:
    vals = [v for v in values if v is not None]
    if not vals:
        return None
    s = sorted(vals)
    n = len(s)
    if n % 2 == 1:
        return float(s[n // 2])
    return (s[n // 2 - 1] + s[n // 2]) / 2.0


def build_target_constraints(pattern_cards: list[dict], target_duration: float) -> dict:
    def med(key):
        vals = [((pc.get("physical_metrics") or {}).get(key) if pc.get("physical_metrics") else None)
                for pc in pattern_cards]
        m = _median_nonnull(vals)
        return DEFAULT_CONSTRAINT_FALLBACKS[key] if m is None else m

    return {
        "target_duration_sec": float(target_duration),
        "max_avg_shot_sec": med("avg_shot_sec"),
        "target_wpm_first_3s": med("wpm_first_3s"),
        "max_silence_ratio": med("silence_ratio"),
    }


# ----------------------------------------------------------------------------- prompts
def build_writer_user_prompt(args, pattern_cards: list[dict], target_constraints: dict, target_scenes: int) -> str:
    refs = [{
        "video_id": pc["video_id"],
        "platform": pc["platform"],
        "physical_metrics": pc.get("physical_metrics"),
        "narrative_structure": pc.get("narrative_structure"),
        "visual_hook_keyframes": pc.get("visual_hook_keyframes"),
    } for pc in pattern_cards]
    return (
        f"topic: {args.topic}\n"
        f"niche: {args.niche}\n"
        f"platform: {args.platform}\n"
        f"angle_original: {args.angle}\n"
        f"target_constraints: {json.dumps(target_constraints, ensure_ascii=False)}\n"
        f"target_scenes: {target_scenes} (rango sugerido {max(3, target_scenes - 2)}..{target_scenes + 2})\n"
        f"reference_pattern_cards: {json.dumps(refs, ensure_ascii=False)}\n"
        "Devuelve JSON estricto con hook_variant, hypothesis_tested y scenes."
    )


def build_auditor_user_prompt(draft: dict, computed_metrics: dict, target_constraints: dict) -> str:
    return (
        f"Borrador a auditar:\n{json.dumps(draft, ensure_ascii=False)}\n\n"
        f"computed_metrics:\n{json.dumps(computed_metrics, ensure_ascii=False)}\n\n"
        f"target_constraints:\n{json.dumps(target_constraints, ensure_ascii=False)}"
    )


# ----------------------------------------------------------------------------- verificacion fisica
def verify_timeline(scenes: list[dict]) -> float:
    """Devuelve total_duration_sec (end_sec de la ultima escena) o lanza TimeLineError."""
    if not isinstance(scenes, list) or len(scenes) < 3:
        raise TimeLineError("se requieren al menos 3 escenas")
    prev_end = None
    for i, sc in enumerate(scenes, start=1):
        if not isinstance(sc, dict):
            raise TimeLineError(f"escena {i} no es un objeto")
        if not isinstance(sc.get("voiceover_text"), str):
            raise TimeLineError(f"escena {i}: voiceover_text debe ser string")
        got = sc.get("scene_index")
        if not isinstance(got, int) or isinstance(got, bool) or got != i:
            raise TimeLineError(f"scene_index fuera de secuencia: esperado {i}, obtenido {got!r}")
        start = sc.get("start_sec")
        end = sc.get("end_sec")
        dur = sc.get("duration_sec")
        if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in (start, end, dur)):
            raise TimeLineError(f"escena {i}: start/end/duration no numericos")
        if i == 1:
            if abs(start - 0.0) > TIMELINE_TOL:
                raise TimeLineError(f"scenes[0].start_sec debe ser 0.0 (es {start})")
        else:
            if abs(start - prev_end) > TIMELINE_TOL:
                raise TimeLineError(f"discontinuidad en escena {i}: start={start} != end_prev={prev_end}")
        if end <= start:
            raise TimeLineError(f"escena {i}: end_sec ({end}) <= start_sec ({start})")
        if abs(dur - (end - start)) > TIMELINE_TOL:
            raise TimeLineError(f"escena {i}: duration_sec ({dur}) != end_sec - start_sec ({end - start})")
        prev_end = end
    return prev_end


def compute_estimated_wpm_first_3s(scenes: list[dict]) -> float:
    total = 0.0
    for sc in scenes:
        s = sc["start_sec"]
        e = sc["end_sec"]
        if e <= 0.0 or s >= 3.0:
            continue
        lo = max(s, 0.0)
        hi = min(e, 3.0)
        frac = (hi - lo) / (e - s) if (e - s) > 0 else 0.0
        total += len(sc["voiceover_text"].split()) * frac
    return (total / 3.0) * 60.0


def build_computed_metrics(scenes: list[dict], total_duration_sec: float,
                           ref_texts: list[str]) -> dict:
    full_voiceover_text = " ".join(t for t in (sc["voiceover_text"] for sc in scenes) if t)
    scene_count = len(scenes)
    mvw = compute_max_verbatim_words(full_voiceover_text, ref_texts)
    return {
        "total_duration_sec": total_duration_sec,
        "scene_count": scene_count,
        "avg_shot_sec": total_duration_sec / scene_count if scene_count else 0.0,
        "estimated_wpm_first_3s": compute_estimated_wpm_first_3s(scenes),
        "max_verbatim_words_vs_refs": mvw,
    }


def collect_reference_texts(pattern_cards: list[dict], ref_transcripts, root: Path) -> list[str]:
    texts = []
    for pc in pattern_cards:
        texts.extend(collect_generated_texts(pc))
    for p in (ref_transcripts or []):
        path = Path(p)
        if not path.is_file():
            raise ConfigError(f"transcripcion de referencia no encontrada: {p}")
        texts.extend(load_reference_texts(path))
    for tr in discover_extract_reports(root, [pc["video_id"] for pc in pattern_cards]):
        texts.append(tr)
    return texts


def load_reference_texts(path: Path) -> list[str]:
    raw = path.read_text(encoding="utf-8")
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        return [raw]
    if isinstance(data, dict) and isinstance(data.get("transcript_text"), str):
        return [data["transcript_text"]]
    return [raw]


def discover_extract_reports(root: Path, ref_video_ids) -> list[str]:
    refs = set(ref_video_ids)
    found = []
    base = root / "runs"
    if base.is_dir():
        for p in sorted(base.glob("*/extract_report.json")):
            try:
                data = json.loads(p.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError):
                continue
            if not isinstance(data, dict) or data.get("video_id") not in refs:
                continue
            if isinstance(data.get("transcript_text"), str):
                found.append(data["transcript_text"])
    return found


# ----------------------------------------------------------------------------- LLM
def parse_llm_response(resp: dict) -> dict:
    content = resp["choices"][0]["message"]["content"]
    if isinstance(content, str):
        s = content.strip()
        if s.startswith("```"):
            s = re.sub(r"^```[a-zA-Z]*\s*", "", s)
            s = re.sub(r"\s*```$", "", s)
        return json.loads(s)
    return content


def invoke_llm(provider_cfg: dict, model: str, system_prompt: str, user_prompt: str,
               reasoning_effort: str | None = None) -> dict:
    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "response_format": {"type": "json_object"},
    }
    reasoning = build_reasoning_param(model, reasoning_effort)
    if reasoning is not None:
        payload["reasoning"] = reasoning
    resp = call_llm(provider_cfg, model, payload)
    data = parse_llm_response(resp)
    usage = resp.get("usage", {}) or {}
    return {
        "data": data,
        "tokens_in": usage.get("prompt_tokens"),
        "tokens_out": usage.get("completion_tokens"),
        "actual_usd": usage.get("cost"),
    }


# ----------------------------------------------------------------------------- render
def _esc_cell(v) -> str:
    s = "" if v is None else str(v)
    return s.replace("|", "\\|").replace("\r", " ").replace("\n", " ")


def render_markdown(final: dict) -> str:
    lines = [
        f"# Guion: {final['topic']}",
        "",
        f"- script_id: {final['script_id']}",
        f"- platform: {final['platform']}",
        f"- niche: {final['niche_tag']}",
        f"- angle_original: {final['angle_original']}",
        f"- hook_variant: {final['hook_variant']}",
        f"- hipotesis: {final['hypothesis_tested']['text']}",
        f"- referencias: {', '.join(final['reference_pattern_cards'])}",
        "",
        "## Restricciones objetivo",
        "",
        f"- target_duration_sec: {final['target_constraints']['target_duration_sec']}",
        f"- max_avg_shot_sec: {final['target_constraints']['max_avg_shot_sec']}",
        f"- target_wpm_first_3s: {final['target_constraints']['target_wpm_first_3s']}",
        f"- max_silence_ratio: {final['target_constraints']['max_silence_ratio']}",
        "",
        "## Escenas",
        "",
        "| # | inicio | fin | dur | voz en off | texto en pantalla | visual | sfx | camara/transicion |",
        "|---|---|---|---|---|---|---|---|---|",
    ]
    for sc in final["scenes"]:
        cells = [_esc_cell(sc[k]) for k in ("scene_index", "start_sec", "end_sec", "duration_sec",
                                            "voiceover_text", "on_screen_text", "visual_prompt",
                                            "audio_sfx", "camera_or_transition")]
        lines.append("| " + " | ".join(cells) + " |")
    lines += [
        "",
        "## Metricas calculadas (Python)",
        "",
        f"- total_duration_sec: {final['computed_metrics']['total_duration_sec']}",
        f"- scene_count: {final['computed_metrics']['scene_count']}",
        f"- avg_shot_sec: {final['computed_metrics']['avg_shot_sec']}",
        f"- estimated_wpm_first_3s: {final['computed_metrics']['estimated_wpm_first_3s']}",
        f"- max_verbatim_words_vs_refs: {final['computed_metrics']['max_verbatim_words_vs_refs']}",
        "",
        "## Auditoria adversarial",
        "",
        f"- auditor_model: {final['adversarial_audit']['auditor_model']}",
        f"- verdict: {final['adversarial_audit']['verdict']}",
        f"- predicted_swipe_risk_sec: {final['adversarial_audit']['predicted_swipe_risk_sec']}",
        f"- retention_score_1_to_10: {final['adversarial_audit']['retention_score_1_to_10']}",
        "",
        "### Fallos fatales",
        *(f"- {x}" for x in final['adversarial_audit']['fatal_flaws']),
        "",
        "### Arreglos concretos",
        *(f"- {x}" for x in final['adversarial_audit']['concrete_fixes']),
        "",
        "## Guion completo (voz en off)",
        "",
        final["full_voiceover_text"],
        "",
    ]
    return "\n".join(lines)


# ----------------------------------------------------------------------------- orquestacion
def run(args, *, now_fn=lambda: datetime.now(timezone.utc), root: Path = PROJECT_ROOT,
        env: dict | None = None) -> int:
    env = os.environ if env is None else env
    if not re.fullmatch(r"[a-z0-9_]+", args.niche):
        raise ConfigError(f"--niche invalido (debe cumplir ^[a-z0-9_]+$): {args.niche!r}")
    if args.target_duration <= 0:
        raise ConfigError(f"--target-duration debe ser > 0 (es {args.target_duration})")
    cfg = load_config(Path(args.config))
    max_usd = resolve_max_usd(args.max_usd, cfg, env.get("MAX_DAILY_USD"))
    provider_name = resolve_provider_name(env, args.provider)
    validate_models(args.writer_model, args.auditor_model, provider_name)

    pattern_cards = load_pattern_cards(args.pattern_cards)
    if not pattern_cards:
        print("ERROR: se requiere al menos una pattern_card de entrada", file=sys.stderr)
        return 2

    target_constraints = build_target_constraints(pattern_cards, args.target_duration)
    target_scenes = max(3, round(args.target_duration / target_constraints["max_avg_shot_sec"]))
    writer_tokens_out_est = writer_output_tokens_est(args.reasoning_effort)
    writer_user = build_writer_user_prompt(args, pattern_cards, target_constraints, target_scenes)
    writer_est = estimate_usd(args.writer_model,
                              estimate_tokens(WRITER_SYSTEM_PROMPT) + estimate_tokens(writer_user),
                              writer_tokens_out_est, provider=provider_name)
    auditor_est_pre = estimate_usd(args.auditor_model,
                                   estimate_tokens(AUDITOR_SYSTEM_PROMPT) + AUDITOR_INPUT_DRAFT_EST,
                                   AUDITOR_OUTPUT_TOKENS_EST, provider=provider_name)
    combined_est = writer_est + auditor_est_pre

    if args.dry_run:
        print(f"[dry-run] topic={args.topic!r} niche={args.niche} platform={args.platform}")
        print(f"[dry-run] pattern_cards={len(pattern_cards)} referencias")
        print(f"[dry-run] writer={args.writer_model} auditor={args.auditor_model} provider={provider_name}")
        print(f"[dry-run] reasoning_effort={args.reasoning_effort} "
              f"writer_output_tokens_est={writer_tokens_out_est}")
        print(f"[dry-run] target_constraints={json.dumps(target_constraints, ensure_ascii=False)}")
        print(f"[dry-run] target_scenes={target_scenes} (rango {max(3, target_scenes - 2)}..{target_scenes + 2})")
        print(f"[dry-run] max_usd={max_usd} combinado_estimado={combined_est:.6f} USD")
        over = combined_est > max_usd
        print(f"[dry-run] dentro_de_presupuesto={'no (pasaria en corrida real)' if over else 'si'}")
        print("[dry-run] plan: guionista -> verificacion física -> anti-plagio -> auditor adversarial -> guardar")
        emit_event("escritor", "generate_script", "DONE", "dry-run (sin LLM)",
                   meta={"dry_run": True})
        emit_event("critico", "generate_script", "DONE", "dry-run (sin LLM)",
                   meta={"dry_run": True})
        return 0

    if combined_est > max_usd:
        print(f"ERROR: costo estimado {combined_est:.6f} USD supera --max-usd {max_usd}", file=sys.stderr)
        return 2

    provider_cfg = resolve_provider(env, args.provider)

    emit_event("escritor", "generate_script", "WORKING", "Guionista redacta el storyboard",
               meta={"writer_model": args.writer_model})
    writer = invoke_llm(provider_cfg, args.writer_model, WRITER_SYSTEM_PROMPT, writer_user,
                        reasoning_effort=args.reasoning_effort)
    writer_data = writer["data"]
    scenes = writer_data.get("scenes")
    hook_variant = writer_data.get("hook_variant")
    hypothesis_tested = normalize_hypothesis_label(writer_data.get("hypothesis_tested"))
    if not hook_variant or not isinstance(hypothesis_tested, dict) or not isinstance(scenes, list):
        print("ERROR: respuesta del guionista incompleta (faltan hook_variant/hypothesis_tested/scenes)",
              file=sys.stderr)
        emit_event("escritor", "generate_script", "ERROR", "respuesta del guionista incompleta")
        return 2

    try:
        total_duration_sec = verify_timeline(scenes)
    except TimeLineError as e:
        print(f"ERROR: linea de tiempo rota -> {e}", file=sys.stderr)
        emit_event("escritor", "generate_script", "ERROR", f"linea de tiempo rota: {e}")
        return 2
    emit_event("escritor", "generate_script", "DONE",
               f"storyboard listo ({len(scenes)} escenas, {total_duration_sec:.1f}s)")

    ref_texts = collect_reference_texts(pattern_cards, args.ref_transcripts, root)
    full_voiceover_text = " ".join(t for t in (sc["voiceover_text"] for sc in scenes) if t)
    computed_metrics = build_computed_metrics(scenes, total_duration_sec, ref_texts)
    if computed_metrics["max_verbatim_words_vs_refs"] > MAX_VERBATIM:
        print(f"ERROR: max_verbatim_words_vs_refs={computed_metrics['max_verbatim_words_vs_refs']} "
              f"supera {MAX_VERBATIM}: posible plagio", file=sys.stderr)
        emit_event("escritor", "generate_script", "ERROR", "posible plagio en el borrador")
        return 2

    # re-verificacion de presupuesto remanente antes de la llamada del auditor
    w_tokens_in = writer["tokens_in"]
    w_tokens_out = writer["tokens_out"]
    writer_actual_usd = writer["actual_usd"]
    if writer_actual_usd is None:
        w_in = w_tokens_in if w_tokens_in is not None else (estimate_tokens(WRITER_SYSTEM_PROMPT) + estimate_tokens(writer_user))
        w_out = w_tokens_out if w_tokens_out is not None else writer_tokens_out_est
        writer_actual_usd = estimate_usd(args.writer_model, w_in, w_out, provider=provider_name)

    draft = {"hook_variant": hook_variant, "hypothesis_tested": hypothesis_tested, "scenes": scenes}
    auditor_user = build_auditor_user_prompt(draft, computed_metrics, target_constraints)

    a_in_est = estimate_tokens(AUDITOR_SYSTEM_PROMPT) + estimate_tokens(auditor_user)
    auditor_est = estimate_usd(args.auditor_model, a_in_est, AUDITOR_OUTPUT_TOKENS_EST, provider=provider_name)
    if auditor_est > (max_usd - writer_actual_usd):
        print(f"ERROR: presupuesto remanente insuficiente para el auditor "
              f"(auditor_est={auditor_est:.6f}, remanente={max_usd - writer_actual_usd:.6f})", file=sys.stderr)
        emit_event("critico", "generate_script", "ERROR", "presupuesto remanente insuficiente para el auditor")
        return 2

    emit_event("critico", "generate_script", "WORKING", "Auditor adversarial revisa el borrador",
               meta={"auditor_model": args.auditor_model})
    auditor = invoke_llm(provider_cfg, args.auditor_model, AUDITOR_SYSTEM_PROMPT, auditor_user)
    audit = dict(auditor["data"])
    audit["auditor_model"] = args.auditor_model
    emit_event("critico", "generate_script", "DONE",
               f"auditoria completa (verdict={audit.get('verdict')})",
               meta={"verdict": audit.get("verdict")})

    a_tokens_in = auditor["tokens_in"]
    a_tokens_out = auditor["tokens_out"]
    auditor_actual_usd = auditor["actual_usd"]
    if auditor_actual_usd is None:
        a_in = a_tokens_in if a_tokens_in is not None else a_in_est
        a_out = a_tokens_out if a_tokens_out is not None else AUDITOR_OUTPUT_TOKENS_EST
        auditor_actual_usd = estimate_usd(args.auditor_model, a_in, a_out, provider=provider_name)

    started = now_fn()
    run_id = "script_" + started.strftime("%Y%m%dT%H%M%SZ")
    script_id = f"{args.niche}_{started.strftime('%Y%m%dT%H%M%SZ')}"

    final = {
        "schema_version": SCHEMA_VERSION,
        "captured_at": utc_iso(started),
        "source": SOURCE,
        "script_id": script_id,
        "platform": args.platform,
        "niche_tag": args.niche,
        "topic": args.topic,
        "angle_original": args.angle,
        "reference_pattern_cards": [pc["video_id"] for pc in pattern_cards],
        "hook_variant": hook_variant,
        "hypothesis_tested": hypothesis_tested,
        "target_constraints": target_constraints,
        "scenes": scenes,
        "full_voiceover_text": full_voiceover_text,
        "computed_metrics": computed_metrics,
        "adversarial_audit": audit,
    }

    validator = _make_validator(SCRIPT_SCHEMA_PATH)
    errors = sorted(validator.iter_errors(final), key=lambda e: list(e.path))
    if errors:
        detail = "; ".join(f"{'/'.join(map(str, e.path)) or '<raiz>'}: {e.message}" for e in errors[:5])
        print(f"ERROR: storyboard final no valida contra el esquema: {detail}", file=sys.stderr)
        emit_event("escritor", "generate_script", "ERROR", f"storyboard invalido: {detail}")
        return 2

    runs_dir = root / "runs" / run_id
    scripts_dir = runs_dir / "scripts"
    scripts_dir.mkdir(parents=True, exist_ok=True)
    (scripts_dir / f"{script_id}.json").write_text(
        json.dumps(final, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (scripts_dir / f"{script_id}.md").write_text(render_markdown(final) + "\n", encoding="utf-8")

    total_actual_usd = writer_actual_usd + auditor_actual_usd

    # Estimados post-hoc con tokens reales (a precio de lista del proveedor).
    w_in_actual = w_tokens_in if w_tokens_in is not None else (estimate_tokens(WRITER_SYSTEM_PROMPT) + estimate_tokens(writer_user))
    w_out_actual = w_tokens_out if w_tokens_out is not None else writer_tokens_out_est
    writer_estimated_usd = estimate_usd(args.writer_model, w_in_actual, w_out_actual, provider=provider_name)
    a_in_actual = a_tokens_in if a_tokens_in is not None else a_in_est
    a_out_actual = a_tokens_out if a_tokens_out is not None else AUDITOR_OUTPUT_TOKENS_EST
    auditor_estimated_usd = estimate_usd(args.auditor_model, a_in_actual, a_out_actual, provider=provider_name)

    summary = {
        "run_id": run_id,
        "script_id": script_id,
        "writer_model": args.writer_model,
        "auditor_model": args.auditor_model,
        "provider": provider_name,
        "reasoning_effort": args.reasoning_effort,
        "writer_output_tokens_est": writer_tokens_out_est,
        "pre_run_estimated_usd": combined_est,
        "writer": {
            "tokens_in": w_tokens_in, "tokens_out": w_tokens_out,
            "estimated_usd": writer_estimated_usd, "actual_usd": writer_actual_usd,
        },
        "auditor": {
            "tokens_in": a_tokens_in, "tokens_out": a_tokens_out,
            "estimated_usd": auditor_estimated_usd, "actual_usd": auditor_actual_usd,
        },
        "total": {
            "estimated_usd": writer_estimated_usd + auditor_estimated_usd,
            "actual_usd": total_actual_usd,
        },
        "verdict": audit.get("verdict"),
        "status": "ok",
    }
    (runs_dir / "script_summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    print(f"[ok] storyboard en runs/{run_id}/scripts/{script_id}.json (verdict={audit.get('verdict')})")
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Generador de guion/storyboard desde pattern_cards + auditor adversarial.")
    p.add_argument("--pattern-cards", nargs="+", required=True, help="uno o mas JSON de pattern_card")
    p.add_argument("--topic", required=True, help="tema del video")
    p.add_argument("--niche", required=True, help="niche_tag (^[a-z0-9_]+$)")
    p.add_argument("--angle", required=True, help="angulo original obligatorio")
    p.add_argument("--platform", default="youtube", choices=["youtube", "tiktok", "instagram"], help="plataforma")
    p.add_argument("--target-duration", type=float, default=45.0, help="duracion objetivo en segundos")
    p.add_argument("--writer-model", default="deepseek/deepseek-v4-pro-0813", help="modelo del guionista")
    p.add_argument("--auditor-model", default="google/gemini-3.7-flash", help="modelo del auditor (distinto)")
    p.add_argument("--max-usd", type=float, default=None, help="tope de gasto (default: min(config, env))")
    p.add_argument("--config", default=str(PROJECT_ROOT / "config" / "scoring.yaml"), help="ruta a scoring.yaml")
    p.add_argument("--ref-transcripts", nargs="*", default=None, help="transcripciones de referencia extra (extract_report.json o texto)")
    p.add_argument("--provider", default="auto", choices=["auto", "openrouter", "nous"], help="proveedor LLM (auto: OpenRouter si hay OPENROUTER_API_KEY, si no Nous)")
    p.add_argument("--reasoning-effort", choices=["none", "low", "high"], default="low",
                   help="esfuerzo de razonamiento del guionista (modelos razonadores); default low")
    p.add_argument("--dry-run", action="store_true", help="valida insumos y presupuesto sin llamar al LLM")
    return p.parse_args(argv)


def main(argv=None) -> int:
    load_dotenv(PROJECT_ROOT / ".env")
    args = parse_args(argv)
    try:
        return run(args)
    except ConfigError as e:
        print(f"ERROR de configuracion: {e}", file=sys.stderr)
        return 2
    except SchemaValidationError as e:
        print(f"ERROR de validacion de esquema: {e}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())

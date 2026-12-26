"""Tests de scripts/generate_script.py. Cero red (conftest bloquea sockets), OpenRouter mockeado."""
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

import generate_script as gs

T0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)
W_MODEL = "deepseek/deepseek-v4-pro-0813"
A_MODEL = "google/gemini-3.7-flash"


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def pattern_card(video_id="ref1", **over):
    pc = {
        "schema_version": "1.0",
        "captured_at": iso(T0),
        "source": "deconstruct/1.0",
        "video_id": video_id,
        "platform": "youtube",
        "physical_metrics": {
            "cuts_per_10s": 2.0, "avg_shot_sec": 2.5, "wpm_first_3s": 200.0, "silence_ratio": 0.1,
        },
        "visual_hook_keyframes": {
            "frame_0_5s": "persona hablando", "frame_1_5s": "cambio de plano", "frame_3_0s": "close up",
        },
        "narrative_structure": {
            "hook_type": "pregunta", "narrative_arc": "problema_solucion", "closing_type": "cta_explicito",
            "retention_hypothesis": {"label": "[HIPÓTESIS]", "text": "El gancho visual retiene"},
            "max_verbatim_words": 0,
        },
    }
    pc.update(over)
    return pc


def write_pattern_card(tmp_path, name, pc):
    p = tmp_path / name
    p.write_text(json.dumps(pc, ensure_ascii=False), encoding="utf-8")
    return str(p)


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


def build_args(tmp_path, cfg, pc_paths, flags=None, **over):
    argv = ["--pattern-cards", *pc_paths,
            "--topic", "tema", "--niche", "fitness", "--angle", "angulo original",
            "--config", cfg]
    argv += (flags or [])
    for k, v in over.items():
        argv += [str(k), str(v)]
    return gs.parse_args(argv)


def writer_scenes():
    return [
        {"scene_index": 1, "start_sec": 0.0, "end_sec": 5.0, "duration_sec": 5.0,
         "voiceover_text": "Gancho inicial palabra unica", "on_screen_text": "titulo",
         "visual_prompt": "plano de apertura", "audio_sfx": "", "camera_or_transition": "corte"},
        {"scene_index": 2, "start_sec": 5.0, "end_sec": 10.0, "duration_sec": 5.0,
         "voiceover_text": "desarrollo del tema", "on_screen_text": "",
         "visual_prompt": "plano medio", "audio_sfx": "", "camera_or_transition": "corte"},
        {"scene_index": 3, "start_sec": 10.0, "end_sec": 15.0, "duration_sec": 5.0,
         "voiceover_text": "cierre y llamada a la accion", "on_screen_text": "",
         "visual_prompt": "close up", "audio_sfx": "", "camera_or_transition": "fade"},
    ]


def writer_data(scenes=None):
    return {"hook_variant": "pregunta_retorica",
            "hypothesis_tested": {"label": "[HIPÓTESIS]", "text": "Hipotesis de prueba"},
            "scenes": scenes if scenes is not None else writer_scenes()}


def auditor_data():
    return {"verdict": "aprobado", "predicted_swipe_risk_sec": 3.2,
            "retention_score_1_to_10": 7, "fatal_flaws": [], "concrete_fixes": ["acortar intro"]}


def envelope(data, prompt_tokens=100, completion_tokens=50):
    return {"choices": [{"message": {"content": json.dumps(data, ensure_ascii=False)}}],
            "usage": {"prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens}}


def make_fake_openrouter(w_data=None, a_data=None):
    w_data = w_data if w_data is not None else writer_data()
    a_data = a_data if a_data is not None else auditor_data()

    def fake(provider_cfg, model, payload):
        return envelope(w_data) if model == W_MODEL else envelope(a_data)
    return fake


# 1) modelos iguales -> ConfigError -----------------------------------------------------------
def test_writer_igual_auditor_configerror():
    with pytest.raises(gs.ConfigError):
        gs.validate_models("google/gemini-3.7-flash", "google/gemini-3.7-flash")


# 2) modelo no listado -> ConfigError ----------------------------------------------------------
def test_modelo_no_listado_configerror():
    with pytest.raises(gs.ConfigError):
        gs.validate_models("modelo/inexistente", A_MODEL)
    with pytest.raises(gs.ConfigError):
        gs.estimate_usd("modelo/inexistente", 100, 100)


# 3) presupuesto excedido aborta antes de HTTP -------------------------------------------------
def test_presupuesto_excedido_aborta_antes_http(tmp_path, monkeypatch):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    called = {"http": False}
    monkeypatch.setattr(gs, "call_llm", lambda *a, **k: called.__setitem__("http", True))
    args = build_args(tmp_path, cfg, [pc], **{"--max-usd": "0.000000001"})
    assert gs.run(args, root=tmp_path) == 2
    assert called["http"] is False


# 4) linea de tiempo discontinua -> exit 2 ------------------------------------------------------
def test_linea_discontinua_exit2(tmp_path, monkeypatch):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    scenes = writer_scenes()
    scenes[1]["start_sec"] = 6.0  # hueco entre escena 1 (fin 5.0) y escena 2
    monkeypatch.setattr(gs, "call_llm", make_fake_openrouter(w_data=writer_data(scenes)))
    args = build_args(tmp_path, cfg, [pc])
    assert gs.run(args, root=tmp_path, env={"OPENROUTER_API_KEY": "k", "MAX_DAILY_USD": "1.0"}) == 2


# 5) plagio > 15 palabras falla -----------------------------------------------------------------
def test_plagio_16_palabras_exit2(tmp_path, monkeypatch):
    phrase16 = " ".join(f"p{i}" for i in range(1, 17))  # 16 palabras
    pc = pattern_card()
    pc["narrative_structure"]["retention_hypothesis"]["text"] = phrase16
    pcp = write_pattern_card(tmp_path, "pc.json", pc)
    cfg = write_cfg(tmp_path)
    scenes = writer_scenes()
    scenes[0]["voiceover_text"] = phrase16
    monkeypatch.setattr(gs, "call_llm", make_fake_openrouter(w_data=writer_data(scenes)))
    args = build_args(tmp_path, cfg, [pcp])
    assert gs.run(args, root=tmp_path, env={"OPENROUTER_API_KEY": "k", "MAX_DAILY_USD": "1.0"}) == 2


# 6) calculo exacto de estimated_wpm_first_3s con prorrateo ------------------------------------
def test_wpm_first_3s_prorrateo():
    scenes = [
        {"start_sec": 0.0, "end_sec": 1.5, "voiceover_text": "uno dos tres"},
        {"start_sec": 1.5, "end_sec": 4.5, "voiceover_text": "cuatro cinco seis siete ocho nueve"},
    ]
    # escena 1: 3 palabras completas; escena 2 cruza los 3s: 6 palabras * (1.5/3.0) = 3
    # total en primeros 3s = 6 -> (6 / 3) * 60 = 120 wpm
    assert gs.compute_estimated_wpm_first_3s(scenes) == pytest.approx(120.0)


# 7) --dry-run sin HTTP ------------------------------------------------------------------------
def test_dry_run_sin_http(tmp_path, monkeypatch):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    called = {"http": False}
    monkeypatch.setattr(gs, "call_llm", lambda *a, **k: called.__setitem__("http", True))
    args = build_args(tmp_path, cfg, [pc], flags=["--dry-run"])
    assert gs.run(args, root=tmp_path) == 0
    assert called["http"] is False


# 8) corrida completa mockeada produce JSON valido + .md + script_summary -----------------------
def test_corrida_completa_valida(tmp_path, monkeypatch):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    monkeypatch.setattr(gs, "call_llm", make_fake_openrouter())
    args = build_args(tmp_path, cfg, [pc], **{"--writer-model": W_MODEL, "--auditor-model": A_MODEL})
    assert gs.run(args, root=tmp_path, env={"OPENROUTER_API_KEY": "k", "MAX_DAILY_USD": "1.0"}) == 0

    rdir = sorted((tmp_path / "runs").iterdir())[-1]
    scripts = sorted((rdir / "scripts").glob("*.json"))
    mds = sorted((rdir / "scripts").glob("*.md"))
    assert len(scripts) == 1 and len(mds) == 1

    final = json.loads(scripts[0].read_text(encoding="utf-8"))
    validator = gs._make_validator(gs.SCRIPT_SCHEMA_PATH)
    assert not list(validator.iter_errors(final))  # 100% conforme al esquema

    assert final["computed_metrics"]["scene_count"] == 3
    assert final["computed_metrics"]["max_verbatim_words_vs_refs"] <= gs.MAX_VERBATIM
    assert final["adversarial_audit"]["auditor_model"] == A_MODEL
    assert final["reference_pattern_cards"] == ["ref1"]

    md = mds[0].read_text(encoding="utf-8")
    assert "aprobado" in md

    summary = json.loads((rdir / "script_summary.json").read_text(encoding="utf-8"))
    assert summary["status"] == "ok"
    assert summary["writer"]["tokens_in"] == 100 and summary["writer"]["tokens_out"] == 50
    assert summary["auditor"]["tokens_in"] == 100 and summary["auditor"]["tokens_out"] == 50
    assert summary["total"]["actual_usd"] > 0
    assert summary["writer"]["estimated_usd"] > 0
    assert summary["auditor"]["estimated_usd"] > 0
    assert summary["total"]["estimated_usd"] > 0
    # los numeros cuadran exacto: total.estimated_usd = writer + auditor
    assert summary["total"]["estimated_usd"] == pytest.approx(
        summary["writer"]["estimated_usd"] + summary["auditor"]["estimated_usd"])
    assert summary["pre_run_estimated_usd"] > 0
    assert summary["provider"] == "openrouter"


# --- parches de auditoria del bloque 4 ---------------------------------------------------------

def test_nous_auto_resuelve_nous_no_openrouter():
    cfg = gs.resolve_provider(
        {"NOUS_API_KEY": "nous-key", "LLM_BASE_URL": "https://inference-api.nousresearch.com/v1"}, "auto")
    assert cfg["provider"] == "nous"
    assert cfg["api_key"] == "nous-key"
    assert "openrouter.ai" not in cfg["base_url"]
    assert cfg["base_url"] == "https://inference-api.nousresearch.com/v1/chat/completions"


def test_provider_openrouter_sin_openrouter_key_falla():
    with pytest.raises(gs.ConfigError):
        gs.resolve_provider(
            {"NOUS_API_KEY": "nous-key", "LLM_BASE_URL": "https://inference-api.nousresearch.com/v1"}, "openrouter")


def test_niche_invalido_aborta_antes_http(tmp_path, monkeypatch):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    called = {"http": False}
    monkeypatch.setattr(gs, "call_llm", lambda *a, **k: called.__setitem__("http", True))
    args = build_args(tmp_path, cfg, [pc], **{"--niche": "BAD NICHE"})
    with pytest.raises(gs.ConfigError):
        gs.run(args, root=tmp_path)
    assert called["http"] is False


def test_target_duration_invalida_configerror(tmp_path):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    args = build_args(tmp_path, cfg, [pc], **{"--target-duration": "0"})
    with pytest.raises(gs.ConfigError):
        gs.run(args, root=tmp_path)


def test_scenes_menos_de_3_aborta_antes_auditor(tmp_path, monkeypatch):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    calls = {"writer": 0, "auditor": 0}

    def fake(provider_cfg, model, payload):
        if model == W_MODEL:
            calls["writer"] += 1
            return envelope(writer_data(scenes=writer_scenes()[:2]))
        calls["auditor"] += 1
        return envelope(auditor_data())

    monkeypatch.setattr(gs, "call_llm", fake)
    args = build_args(tmp_path, cfg, [pc])
    assert gs.run(args, root=tmp_path, env={"OPENROUTER_API_KEY": "k", "MAX_DAILY_USD": "1.0"}) == 2
    assert calls["writer"] == 1 and calls["auditor"] == 0


def test_discover_extract_reports_filtra_video_ids(tmp_path):
    for vid, txt in (("ref1", "transcripcion incluida"), ("refX", "transcripcion ajena")):
        d = tmp_path / "runs" / vid
        d.mkdir(parents=True, exist_ok=True)
        (d / "extract_report.json").write_text(
            json.dumps({"video_id": vid, "transcript_text": txt}), encoding="utf-8")
    assert gs.discover_extract_reports(tmp_path, ["ref1"]) == ["transcripcion incluida"]


def test_esc_cell_markdown():
    assert gs._esc_cell("a|b\nc") == "a\\|b c"
    assert gs._esc_cell(None) == ""


# --- control de reasoning-effort ---------------------------------------------------

def run_id_for(dt):
    return "script_" + dt.strftime("%Y%m%dT%H%M%SZ")


def make_fake_openrouter_capturing(w_data=None, a_data=None, with_usage=True):
    """Fake de call_llm que registra (modelo, payload) y devuelve envelopes."""
    w_data = w_data if w_data is not None else writer_data()
    a_data = a_data if a_data is not None else auditor_data()
    calls = []

    def fake(provider_cfg, model, payload):
        calls.append((model, payload))
        data = w_data if model == W_MODEL else a_data
        if with_usage:
            return envelope(data)
        return {"choices": [{"message": {"content": json.dumps(data, ensure_ascii=False)}}]}

    return fake, calls


@pytest.mark.parametrize("effort,expected_tokens", [
    ("none", 2500),
    ("low", 4500),
    ("high", 10000),
])
def test_multiplicador_tokens_salida_por_effort(effort, expected_tokens):
    assert gs.writer_output_tokens_est(effort) == expected_tokens


@pytest.mark.parametrize("effort", ["ultra", "medium"])
def test_multiplicador_rechaza_effort_invalido(effort):
    with pytest.raises(ValueError):
        gs.writer_output_tokens_est(effort)


def test_flag_reasoning_effort_default_low_y_opciones(tmp_path):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    args = build_args(tmp_path, cfg, [pc])
    assert args.reasoning_effort == "low"

    args = build_args(tmp_path, cfg, [pc], ["--reasoning-effort", "high"])
    assert args.reasoning_effort == "high"

    with pytest.raises(SystemExit):
        gs.parse_args(["--pattern-cards", pc, "--topic", "t", "--niche", "n",
                       "--angle", "a", "--reasoning-effort", "ultra"])
    with pytest.raises(SystemExit):
        gs.parse_args(["--pattern-cards", pc, "--topic", "t", "--niche", "n",
                       "--angle", "a", "--reasoning-effort", "medium"])


def test_payload_writer_reasoning_y_auditor_sin(tmp_path, monkeypatch):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    fake, calls = make_fake_openrouter_capturing()
    monkeypatch.setattr(gs, "call_llm", fake)

    args = build_args(tmp_path, cfg, [pc], ["--reasoning-effort", "high"])
    assert gs.run(args, root=tmp_path, env={"OPENROUTER_API_KEY": "k", "MAX_DAILY_USD": "1.0"}) == 0

    assert len(calls) == 2
    writer_model, writer_payload = calls[0]
    auditor_model, auditor_payload = calls[1]
    assert writer_model == W_MODEL
    assert writer_payload["reasoning"] == {"effort": "high"}
    assert auditor_model == A_MODEL
    assert "reasoning" not in auditor_payload


def test_invoke_llm_no_enviar_reasoning_a_modelo_no_razonador(monkeypatch):
    captured = {}

    def fake(provider_cfg, model, payload):
        captured["payload"] = payload
        return envelope(auditor_data())

    monkeypatch.setattr(gs, "call_llm", fake)
    gs.invoke_llm({}, A_MODEL, "sys", "user", reasoning_effort="high")
    assert "reasoning" not in captured["payload"]


def test_estimado_writer_usa_multiplicador_alto_vs_bajo(tmp_path, monkeypatch):
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    # Sin usage: el estimado post-hoc debe caer en el multiplo, no en 2500 tokens fijos.
    monkeypatch.setattr(gs, "call_llm", make_fake_openrouter_capturing(with_usage=False)[0])
    env = {"OPENROUTER_API_KEY": "k", "MAX_DAILY_USD": "1.0"}

    low_args = build_args(tmp_path, cfg, [pc], ["--reasoning-effort", "low"])
    high_args = build_args(tmp_path, cfg, [pc], ["--reasoning-effort", "high"])
    assert gs.run(low_args, root=tmp_path, env=env, now_fn=lambda: T0) == 0
    assert gs.run(high_args, root=tmp_path, env=env,
                 now_fn=lambda: T0 + timedelta(seconds=1)) == 0

    low_summary = json.loads((tmp_path / "runs" / run_id_for(T0) / "script_summary.json").read_text(encoding="utf-8"))
    high_summary = json.loads((tmp_path / "runs" / run_id_for(T0 + timedelta(seconds=1)) /
                              "script_summary.json").read_text(encoding="utf-8"))

    pcs = gs.load_pattern_cards([pc])
    tc = gs.build_target_constraints(pcs, high_args.target_duration)
    target_scenes = max(3, round(high_args.target_duration / tc["max_avg_shot_sec"]))
    writer_user = gs.build_writer_user_prompt(high_args, pcs, tc, target_scenes)
    in_tokens = gs.estimate_tokens(gs.WRITER_SYSTEM_PROMPT) + gs.estimate_tokens(writer_user)

    expected_low = gs.estimate_usd(W_MODEL, in_tokens, gs.writer_output_tokens_est("low"), provider="openrouter")
    expected_high = gs.estimate_usd(W_MODEL, in_tokens, gs.writer_output_tokens_est("high"), provider="openrouter")
    assert low_summary["reasoning_effort"] == "low"
    assert high_summary["reasoning_effort"] == "high"
    assert low_summary["writer_output_tokens_est"] == 4500
    assert high_summary["writer_output_tokens_est"] == 10000
    assert low_summary["writer"]["estimated_usd"] == pytest.approx(expected_low)
    assert high_summary["writer"]["estimated_usd"] == pytest.approx(expected_high)
    assert high_summary["writer"]["estimated_usd"] > low_summary["writer"]["estimated_usd"] * 2

    auditor_pre = gs.estimate_usd(A_MODEL,
                                 gs.estimate_tokens(gs.AUDITOR_SYSTEM_PROMPT) + gs.AUDITOR_INPUT_DRAFT_EST,
                                 gs.AUDITOR_OUTPUT_TOKENS_EST, provider="openrouter")
    assert high_summary["pre_run_estimated_usd"] == pytest.approx(expected_high + auditor_pre)


# --- normalizacion de hypothesis_tested.label (tilde del LLM) ---------------------------------
@pytest.mark.parametrize("label", [
    "[HIPOTESIS]", "[hipotesis]", "HIPOTESIS", "hipótesis", "[HIPÓTESIS]", " [Hipotesis] ",
])
def test_normalizacion_etiqueta_hipotesis(label):
    out = gs.normalize_hypothesis_label({"label": label, "text": "x"})
    assert out["label"] == "[HIPÓTESIS]"
    assert out["text"] == "x"


def test_normalizacion_etiqueta_desconocida_se_deja_intacta():
    original = {"label": "[TEORIA]", "text": "x"}
    assert gs.normalize_hypothesis_label(original) == original


def test_normalizacion_etiqueta_no_es_dict():
    assert gs.normalize_hypothesis_label(None) is None
    assert gs.normalize_hypothesis_label({"text": "sin label"}) == {"text": "sin label"}


def test_corrida_completa_normaliza_label_sin_tilde(tmp_path, monkeypatch):
    """Si el LLM devuelve [HIPOTESIS] sin tilde, el run NO aborta y guarda [HIPÓTESIS]."""
    pc = write_pattern_card(tmp_path, "pc.json", pattern_card())
    cfg = write_cfg(tmp_path)
    w = writer_data()
    w["hypothesis_tested"] = {"label": "[HIPOTESIS]", "text": "Hipotesis sin tilde"}
    monkeypatch.setattr(gs, "call_llm", make_fake_openrouter(w_data=w))
    args = build_args(tmp_path, cfg, [pc])
    assert gs.run(args, root=tmp_path,
                  env={"OPENROUTER_API_KEY": "k", "MAX_DAILY_USD": "1.0"}) == 0

    rdir = sorted((tmp_path / "runs").iterdir())[-1]
    final = json.loads(next((rdir / "scripts").glob("*.json")).read_text(encoding="utf-8"))
    assert final["hypothesis_tested"]["label"] == "[HIPÓTESIS]"
    assert not list(gs._make_validator(gs.SCRIPT_SCHEMA_PATH).iter_errors(final))

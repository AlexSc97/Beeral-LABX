"""Tests de scripts/llm_client.py: emparejamiento estricto (url, key) anti-fuga.

Cero red (conftest bloquea sockets). Verifican que NUNCA se crucen credenciales:
NOUS_API_KEY jamas va a openrouter.ai y OPENROUTER_API_KEY jamas va a LLM_BASE_URL.
"""
import pytest

import llm_client as lc

OR_URL = "https://openrouter.ai/api/v1/chat/completions"
NOUS_ROOT = "https://inference-api.nousresearch.com/v1"
NOUS_URL = NOUS_ROOT + "/chat/completions"


# --- resolve_provider: emparejamiento estricto ------------------------------------------------
def test_auto_solo_openrouter():
    cfg = lc.resolve_provider({"OPENROUTER_API_KEY": "or-key"}, "auto")
    assert cfg["provider"] == "openrouter"
    assert cfg["base_url"] == OR_URL
    assert cfg["api_key"] == "or-key"


def test_auto_solo_nous():
    cfg = lc.resolve_provider({"NOUS_API_KEY": "nous-key", "LLM_BASE_URL": NOUS_ROOT}, "auto")
    assert cfg["provider"] == "nous"
    assert cfg["base_url"] == NOUS_URL
    assert cfg["api_key"] == "nous-key"
    assert "openrouter.ai" not in cfg["base_url"]


def test_auto_ambas_prioriza_openrouter():
    cfg = lc.resolve_provider(
        {"OPENROUTER_API_KEY": "or-key", "NOUS_API_KEY": "nous-key", "LLM_BASE_URL": NOUS_ROOT}, "auto")
    assert cfg["provider"] == "openrouter"
    assert cfg["base_url"] == OR_URL
    assert cfg["api_key"] == "or-key"  # nunca la clave de Nous


def test_auto_sin_credenciales_configerror():
    with pytest.raises(lc.ConfigError):
        lc.resolve_provider({}, "auto")


def test_nous_sin_llm_base_url_configerror():
    with pytest.raises(lc.ConfigError):
        lc.resolve_provider({"NOUS_API_KEY": "nous-key"}, "nous")


def test_openrouter_sin_openrouter_key_configerror():
    with pytest.raises(lc.ConfigError):
        lc.resolve_provider({"NOUS_API_KEY": "nous-key", "LLM_BASE_URL": NOUS_ROOT}, "openrouter")


def test_provider_invalido_configerror():
    with pytest.raises(lc.ConfigError):
        lc.resolve_provider({"OPENROUTER_API_KEY": "k"}, "otro-proveedor")


# --- resolve_provider_name (estimacion sin exigir claves) -------------------------------------
def test_provider_name_explicito():
    assert lc.resolve_provider_name({}, "openrouter") == "openrouter"
    assert lc.resolve_provider_name({}, "nous") == "nous"


def test_provider_name_auto_openrouter():
    assert lc.resolve_provider_name({"OPENROUTER_API_KEY": "k"}, "auto") == "openrouter"


def test_provider_name_auto_nous():
    assert lc.resolve_provider_name(
        {"NOUS_API_KEY": "k", "LLM_BASE_URL": NOUS_ROOT}, "auto") == "nous"


def test_provider_name_auto_sin_credenciales_default_openrouter():
    assert lc.resolve_provider_name({}, "auto") == "openrouter"


# --- normalize_nous_base_url ------------------------------------------------------------------
def test_normaliza_raiz_a_chat_completions():
    assert lc.normalize_nous_base_url(NOUS_ROOT) == NOUS_URL


def test_normaliza_con_barra_final():
    assert lc.normalize_nous_base_url(NOUS_ROOT + "/") == NOUS_URL


def test_normaliza_ya_con_chat_completions():
    assert lc.normalize_nous_base_url(NOUS_URL) == NOUS_URL


def test_normaliza_ya_con_chat_completions_y_barra():
    assert lc.normalize_nous_base_url(NOUS_URL + "/") == NOUS_URL


def test_rechaza_sin_esquema_http():
    with pytest.raises(lc.ConfigError):
        lc.normalize_nous_base_url("inference-api.nousresearch.com/v1")


def test_rechaza_ftp():
    with pytest.raises(lc.ConfigError):
        lc.normalize_nous_base_url("ftp://inference-api.nousresearch.com/v1")


def test_rechaza_openrouter_host():
    with pytest.raises(lc.ConfigError):
        lc.normalize_nous_base_url("https://openrouter.ai/api/v1")


def test_rechaza_openrouter_host_mayusculas():
    with pytest.raises(lc.ConfigError):
        lc.normalize_nous_base_url("https://OPENROUTER.AI/api/v1")


# --- call_llm: usa el par (url, key) resuelto, sin cruzar ------------------------------------
def test_call_llm_posta_al_base_url_con_la_key(monkeypatch):
    captured = {}

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    def fake_post(url, headers, json, timeout):
        captured["url"] = url
        captured["auth"] = headers["Authorization"]
        captured["payload"] = json
        return FakeResp()

    monkeypatch.setattr("requests.post", fake_post)
    cfg = {"base_url": NOUS_URL, "api_key": "nous-key", "provider": "nous"}
    out = lc.call_llm(cfg, "deepseek/deepseek-v4-pro-0813", {"model": "x"})
    assert out == {"ok": True}
    assert captured["url"] == NOUS_URL
    assert captured["auth"] == "Bearer nous-key"
    assert "openrouter.ai" not in captured["url"]


def test_call_llm_openrouter_no_recibe_nous_key(monkeypatch):
    captured = {}

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"ok": True}

    def fake_post(url, headers, json, timeout):
        captured["url"] = url
        captured["auth"] = headers["Authorization"]
        return FakeResp()

    monkeypatch.setattr("requests.post", fake_post)
    cfg = {"base_url": OR_URL, "api_key": "or-key", "provider": "openrouter"}
    lc.call_llm(cfg, "m", {"model": "x"})
    assert captured["url"] == OR_URL
    assert captured["auth"] == "Bearer or-key"
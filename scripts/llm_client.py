#!/usr/bin/env python3
"""Cliente LLM compartido con emparejamiento estricto (url, key) anti-fuga de credenciales.

Regla de oro: la URL del endpoint y la API key se resuelven SIEMPRE juntas, nunca por
separado. Asi es imposible enviar NOUS_API_KEY a openrouter.ai ni OPENROUTER_API_KEY a
LLM_BASE_URL.

Proveedores:
- openrouter: https://openrouter.ai/api/v1/chat/completions + OPENROUTER_API_KEY
- nous:      ${LLM_BASE_URL} (normalizado a .../chat/completions) + NOUS_API_KEY
- auto:      OpenRouter si existe OPENROUTER_API_KEY; si no, Nous si existen
             NOUS_API_KEY + LLM_BASE_URL; si no, ConfigError.
"""
from __future__ import annotations

import os

OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
OPENROUTER_HOST = "openrouter.ai"


class ConfigError(Exception):
    """Configuracion de proveedor LLM invalida (clave ausente, URL invalida o cruzada)."""


def normalize_nous_base_url(raw: str) -> str:
    """Normaliza LLM_BASE_URL a un endpoint /chat/completions valido y no-OpenRouter."""
    url = (raw or "").strip().rstrip("/")
    if not url.lower().startswith(("http://", "https://")):
        raise ConfigError(f"LLM_BASE_URL debe usar esquema http(s):// (recibido {raw!r})")
    if OPENROUTER_HOST in url.lower():
        raise ConfigError(
            "LLM_BASE_URL apunta a openrouter.ai: no se permite cruzar credenciales entre proveedores")
    if url.endswith("/chat/completions"):
        return url
    return url + "/chat/completions"


def resolve_provider_name(env: dict | None = None, provider: str = "auto") -> str:
    """Nombre del proveedor ('openrouter'|'nous') segun env + flag, SIN exigir que la clave exista.

    Util para estimar costes antes de resolver credenciales (p. ej. en --dry-run).
    """
    env = os.environ if env is None else env
    provider = (provider or "auto").strip().lower()
    if provider in ("openrouter", "nous"):
        return provider
    if (env.get("OPENROUTER_API_KEY") or "").strip():
        return "openrouter"
    if (env.get("NOUS_API_KEY") or "").strip() and (env.get("LLM_BASE_URL") or "").strip():
        return "nous"
    return "openrouter"


def resolve_provider(env: dict | None = None, provider: str = "auto") -> dict:
    """Resuelve el par (base_url, api_key) segun el proveedor, sin cruzar claves.

    Devuelve {"base_url": str, "api_key": str, "provider": "openrouter"|"nous"}.
    Lanza ConfigError si el proveedor pedido no tiene sus credenciales.
    """
    env = os.environ if env is None else env
    provider = (provider or "auto").strip().lower()
    or_key = (env.get("OPENROUTER_API_KEY") or "").strip()
    nous_key = (env.get("NOUS_API_KEY") or "").strip()
    nous_base = (env.get("LLM_BASE_URL") or "").strip()

    if provider == "openrouter":
        if not or_key:
            raise ConfigError("--provider openrouter requiere OPENROUTER_API_KEY en .env")
        return {"base_url": OPENROUTER_URL, "api_key": or_key, "provider": "openrouter"}

    if provider == "nous":
        if not nous_key or not nous_base:
            raise ConfigError("--provider nous requiere NOUS_API_KEY y LLM_BASE_URL en .env")
        return {"base_url": normalize_nous_base_url(nous_base), "api_key": nous_key, "provider": "nous"}

    if provider != "auto":
        raise ConfigError(f"--provider invalido: {provider!r} (valores: auto, openrouter, nous)")

    # auto: OpenRouter primero, luego Nous. Nunca se cruzan claves.
    if or_key:
        return {"base_url": OPENROUTER_URL, "api_key": or_key, "provider": "openrouter"}
    if nous_key and nous_base:
        return {"base_url": normalize_nous_base_url(nous_base), "api_key": nous_key, "provider": "nous"}
    raise ConfigError(
        "ninguna clave definida en .env (buscadas: OPENROUTER_API_KEY, o NOUS_API_KEY + LLM_BASE_URL)")


def call_llm(provider_cfg: dict, model: str, payload: dict) -> dict:
    """POST al endpoint resuelto con la clave resuelta. Devuelve el JSON de la respuesta."""
    import requests
    resp = requests.post(provider_cfg["base_url"], headers={
        "Authorization": f"Bearer {provider_cfg['api_key']}",
        "Content-Type": "application/json",
    }, json=payload, timeout=120)
    resp.raise_for_status()
    return resp.json()
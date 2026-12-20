---
name: multimodal-deconstructor
description: "Descarga temporal, métricas físicas, 3 keyframes y pattern_card."
version: 0.1.0
metadata:
  hermes:
    category: viral
---

# multimodal-deconstructor

## Objetivo
Para un `video_id` seleccionado por el operador, extraer señales físicas y 3 keyframes, y generar una `pattern_card`. La descarga es temporal.

## Entradas
- `video_id` aprobado por el operador (del ranking).
- `data/db/radar.sqlite` para sus metadatos.

## Salidas
- `runs/<run_id>/pattern_cards/<video_id>.json`.
- Temporales en `data/tmp_media/<video_id>/` (se borran al terminar, con éxito o error).
- Esquema JSON obligatorio: `schemas/pattern_card.json`.

## Herramientas permitidas
Solo: `.venv/bin/python` y `.venv/bin/pytest` ejecutando scripts de `scripts/`, lectura/escritura dentro del proyecto. `yt-dlp` (una descarga por video), `ffmpeg`, `ffprobe`. Script previsto: `scripts/deconstruct.py`.
Parte LLM: solo `narrative_structure` y la descripción de keyframes, con modelo económico y respetando `MAX_DAILY_USD`.

## Restricciones técnicas
- La `pattern_card` incluye `platform` (obligatorio).
- v1: `physical_metrics` y `visual_hook_keyframes` pueden ser `null`; si no se calculan, no se rellenan a mano.
- Keyframes exactos en 0.5 s, 1.5 s y 3.0 s; la descripción visual se basa solo en ellos.
- `max_verbatim_words` <= 15; nunca copiar guion ajeno por encima de ese límite.
- `retention_hypothesis` siempre con etiqueta `[HIPÓTESIS]`.
- Los medios no se versionan (`*.mp4`, `*.wav`, `*.mp3` están en .gitignore).

## Criterio de fallo
Detenerse y pedir aprobación si: falla la descarga o ffmpeg/ffprobe, el video no tiene la duración suficiente para los 3 frames, la `pattern_card` no valida, el gasto estimado supera el tope diario, o el criterio de selección es ambiguo. Limpiar `data/tmp_media/` antes de parar.

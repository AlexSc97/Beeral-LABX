---
name: outlier-ranker
description: "Calcula outliers y ranking en Python puro desde los snapshots."
version: 0.1.0
metadata:
  hermes:
    category: viral
---

# outlier-ranker

## Objetivo
Calcular, de forma determinista y sin LLM, qué videos rinden por encima de lo normal en su canal y ordenarlos.

## Entradas
- Snapshots en `data/db/radar.sqlite` (validados con `schemas/video_snapshot.json`).
- `config/scoring.yaml` (pesos, edad mínima, amortiguador, mínimo de vistas).

## Salidas
- Filas en la tabla `outlier_opportunities` y `runs/<run_id>/ranking.json`.
- Esquema JSON obligatorio: `schemas/outlier_opportunity.json`, con `scoring_config_version` tomado de `config/scoring.yaml`.

## Herramientas permitidas
Solo: `.venv/bin/python` y `.venv/bin/pytest` ejecutando scripts de `scripts/`, lectura/escritura dentro del proyecto. Script previsto: `scripts/rank_outliers.py` (pandas permitido).

## Restricciones técnicas
- Cero LLM y cero red. Todo cálculo en Python.
- Se excluyen videos con edad < `min_age_hours` o vistas < `min_views_for_ranking`.
- `velocity_per_hour = views / (edad_horas + age_buffer_hours)`.
- `engagement_rate` es `null` si `likes` o `comments` son `null` en el snapshot; el resultado incluye `platform`, `url` y `channel_sample_size`.
- `acceleration` es `null` si el video tiene un solo snapshot.
- Misma entrada + misma config = misma salida (orden de desempate por `video_id`).
- Cubierto por tests en `tests/` con datos sintéticos.

## Criterio de fallo
Detenerse si: los pesos no suman 1.0, falta algún parámetro de config, un snapshot no valida, la mediana del canal no se puede calcular (datos insuficientes) o un resultado no valida contra el esquema.

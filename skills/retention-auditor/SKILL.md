---
name: retention-auditor
description: "Ingesta métricas de mis videos y evalúa hipótesis de retención."
version: 0.1.0
metadata:
  hermes:
    category: viral
---

# retention-auditor

## Objetivo
Cerrar el bucle: registrar el rendimiento real de los videos propios y comparar cada resultado con la hipótesis que se quería probar.

## Entradas
- Métricas que el operador exporta o introduce (CSV/JSON en `data/raw/own/`).
- `pattern_card` y variante de hook asociadas al video, si existen.

## Salidas
- Filas en la tabla `own_video_metrics` y `runs/<run_id>/audit.json`.
- Esquema JSON obligatorio: `schemas/own_video_metric.json`.
- Informe breve con etiquetas [DATO] y [HIPÓTESIS] y cita de `own_video_id`, fuente y fecha UTC.

## Herramientas permitidas
Solo: `.venv/bin/python` y `.venv/bin/pytest` ejecutando scripts de `scripts/`, lectura/escritura dentro del proyecto. Script previsto: `scripts/ingest_own_metrics.py`. El LLM solo redacta la lectura del resultado.

## Restricciones técnicas
- Los números los carga y calcula Python; el LLM no los recalcula.
- `viewed_vs_swiped_pct` (0-100), `apv_pct` (0-1000) y `avg_view_duration_sec` pueden ser `null` en el registro inicial (`verdict: pendiente`). Se exigen `duration_sec` y `reference_video_ids` (puede ser `[]`).
- `views_24h`/`views_72h` son `null` hasta que pase ese plazo; `verdict` queda `pendiente`.
- `verdict` (`confirmada`, `refutada`, `inconclusa`) solo con datos completos y criterio definido de antemano por el operador.
- Un solo video no prueba una hipótesis: declarar la muestra insuficiente.

## Criterio de fallo
Detenerse y pedir aprobación si: un registro no valida, faltan métricas obligatorias, el valor está fuera de rango, el criterio de veredicto es ambiguo o las métricas no se pueden asociar a un `own_video_id`.

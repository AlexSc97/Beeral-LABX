---
name: script-architect
description: "Genera guion/storyboard desde pattern_cards y lo audita de forma adversarial."
version: 0.1.0
metadata:
  hermes:
    category: viral
---

# script-architect

## Objetivo
A partir de una o más `pattern_card` aprobadas, generar un guion/storyboard original para video corto que respete las restricciones físicas extraídas de esas referencias, y someterlo a una auditoría adversarial en busca de fallos de retención.

## Entradas
- Una o más `pattern_card` (paths a `schemas/pattern_card.json`).
- `topic`, `niche` (`^[a-z0-9_]+$`), `angle` (ángulo original) y `platform` de destino.
- `config/scoring.yaml` para el tope `llm_budget.max_daily_usd`.

## Salidas
- `runs/<run_id>/scripts/<script_id>.json` (100% conforme a `schemas/script_storyboard.json`).
- `runs/<run_id>/scripts/<script_id>.md` (guion y tabla de escenas para revisión humana + veredicto del auditor).
- `runs/<run_id>/script_summary.json` (desglose de tokens y `actual_usd` de guionista, auditor y total).

## Herramientas permitidas
Solo: `.venv/bin/python` y `.venv/bin/pytest` ejecutando scripts de `scripts/`, lectura/escritura dentro del proyecto. Script previsto: `scripts/generate_script.py`.
Parte LLM: dos llamadas con modelos distintos (guionista y auditor adversarial), respetando `MAX_DAILY_USD`.

## Restricciones técnicas
- El guionista y el auditor deben ser modelos distintos; los precios se leen de `MODEL_PRICES` (hardcoded).
- `target_constraints` y `computed_metrics` se calculan SIEMPRE en Python, nunca por el LLM.
- La línea de tiempo (`scene_index`, `start_sec`, `end_sec`, `duration_sec`) se verifica en Python: secuencia estricta 1..N, `scenes[0].start_sec == 0.0`, continuidad y `duration_sec == end_sec - start_sec`. Si el LLM la rompe, se aborta (exit 2); no se auto-repara.
- Anti-plagio: `max_verbatim_words_vs_refs <= 15` frente a los textos de referencia de las `pattern_card` (y de `extract_report.json`/`--ref-transcripts` si existen).
- El auditor emite `verdict` en `aprobado`/`revisar`/`rechazado`, el segundo exacto de mayor riesgo de swipe y hasta 10 puntos de retención.

## Criterio de fallo
Detenerse y pedir aprobación si: un `pattern_card` no valida, los modelos coinciden o no están registrados, el gasto estimado supera el tope, la línea de tiempo es discontinua, se detecta plagio (>15 palabras) o el objeto final no valida contra el esquema.

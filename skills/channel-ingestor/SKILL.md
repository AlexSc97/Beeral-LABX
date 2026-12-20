---
name: channel-ingestor
description: "Extrae snapshots de canales semilla con yt-dlp hacia SQLite/JSON."
version: 0.1.0
metadata:
  hermes:
    category: viral
---

# channel-ingestor

## Objetivo
Leer los canales activos de `config/channels.yaml` y guardar un `video_snapshot` por video con metadatos crudos (sin descargar medios).

## Entradas
- `config/channels.yaml` (solo entradas con `active: true`).
- Parámetro opcional: número máximo de videos por canal.

## Salidas
- JSON crudo en `data/raw/<YYYYMMDD>/<channel_id>/<video_id>.json`.
- Filas en `data/db/radar.sqlite` (tabla `video_snapshots`).
- Registro de la corrida en `logs/` y `runs/<run_id>/`.
- Esquema JSON obligatorio: `schemas/video_snapshot.json` (cada registro se valida antes de guardarse).

## Herramientas permitidas
Solo: `.venv/bin/python` y `.venv/bin/pytest` ejecutando scripts de `scripts/`, lectura/escritura dentro del proyecto. `yt-dlp` solo con `--skip-download` y `--dump-json`/`--flat-playlist`. Script previsto: `scripts/ingest_channels.py`.

## Restricciones técnicas
- Prohibido descargar video o audio.
- `likes`/`comments` ocultos, `channel_handle` ausente y `published_at` desconocida se guardan como `null`, nunca inventados; `published_at_precision` (`exact`, `date_only`, `unknown`) es obligatorio.
- `captured_at` en UTC (sufijo Z); `source` incluye la versión de yt-dlp.
- Pausa entre peticiones; sin reintentos en bucle (máx. 2 por video).
- Un snapshot nuevo no sobrescribe uno anterior: se añade.

## Criterio de fallo
Detenerse y pedir aprobación humana si: un registro no valida contra el esquema, yt-dlp falla o devuelve datos incompletos, el canal no resuelve, o `channels.yaml` es ambiguo. No guardar registros parciales como válidos.

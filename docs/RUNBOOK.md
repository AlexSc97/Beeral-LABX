# RUNBOOK — Radar mínimo + bucle cerrado

Todos los comandos se ejecutan desde la raíz del proyecto:
`cd /home/alex/Escritorio/Laboratorio`

Estado: la estructura, config, esquemas y skills existen. Los scripts de `scripts/` marcados como
(PENDIENTE) aún NO están escritos; los comandos son el contrato previsto. Si un comando falla con
"No such file", es que el script todavía no se ha creado.

## 0. Preparación (una vez)
```
cp .env.example .env            # rellenar OPENROUTER_API_KEY, FEATHERLESS_API_KEY, MAX_DAILY_USD
chmod 600 .env
.venv/bin/pip install -r requirements.txt     # solo si se recrea el .venv
ffmpeg -version | head -1 && ffprobe -version | head -1
```
Editar `config/channels.yaml` (poner `active: true` en canales reales) y `config/scoring.yaml`.
`llm_budget.max_daily_usd` debe coincidir con `MAX_DAILY_USD` en `.env`.

## 1. Tests y validación de contratos
```
.venv/bin/pytest -q
```
Salida: solo consola (cache en `.pytest_cache/`, ignorada por git).
Validar un JSON contra un esquema a mano:
```
.venv/bin/python -c "import json,sys;from jsonschema import Draft202012Validator as V,FormatChecker;s=json.load(open('schemas/video_snapshot.json'));d=json.load(open(sys.argv[1]));e=list(V(s,format_checker=FormatChecker()).iter_errors(d));print(e or 'OK')" data/raw/EJEMPLO.json
```

## 2. Bloques del pipeline

| Bloque | Comando | Produce |
|---|---|---|
| channel-ingestor | `.venv/bin/python scripts/ingest_channels.py` (PENDIENTE) | `data/raw/<YYYYMMDD>/<channel_id>/<video_id>.json`, tabla `video_snapshots` en `data/db/radar.sqlite`, log en `logs/`, `runs/<run_id>/` |
| outlier-ranker | `.venv/bin/python scripts/rank_outliers.py` (PENDIENTE) | tabla `outlier_opportunities` en `data/db/radar.sqlite`, `runs/<run_id>/ranking.json` |
| multimodal-deconstructor | `.venv/bin/python scripts/deconstruct.py --video-id <ID>` (PENDIENTE) | `runs/<run_id>/pattern_cards/<video_id>.json`; temporales en `data/tmp_media/<video_id>/` (se borran al terminar) |
| retention-auditor | `.venv/bin/python scripts/ingest_own_metrics.py <archivo>` (PENDIENTE) | tabla `own_video_metrics` en `data/db/radar.sqlite`, `runs/<run_id>/audit.json` |

Orden normal: ingestor -> ranker -> (el operador elige un video) -> deconstructor -> publicar -> auditor.
Todo lo que se escribe en `data/raw/`, `data/db/*.sqlite*`, `data/tmp_media/`, `runs/` y `logs/` está
excluido de git.

Usar las skills desde Hermes: `viral chat` (perfil `viral`, skills en la categoría `viral`).

## 3. Actualizar yt-dlp (cuando YouTube cambie algo)
Síntomas: errores 403, "Sign in to confirm", "Unable to extract", formatos vacíos.
```
.venv/bin/yt-dlp --version
.venv/bin/pip install -U yt-dlp
.venv/bin/yt-dlp --version
.venv/bin/pip freeze > requirements.txt
.venv/bin/pytest -q
git diff requirements.txt
```
Si sigue fallando tras actualizar, detenerse y avisar al operador (criterio de parada: error de
extracción). No reintentar en bucle. Si la actualización rompe algo, volver atrás con
`.venv/bin/pip install yt-dlp==<versión anterior>` (la versión anterior está en `git diff requirements.txt`
o en el `requirements.txt` previo).

## 4. Limpiar una corrida fallida
1. Identificar la corrida: `ls -t runs/ | head -3` y revisar `logs/` (el más reciente).
2. Borrar temporales de medios (siempre seguro, no son datos):
   ```
   rm -rf data/tmp_media/*
   ```
3. Descartar los resultados de esa corrida (solo si el operador lo aprueba):
   ```
   rm -rf runs/<run_id>
   ```
4. Datos crudos de la corrida (`data/raw/<fecha>/`) y filas en SQLite: NO se borran automáticamente.
   Los snapshots son históricos y no sobrescriben a los anteriores. Si hay filas inválidas o parciales de
   esa corrida, revisar con el operador antes de eliminarlas; hacer copia antes:
   ```
   cp data/db/radar.sqlite data/db/radar.sqlite.bak-$(date -u +%Y%m%dT%H%M%SZ)
   ```
   (los `*.sqlite*` están ignorados por git).
5. Reejecutar el bloque que falló y comprobar `.venv/bin/pytest -q`.

## 5. Gasto LLM
Tope diario: `MAX_DAILY_USD` (.env) = `llm_budget.max_daily_usd` (config/scoring.yaml). Si el gasto estimado
lo supera o no puede estimarse, detenerse y pedir aprobación.

## 6. Perfil Hermes
- Perfil: `viral` (`~/.hermes/profiles/viral`), SOUL.md copiado desde la raíz del proyecto.
- Si se edita `SOUL.md` del proyecto, recopiar: `cp SOUL.md ~/.hermes/profiles/viral/SOUL.md`.
- Skills enlazadas por symlink en `~/.hermes/profiles/viral/skills/viral/`; se editan en `skills/` del proyecto.
- Desenlazar: `rm ~/.hermes/profiles/viral/skills/viral/<skill>` (borra solo el enlace).

# RUNBOOK — Radar mínimo + bucle cerrado

Todos los comandos se ejecutan desde la raíz del proyecto
(`C:\Users\Asjer\OneDrive\Desktop\LABSX\Bee Ral`). Los ejemplos usan el venv del proyecto
(`.venv\Scripts\python.exe`, Python 3.12); en git-bash sirven tanto las barras invertidas como `/`.

Este documento es el compañero operativo de `README.md`: el README explica la arquitectura y los
contratos; aquí están los comandos y el orden de ejecución.

## 0. Preparación (una vez)
```
cp .env.example .env            # rellenar OPENROUTER_API_KEY, o NOUS_API_KEY + LLM_BASE_URL, y MAX_DAILY_USD
.venv\Scripts\python.exe -m pip install -r requirements.txt     # solo si se recrea el .venv
ffmpeg -version | head -1 && ffprobe -version | head -1
```
Editar `config/channels.yaml` (poner `active: true` en canales reales) y `config/scoring.yaml`.
`llm_budget.max_daily_usd` debe coincidir con `MAX_DAILY_USD` en `.env`.

## 1. Tests y validación de contratos
```
.venv\Scripts\python.exe -m pytest -q
```
Salida: solo consola (cache en `.pytest_cache/`, ignorada por git).
Validar un JSON contra un esquema a mano:
```
.venv\Scripts\python.exe -c "import json,sys;from jsonschema import Draft202012Validator as V,FormatChecker;s=json.load(open('schemas/video_snapshot.json'));d=json.load(open(sys.argv[1]));e=list(V(s,format_checker=FormatChecker()).iter_errors(d));print(e or 'OK')" data/raw/EJEMPLO.json
```

## 2. Bloques del pipeline

Todos los scripts existen y están cubiertos por `pytest`. El número de bloque es el mismo que usan
los mensajes de commit y `README.md`.

| Bloque | Comando | Produce |
|---|---|---|
| 1 · channel-ingestor | `.venv\Scripts\python.exe scripts/ingest_channels.py --max-videos 20` (`--dry-run`, `--force`) | `data/raw/<YYYYMMDD>/<channel_id>/<video_id>_T21Z.json`, tabla `video_snapshots` en `data/db/radar.sqlite`, log en `logs/ingest_<ts>.log`, `runs/ingest_<ts>/` |
| 2 · outlier-ranker | `.venv\Scripts\python.exe scripts/rank_outliers.py --top 15` (`--niche`, `--max-age-days`, `--dry-run`) | tabla `outlier_opportunities`, `runs/rank_<ts>/ranking.json`, `ranking_view.json`, `rank_summary.json` |
| 3 · multimodal-deconstructor | `.venv\Scripts\python.exe scripts/deconstruct.py --video-id <ID>` (`--extract-only`, `--provider`, `--model`, `--max-usd`) | `runs/deconstruct_<ts>/pattern_cards/<video_id>.json`, `deconstruct_summary.json`; temporales en `data/tmp_media/<video_id>/` (se borran al terminar) |
| 4 · script-architect | `.venv\Scripts\python.exe scripts/generate_script.py --pattern-cards ... --topic "..." --niche <nicho> --angle "..." --dry-run` | `runs/script_<ts>/scripts/<script_id>.json` + `.md`, `runs/script_<ts>/script_summary.json` |
| 5 · short-assembler (Audio-First) | `.venv\Scripts\python.exe scripts/assemble_short.py --script runs/script_<ts>/scripts/<id>.json --export-timing-only` | `runs/render_<ts>/output/master.wav`, `output/<script_id>.ass`, `timing_manifest.json` |
| 5b · shotlist-builder | `.venv\Scripts\python.exe scripts/build_shotlist.py --timing-manifest runs/render_<ts>/timing_manifest.json --all-shots --template-blend assets/3d/templates/spino_hero_master.blend` | `runs/render_<ts>/shotlist.json`, `runs/render_<ts>/shots/shot_XX.json` |
| 5c · render-batch | `.venv\Scripts\python.exe scripts/render_run_batch.py --run-dir runs/render_<ts> --assemble --bgm assets/audio/<track>.mp3 --output-name <slug>.mp4` | `runs/render_<ts>/assets_3d/scene_XX.mp4` y el MP4 final en `output/` |
| lateral · retention-auditor | `.venv\Scripts\python.exe scripts/ingest_own_metrics.py <archivo>` | tabla `own_video_metrics`, `runs/<ts>/audit.json` |

Orden normal: ingestor -> ranker -> (el operador elige un video) -> deconstructor -> guion ->
audio primero -> shotlist -> render 3D + ensamblado -> publicar -> auditor.

`build_shotlist.py` sin `--template-blend` (o apuntando a `short_template.blend`) imprime un
`[WARN]`: esa plantilla es el cascarón vacío (cámara, luces, agua, niebla) **sin el héroe**. Para
el máster validado usa `assets/3d/templates/spino_hero_master.blend`.

`render_run_batch.py` acepta `--shots-dir` (default `<run_dir>/shots`) y `--assets-dir` (default
`<run_dir>/assets_3d`); con `--assemble` pasa ese mismo `--assets-dir` a
`assemble_short.py --reuse-run`. `--only 2,3,4` procesa un subconjunto y `--force` re-renderiza.

Todo lo que se escribe en `data/raw/`, `data/db/*.sqlite*`, `data/tmp_media/`, `runs/` y `logs/`
está excluido de git.

Usar las skills desde Hermes: el rol de cada bloque está descrito en `skills/*/SKILL.md`.

## 3. Actualizar yt-dlp (cuando YouTube cambie algo)
Síntomas: errores 403, "Sign in to confirm", "Unable to extract", formatos vacíos.
```
.venv\Scripts\yt-dlp.exe --version
.venv\Scripts\python.exe -m pip install -U yt-dlp
.venv\Scripts\python.exe -m pip freeze > requirements.txt
.venv\Scripts\python.exe -m pytest -q
git diff requirements.txt
```
Si sigue fallando tras actualizar, detenerse y avisar al operador (criterio de parada: error de
extracción). No reintentar en bucle. Si la actualización rompe algo, volver atrás instalando la
versión anterior de `yt-dlp` (la que aparece en el `git diff requirements.txt`).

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
   Los snapshots son históricos y no sobrescriben a los anteriores. Si hay filas inválidas o
   parciales de esa corrida, revisar con el operador antes de eliminarlas; hacer copia antes:
   ```
   cp data/db/radar.sqlite data/db/radar.sqlite.bak-$(date -u +%Y%m%dT%H%M%SZ)
   ```
   (los `*.sqlite*` están ignorados por git).
5. Reejecutar el bloque que falló y comprobar `.venv\Scripts\python.exe -m pytest -q`.

## 5. Gasto LLM
Tope efectivo = `min(MAX_DAILY_USD, llm_budget.max_daily_usd)`. Si el gasto estimado lo supera o no
puede estimarse, los scripts abortan con `ConfigError` (exit 2) antes de la llamada. Detenerse y
pedir aprobación al operador.

## 6. Skills y SOUL
- `skills/*/SKILL.md` describen el rol de cada bloque para Hermes; `SOUL.md` define el rol del
  analista (cita obligatoria, `[DATO]` vs `[HIPÓTESIS]`, prohibido calcular a mano).
- Ambos son contratos de comportamiento, no configuración del pipeline. Si se edita `SOUL.md` y se
  usa un perfil de Hermes aparte, recopiar el archivo al `HERMES_HOME` de ese perfil.

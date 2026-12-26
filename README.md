# Bee Ral — Radar de retención + fábrica de Shorts (pipeline por bloques)

Sistema local que cierra el bucle completo de un video corto: descubrir outliers en YouTube,
deconstruir el patrón narrativo que los hace funcionar, generar un guion/storyboard auditado,
sintetizar el audio, y producir el MP4 vertical 1080x1920 con escenas 3D renderizadas en Blender.

Todo corre en local. La única parte con red es la ingesta (yt-dlp) y las llamadas al LLM
(OpenRouter o Nous Portal). El render 3D es determinista: los mismos `.blend` + el mismo
`timing_manifest.json` producen el mismo número de frames.

- Python: `3.12` (verificado con `.venv\Scripts\python.exe` → 3.12.10)
- FFmpeg / ffprobe: `9.0.1` (build gyan.dev)
- Blender: `5.3.0` (EEVEE, headless)
- Tests: `219 passed` (`pytest -q`)

---

## 1. Arquitectura por bloques

Los bloques son la unidad de trabajo del proyecto; cada uno tiene su script, su contrato de
entrada/salida y sus tests. El número de bloque es el que usan los mensajes de commit y el
operatorio; los nombres son las skills expuestas a Hermes.

```
                       ┌─────────────────────────────────────────────────────────┐
                       │  Bloque 0 — contratos                                   │
                       │  schemas/*.json  config/*.yaml  skills/*/SKILL.md       │
                       └─────────────────────────────────────────────────────────┘
                                            │
  Bloque 1  ingest_channels.py ─────────────┤  data/raw/**.json + SQLite video_snapshots
  (channel-ingestor, yt-dlp)                │
                                            ▼
  Bloque 2  rank_outliers.py ───────────────┤  SQLite outlier_opportunities + runs/rank_*/ranking.json
  (outlier-ranker, determinista)            │
                                            ▼   ← el operador elige UN video_id
  Bloque 3  deconstruct.py ─────────────────┤  runs/deconstruct_*/pattern_cards/<video_id>.json
  (multimodal-deconstructor, keyframes+LLM) │
                                            ▼
  Bloque 4  generate_script.py ─────────────┤  runs/script_*/scripts/<script_id>.json (+ .md)
  (script-architect + auditor adversarial)  │  valida contra schemas/script_storyboard.json
                                            ▼
  Bloque 5  assemble_short.py ──────────────┤  runs/render_*/output/master.wav
  (Audio-First: edge-tts + whisper + ffmpeg)│  runs/render_*/output/<script_id>.ass
                                            │  runs/render_*/timing_manifest.json   ← puente
                                            ▼
  Bloque 5b build_shotlist.py ──────────────┤  runs/render_*/shotlist.json
  (generador de shotlists)                  │  runs/render_*/shots/shot_01..NN.json
                                            ▼
  Bloque 5c render_run_batch.py ────────────┤  runs/render_*/assets_3d/scene_01..NN.mp4
  (cola de render Blender + --assemble)     │  runs/render_*/output/<slug>.mp4  (+ BGM)
```

Bloque lateral que no alimenta la cadena de producción, sino la calibración:

```
  retention-auditor  ingest_own_metrics.py ──  SQLite own_video_metrics + runs/*/audit.json
```

### 1.1 Por qué el audio va primero (Bloque 5 es Audio-First)

El audio es la fuente de verdad de la duración. `assemble_short.py --export-timing-only`:

1. sintetiza la voz por escena con `edge-tts` (voz `es-MX-JorgeNeural`, `+10%`);
2. normaliza y concatena en `output/master.wav`;
3. transcribe con `faster-whisper` para obtener `word_timings` reales (no estimados);
4. escribe el `.ass` con los word boundaries exactos;
5. exporta `timing_manifest.json` con `fps`, `total_frames` y, por escena, `frames`,
   `duration_sec`, `start_sec`/`end_sec`, `expected_asset_filename` y `word_timings`.

El render 3D consume ese manifiesto. Así la animación nunca se "estira" para cuadrar con un
guion declarado: se renderiza exactamente el número de frames que dura el audio.
Sin `--export-timing-only`, el mismo script salta al MP4 completo usando imágenes/placeholder
como activos por escena.

### 1.2 Qué produce cada bloque (rutas exactas)

| Bloque | Script | Salidas |
|---|---|---|
| 1 | `scripts/ingest_channels.py` | `data/raw/<YYYYMMDD>/<channel_id>/<video_id>_T21Z.json`, tabla `video_snapshots`, `runs/ingest_<ts>/ingest_summary.json`, `logs/ingest_<ts>.log` |
| 2 | `scripts/rank_outliers.py` | tabla `outlier_opportunities`, `runs/rank_<ts>/ranking.json`, `ranking_view.json`, `rank_summary.json` |
| 3 | `scripts/deconstruct.py` | `runs/deconstruct_<ts>/pattern_cards/<video_id>.json`, `deconstruct_summary.json`, `extract_report.json` (con `--extract-only`), temporales en `data/tmp_media/<video_id>/` |
| 4 | `scripts/generate_script.py` | `runs/script_<ts>/scripts/<script_id>.json` + `.md`, `runs/script_<ts>/script_summary.json` |
| 5 | `scripts/assemble_short.py` | `runs/render_<ts>/output/master.wav`, `output/<script_id>.ass`, `timing_manifest.json`, `render_summary.json` (o `reuse_summary_<output_stem>.json` + copia `reuse_summary.json` con `--reuse-run`) |
| 5b | `scripts/build_shotlist.py` | `runs/render_<ts>/shotlist.json`, `runs/render_<ts>/shots/shot_XX.json` |
| 5c | `scripts/render_run_batch.py` | `runs/render_<ts>/assets_3d/scene_XX.mp4`, y con `--assemble` el MP4 final en `output/` |
| lateral | `scripts/ingest_own_metrics.py` | tabla `own_video_metrics`, `runs/<ts>/audit.json` |

Utilidades 3D que no forman parte de la cadena lineal:

| Script | Para qué | Invocación |
|---|---|---|
| `build_blender_template.py` | crea la plantilla EEVEE 1080x1920@30fps | `blender -b --factory-startup -P scripts/build_blender_template.py -- assets/3d/templates/short_template.blend` |
| `inspect_glb.py` | inspector determinista de `.glb` → `<ruta>.glb.meta.json` | `blender -b --factory-startup -P scripts/inspect_glb.py -- assets/3d/models/spinosaurus.glb` |
| `promote_hero_master.py` | promueve un `shot_01.blend` a escena maestra reutilizable (`spino_hero_master.blend`) | `blender -b -P scripts/promote_hero_master.py -- <shot_01.blend> <master.blend>` |
| `apply_style_v2.py` | viste un `.blend` con el estilo "Fábula Pictórica" (perfiles wide/medium/macro, moods) | `blender -b --factory-startup -P scripts/apply_style_v2.py -- --input-blend <in.blend> --output-blend <out.blend> --profile wide [--mood warm]` |
| `repair_scene_v2.py` | continuidad visual (driver de agua, exposure, fstop) sobre un `.blend` ya vestido | `blender -b --factory-startup -P scripts/repair_scene_v2.py -- --blend <b.blend> --exposure 0.05 --fstop 2.0` |
| `verify_shots_v2.py` | auditoría pre-render (frames exactos, driver activo, presupuesto de triángulos, compuerta NDC) | `blender -b --factory-startup -P scripts/verify_shots_v2.py -- <spec.json> <out.json>` |
| `render_blender_shot.py` | worker suelto de un solo shot, con validación ffprobe | `.venv\Scripts\python.exe scripts/render_blender_shot.py --blend <b.blend> --output <scene_01.mp4> --frames 150` |

`render_run_batch.py` ya envuelve a `render_blender_shot.py` para toda la cola; se usa el worker
suelto sólo para depurar una escena.

---

## 2. Requisitos locales

### Software

| Pieza | Versión probada | Notas |
|---|---|---|
| Python | 3.12.10 | venv del proyecto en `.venv\` |
| FFmpeg + ffprobe | 9.0.1 | deben estar en `PATH`; `ffprobe` se usa para validar frames/resolución/fps |
| Blender | 5.3.0 | se autodetecta en `PATH` o en `C:\Program Files\Blender Foundation\*\blender.exe` |
| GPU | EEVEE (probado en RX 5500 XT 6 GB) | el render es headless (`blender -b`) |
| yt-dlp | 2026.12.12 | fijado en `requirements.txt`; se actualiza cuando YouTube cambia |

### Modelos descargados en el primer uso

- `faster-whisper` descarga el modelo (`base` por defecto) desde HuggingFace en la primera
  transcripción. Requiere red una vez.
- `edge-tts` (`edge-tts==7.4.2`) necesita red en cada síntesis de voz.

### Activos que NO viajan en el repo

`.gitignore` excluye `assets/`, `runs/`, `logs/`, `data/raw/`, `data/db/*.sqlite*`,
`data/tmp_media/`, `.venv/` y `.env`. Un clon nuevo necesita reconstruir los activos:

```
assets/3d/models/spinosaurus.glb          + .glb.meta.json  (via inspect_glb.py)
assets/3d/templates/short_template.blend                    (via build_blender_template.py)
assets/3d/templates/spino_hero_master.blend                 (via promote_hero_master.py)
assets/3d/references/scene_01.jpeg ...                      (referencias de look)
assets/audio/*.mp3                                          (BGM opcional)
```

### Instalación

```bash
python -m venv .venv
.venv\Scripts\python.exe -m pip install -r requirements.txt
ffmpeg -version | head -1
ffprobe -version | head -1
```

---

## 3. Configuración

### 3.1 `.env` (raíz del proyecto, nunca versionado)

```bash
cp .env.example .env
```

| Variable | Obligatoria | Uso |
|---|---|---|
| `OPENROUTER_API_KEY` | una de las dos vías | Proveedor por defecto. Si existe, `--provider auto` la usa primero |
| `NOUS_API_KEY` + `LLM_BASE_URL` | una de las dos vías | Nous Portal. Requieren **ambas** juntas; `LLM_BASE_URL` puede ser la raíz `https://.../v1` o el endpoint completo, `llm_client` lo normaliza |
| `FEATHERLESS_API_KEY` | no | No la consume ningún script actual (queda declarada en `.env.example`) |
| `MAX_DAILY_USD` | recomendada | Tope de gasto LLM. Se compara con `llm_budget.max_daily_usd` y se toma el **mínimo** |

Regla de `scripts/llm_client.py`: URL y clave se resuelven **siempre juntas**. Es imposible
mandar `NOUS_API_KEY` a `openrouter.ai` o `OPENROUTER_API_KEY` a `LLM_BASE_URL`; si `LLM_BASE_URL`
apunta a `openrouter.ai`, el cliente aborta con `ConfigError`.

Nunca se imprime ni se registra el contenido de `.env`.

### 3.2 `config/scoring.yaml` — ranking determinista

`weights` (outlier 0.45 / velocity 0.35 / engagement 0.20), `min_age_hours`,
`age_buffer_hours`, `min_views_for_ranking`, `min_channel_sample_size` y
`llm_budget.max_daily_usd`. Cambiar cualquier valor obliga a subir `scoring_config_version`.
`llm_budget.max_daily_usd` debe coincidir con `MAX_DAILY_USD`.

### 3.3 `config/channels.yaml` — canales semilla

Una entrada por canal: `platform`, `handle_or_url`, `niche_tag`, `active`, `notes`.
Sólo se ingestan los `active: true` (hoy: 4 canales YouTube en dos nichos:
`mascotas_reflexion` y `si_fueras_animal`).

### 3.4 Contratos JSON (`schemas/`)

| Esquema | Valida |
|---|---|
| `video_snapshot.json` | cada snapshot de yt-dlp (Bloque 1) |
| `outlier_opportunity.json` | cada fila del ranking (Bloque 2) |
| `pattern_card.json` | la deconstrucción (Bloque 3) — entrada del Bloque 4 |
| `script_storyboard.json` | la salida del Bloque 4 **y la entrada del Bloque 5** (mismo archivo, `additionalProperties: false` en raíz y en cada escena) |
| `own_video_metric.json` | métricas propias del retention-auditor |

`timing_manifest.json`, `shotlist.json` y `shots/shot_XX.json` **no** tienen esquema en
`schemas/`: su contrato es implícito, el que impone el código que los lee.

Validar un JSON a mano contra su esquema:

```bash
.venv\Scripts\python.exe -c "import json,sys;from jsonschema import Draft202012Validator as V,FormatChecker;s=json.load(open('schemas/script_storyboard.json'));d=json.load(open(sys.argv[1]));e=list(V(s,format_checker=FormatChecker()).iter_errors(d));print(e or 'OK')" runs\script_XXXX\scripts\<script_id>.json
```

---

## 4. Flujo CLI paso a paso

Todos los comandos se ejecutan **desde la raíz del proyecto**. Las continuaciones `\` son de
bash/git-bash; en `cmd.exe` el equivalente es `^`.

### Paso 0 — sanity

```bash
.venv\Scripts\python.exe -m pytest -q
```

### Bloque 1 — ingesta (red)

```bash
.venv\Scripts\python.exe scripts/ingest_channels.py --max-videos 20
# opcional: --dry-run (imprime el plan, sin red ni SQLite), --force
```

### Bloque 2 — ranking de outliers (determinista, sin red)

```bash
.venv\Scripts\python.exe scripts/rank_outliers.py --top 15
# opcional: --niche si_fueras_animal, --max-age-days 7, --dry-run
```

Leer `runs/rank_<ts>/ranking_view.json` y elegir **un** `video_id`.

### Bloque 3 — deconstrucción del patrón (red + LLM)

```bash
.venv\Scripts\python.exe scripts/deconstruct.py --video-id <VIDEO_ID>
# opcional: --extract-only (cortes + keyframes + transcripción, sin LLM)
#           --provider openrouter|nous, --model google/gemini-3.7-flash, --max-usd 0.01
```

### Bloque 4 — guion + auditor adversarial (LLM, gasta presupuesto)

```bash
.venv\Scripts\python.exe scripts/generate_script.py \
  --pattern-cards runs/deconstruct_<ts>/pattern_cards/<VIDEO_ID>.json \
  --topic "si fueras un espinosaurio" \
  --niche si_fueras_animal \
  --angle "una cría que no puede esconderse" \
  --target-duration 45 \
  --dry-run
```

Quitar `--dry-run` para ejecutar de verdad. Otros flags: `--provider`, `--writer-model`
(default `deepseek/deepseek-v4-pro-0813`), `--auditor-model` (default `google/gemini-3.7-flash`,
debe ser **distinto** del guionista), `--reasoning-effort none|low|high` (default `low`),
`--max-usd`, `--ref-transcripts`.

El script valida la línea de tiempo (contigua desde 0.0, `duration = end - start`), el
anti-plagio (`max_verbatim_words_vs_refs <= 15`) y el objeto final contra
`schemas/script_storyboard.json` antes de escribir nada.

### Bloque 5 — audio primero (local, sin red salvo edge-tts)

```bash
.venv\Scripts\python.exe scripts/assemble_short.py \
  --script runs/script_<ts>/scripts/<script_id>.json \
  --export-timing-only
```

Salida: `runs/render_<ts>/output/master.wav`, `output/<script_id>.ass`,
`runs/render_<ts>/timing_manifest.json`.

Si no se va a renderizar 3D (video con imágenes), la variante es:

```bash
.venv\Scripts\python.exe scripts/assemble_short.py \
  --script runs/script_<ts>/scripts/<script_id>.json \
  --assets-dir <carpeta con scene_01.png|jpg|mp4 ...> \
  [--placeholder-visuals] [--bgm assets/audio/<track>.mp3]
```

### Bloque 5b — shotlists para el render 3D

```bash
.venv\Scripts\python.exe scripts/build_shotlist.py \
  --timing-manifest runs/render_<ts>/timing_manifest.json \
  --all-shots \
  --template-blend assets/3d/templates/spino_hero_master.blend
```

**`--template-blend` es obligatorio en la práctica.** El default
(`assets/3d/templates/short_template.blend`) es el cascarón vacío: cámara, luces, agua y niebla,
sin héroe. El máster validado (`spino_hero_master.blend`) trae el `.glb` importado, la jungla y
el rig. Sin el flag, los shots salen sin dinosaurio y sin error.

Salida: `runs/render_<ts>/shotlist.json` y `runs/render_<ts>/shots/shot_01..NN.json`
(`frame_start`, `frame_end` en frames **locales** de la toma, más
`global_frame_start`/`global_frame_end` para el corte final).

### Bloque 5c — render de la cola + ensamblado final

```bash
.venv\Scripts\python.exe scripts/render_run_batch.py \
  --run-dir runs/render_<ts> \
  --assemble \
  --bgm assets/audio/Before_The_Morning_Dew.mp3 \
  --output-name <slug>_bgm.mp4
```

- Sin `--assemble` sólo renderiza los `scene_XX.mp4` y reporta OK/SKIP/PENDING/FAIL
  (SKIP = el mp4 ya existe con los frames exactos; `--force` lo rehace).
- Con `--assemble`, si todas las escenas quedan OK/SKIP, llama a
  `assemble_short.py --reuse-run <run_dir> --assets-dir <assets_dir>` (reutiliza
  `master.wav` y el `.ass`, sin volver a invocar edge-tts). Los clips se leen de `--assets-dir`
  (default `<run_dir>/assets_3d`), así un run ensamblado desde `assets_3d_v2` se reproduce con un
  flag sin llamar a mano a `assemble_short.py`.
- `--shots-dir` (default `<run_dir>/shots`) cambia dónde se buscan los `shot_XX.blend`.
- `--only 2,3,4` renderiza un subconjunto. `--blender-exe` fuerza el binario.

### Secuencia mínima E2E (un Short nuevo desde cero)

```bash
.venv\Scripts\python.exe -m pytest -q
.venv\Scripts\python.exe scripts/ingest_channels.py --max-videos 20
.venv\Scripts\python.exe scripts/rank_outliers.py --top 15
.venv\Scripts\python.exe scripts/deconstruct.py --video-id <VIDEO_ID>
.venv\Scripts\python.exe scripts/generate_script.py --pattern-cards runs/deconstruct_<ts>/pattern_cards/<VIDEO_ID>.json --topic "<tema>" --niche <nicho> --angle "<ángulo>" --target-duration 45
.venv\Scripts\python.exe scripts/assemble_short.py --script runs/script_<ts>/scripts/<script_id>.json --export-timing-only
.venv\Scripts\python.exe scripts/build_shotlist.py --timing-manifest runs/render_<ts>/timing_manifest.json --all-shots --template-blend assets/3d/templates/spino_hero_master.blend
.venv\Scripts\python.exe scripts/render_run_batch.py --run-dir runs/render_<ts> --assemble --bgm assets/audio/<track>.mp3 --output-name <slug>.mp4
```

---

## 5. Operación

### Limpiar una corrida fallida

```bash
ls -t runs/ | head -3          # identificar la corrida
rm -rf data/tmp_media/*        # siempre seguro (temporales de medios)
cp data/db/radar.sqlite data/db/radar.sqlite.bak-$(date -u +%Y%m%dT%H%M%SZ)   # antes de tocar SQLite
```

`data/raw/` y las filas de SQLite son histórico: no se borran automáticamente y no se
sobrescriben. `runs/<run_id>` se descarta sólo con aprobación explícita.

### Actualizar yt-dlp (cuando YouTube cambie)

Síntomas: 403, "Sign in to confirm", "Unable to extract", formatos vacíos.

```bash
.venv\Scripts\yt-dlp.exe --version
.venv\Scripts\python.exe -m pip install -U yt-dlp
.venv\Scripts\python.exe -m pip freeze > requirements.txt
.venv\Scripts\python.exe -m pytest -q
git diff requirements.txt
```

Si sigue fallando tras actualizar, detenerse y avisar. No reintentar en bucle.

### Gasto LLM

Tope efectivo = `min(MAX_DAILY_USD, llm_budget.max_daily_usd)` (hoy 1.00 USD). Si el gasto
estimado lo supera o no puede estimarse, los scripts abortan con `ConfigError` (exit 2) antes
de la llamada.

### Fábrica Visual en vivo (telemetría pixel-art)

`ui/factory_ui.html` es una interfaz autocontenida (HTML + CSS + Canvas 2D, sin Node/npm ni
CDNs) que muestra a los 7 agentes (`vigia`, `cirujano`, `escritor`, `critico`, `cabina_audio`,
`forja_3d`, `despacho`) trabajando en sus estaciones, alimentada por `runs/factory_live.jsonl`
vía WebSocket.

```powershell
.venv\Scripts\python.exe scripts/factory_server.py   # opcional: --host 127.0.0.1 --port 8765
# abrir http://127.0.0.1:8765  ->  botón "▶ Simular Corrida" (POST /api/simulate)
```

- `GET /` sirve `ui/factory_ui.html`; `WS /ws` envía `snapshot` inicial + `event`/`reset` incrementales.
- `▶ Simular Corrida` lanza `scripts/simulate_factory_run.py` (sin red/LLM/Blender, ~18 s a 1x).
- `↺ Reset` (`POST /api/reset`) vacía solo `runs/factory_live.jsonl`; nunca borra corridas históricas.
- Click en una estación del plano → último evento del agente + `meta` formateado en el panel lateral.

### Skills y SOUL

`skills/*/SKILL.md` describen el rol de cada bloque para Hermes; `SOUL.md` define el rol del
analista (cita obligatoria, `[DATO]` vs `[HIPÓTESIS]`, prohibido calcular a mano). Ambos son
contratos de comportamiento, no configuración del pipeline.

---

## 6. Estado verificado y limitaciones conocidas

Última verificación (parche de costuras E2E): `master` con los cambios de este parche,
`pytest -q` → `219 passed`.

**Lo que está conectado y probado de punta a punta** (dry-run / SKIP, sin gastar red ni GPU):

- Bloque 1, 2, 3 y 4 responden a `--dry-run` con el plan correcto.
- Los dos storyboards reales de `runs/script_*/scripts/` validan contra
  `schemas/script_storyboard.json` y son aceptados por el Bloque 5 (`--dry-run` sin errores).
- `build_shotlist.py` regenera los 8 shots del run `render_20261223T203328Z` desde su
  `timing_manifest.json`.
- `render_run_batch.py --run-dir runs/render_20261223T203328Z` reporta `SKIP=8` (los 8 clips ya
  tienen los frames exactos).
- Bloque 5 → manifiesto → shotlist comparten el mismo orden y los mismos frames.

**No hay desajuste de esquema entre Bloque 4 y Bloque 5**: ambos validan contra el mismo
`schemas/script_storyboard.json` (`additionalProperties: false` en raíz y en cada escena) y la
rama de escritura del Bloque 4 aborta antes de guardar si algo no cuadra. Lo que sí falta es
esquema para los contratos intermedios (`timing_manifest.json`, `shotlist.json`,
`shots/shot_XX.json`): su forma sólo está garantizada por el código.

**No hay rutas hardcodeadas al Espinosaurio ni al run `render_20261223T203328Z` en el código
versionado** (0 coincidencias sobre `git ls-files`). Las rutas absolutas de la máquina
(`C:/Users/Asjer/OneDrive/Desktop/LABSX/Bee Ral/...`) aparecen sólo en artefactos generados y
en `assets/3d/models/spinosaurus.glb.meta.json`.

Puntos y estado (este parche cierra los de prioridad alta y media):

1. **RESUELTO — `build_shotlist.py` sin `--template-blend`.** Si la plantilla es
   `short_template.blend` (el default) el script imprime un `[WARN]` explícito: es el cascarón
   vacío (8 objetos, niebla y agua) sin el héroe. `spino_hero_master.blend` sigue siendo el máster
   validado (22 objetos, `.glb` importado, jungla y rig).
2. **RESUELTO — `render_run_batch.py --assemble` sin control del directorio de activos.** Nuevos
   flags `--shots-dir` (default `<run_dir>/shots`) y `--assets-dir` (default `<run_dir>/assets_3d`);
   `--assemble` propaga ese `--assets-dir` a `assemble_short.py --reuse-run`, así un run
   ensamblado desde `assets_3d_v2` se reproduce con un flag. La ayuda ya no fija "8 escenas":
   refleja el número real del manifiesto.
3. **ABIERTO — `audio_sfx` es un campo muerto.** El Bloque 4 lo exige por esquema, el Bloque 5 lo
   escribe en el manifiesto y ningún renderer lo consume; `build_shotlist.py` tampoco lo copia a
   `shots/shot_XX.json`. Los SFX descritos por el guionista nunca llegan al audio.
4. **RESUELTO — rutas de `shotlist.json`.** `shotlist.json`, `shots/shot_XX.json` y `shot_01.json`
   escriben rutas relativas POSIX a la raíz del proyecto; mover el repo ya no las invalida. Al
   leer manifiestos previos de Windows se normalizan los separadores.
5. **RESUELTO — separadores nativos en `timing_manifest.json`.** `build_timing_manifest` escribe
   `master_audio_path`/`ass_path` con `.as_posix()`, y `build_shotlist.py` normaliza cualquier
   manifiesto previo con `\` antes de resolverlo.
6. **RESUELTO — `reuse_summary.json` sobrescrito.** Cada ensamblado guarda
   `reuse_summary_<output_stem>.json`; se mantiene además la copia canónica `reuse_summary.json`
   (la del último ensamblado) para no romper consumidores existentes.
7. **ABIERTO — `assets/3d/models/spinosaurus.glb.meta.json`** guarda la ruta absoluta del `.glb`
   (la escribe `inspect_glb.py`). Es informativa, pero queda obsoleta si se mueve el repo.
8. **RESUELTO — `docs/RUNBOOK.md` desfasado.** Eliminada la ruta Linux
   `/home/alex/Escritorio/Laboratorio` y los "(PENDIENTE)" de los bloques 1–4; ahora refleja el
   pipeline real (1→5c, flags nuevos) y usa el venv de Windows.
9. **RESUELTO — fragilidad de `hypothesis_tested.label`.** `generate_script.py` normaliza
   `[HIPOTESIS]`/`[hipotesis]` (con o sin acento) a `[HIPÓTESIS]` antes de validar contra el
   esquema, en vez de abortar con exit 2.

Quedan dos puntos abiertos, ambos de prioridad baja: el campo `audio_sfx` (3) y la ruta absoluta
dentro de `spinosaurus.glb.meta.json` (7). Ninguno afecta al ensamblado E2E.

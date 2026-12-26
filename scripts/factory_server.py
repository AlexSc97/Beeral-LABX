#!/usr/bin/env python3
"""Servidor local de telemetria en tiempo real para la fabrica de shorts (Bee Ral).

Observa ``runs/factory_live.jsonl`` en vivo, sirve la interfaz ``ui/factory_ui.html``,
expone el estado actual y artefactos de imagen por REST, transmite eventos por WebSocket
y permite disparar ``scripts/simulate_factory_run.py`` sin tocar los scripts del pipeline.

Uso:
    .venv\\Scripts\\python.exe scripts/factory_server.py [--host 127.0.0.1] [--port 8765]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import subprocess
import sys
import threading
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

SCRIPT_DIR = Path(__file__).resolve().parent
if str(SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPT_DIR))

from factory_events import AGENTS, LIVE_FILENAME  # noqa: E402

PROJECT_ROOT = SCRIPT_DIR.parent

POLL_INTERVAL_SEC = 0.25
RECENT_EVENTS_LIMIT = 30
RECENT_RUNS_LIMIT = 10
MAX_IMAGES_PER_RUN = 20
ALLOWED_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg"}
MEDIA_TYPES = {
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
}

PLACEHOLDER_HTML = """<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <title>Bee Ral — Factory Telemetry</title>
  <style>
    body { font-family: system-ui, sans-serif; background: #111; color: #eee; padding: 2rem; }
    code { background: #222; padding: 0.15rem 0.4rem; border-radius: 4px; }
  </style>
</head>
<body>
  <h1>Bee Ral — Servidor de Telemetría activo</h1>
  <p>Aún no existe <code>ui/factory_ui.html</code>. Endpoints disponibles:</p>
  <ul>
    <li><code>GET /api/state</code></li>
    <li><code>POST /api/simulate</code></li>
    <li><code>POST /api/reset</code></li>
    <li><code>GET /api/artifact/{run_id}/{filename}</code></li>
    <li><code>WS /ws</code></li>
  </ul>
</body>
</html>
"""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _runs_root() -> Path:
    return Path(PROJECT_ROOT) / "runs"


def _live_path() -> Path:
    return _runs_root() / LIVE_FILENAME


def _ui_path() -> Path:
    return Path(PROJECT_ROOT) / "ui" / "factory_ui.html"


def _simulate_script_path() -> Path:
    return Path(PROJECT_ROOT) / "scripts" / "simulate_factory_run.py"


def _default_agent_state(agent: str) -> dict[str, Any]:
    return {
        "agent": agent,
        "status": "IDLE",
        "stage": None,
        "message": "",
        "progress": None,
        "run_id": None,
        "ts_utc": None,
        "meta": {},
    }


def _apply_event_to_agents(agents: dict[str, dict[str, Any]], event: dict[str, Any]) -> None:
    agent = event.get("agent")
    if agent not in agents:
        return
    agents[agent] = {
        "agent": agent,
        "status": event.get("status") or "IDLE",
        "stage": event.get("stage"),
        "message": event.get("message") or "",
        "progress": event.get("progress"),
        "run_id": event.get("run_id"),
        "ts_utc": event.get("ts_utc"),
        "meta": event.get("meta") if isinstance(event.get("meta"), dict) else {},
    }


def read_live_events(limit: int = RECENT_EVENTS_LIMIT) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]], int, str | None]:
    """Reconstruye estado de los 7 agentes, ultimos ``limit`` eventos, conteo total y ultimo run_id."""
    agents: dict[str, dict[str, Any]] = {a: _default_agent_state(a) for a in AGENTS}
    recent: deque[dict[str, Any]] = deque(maxlen=max(0, limit))
    total = 0
    active_run_id: str | None = None

    live = _live_path()
    if not live.is_file():
        return agents, [], 0, None

    try:
        with live.open("r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                line = raw.strip()
                if not line:
                    continue
                try:
                    ev = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(ev, dict):
                    continue
                total += 1
                recent.append(ev)
                _apply_event_to_agents(agents, ev)
                rid = ev.get("run_id")
                if rid:
                    active_run_id = str(rid)
    except OSError:
        return agents, list(recent), total, active_run_id

    return agents, list(recent), total, active_run_id


def list_recent_runs(limit: int = RECENT_RUNS_LIMIT) -> list[dict[str, Any]]:
    """Lista los ultimos ``limit`` directorios en ``runs/`` con conteo de artefactos e imagenes."""
    runs_root = _runs_root()
    if not runs_root.is_dir():
        return []

    dirs: list[tuple[float, Path]] = []
    try:
        for entry in runs_root.iterdir():
            if not entry.is_dir():
                continue
            try:
                mtime = entry.stat().st_mtime
            except OSError:
                continue
            dirs.append((mtime, entry))
    except OSError:
        return []

    dirs.sort(key=lambda item: item[0], reverse=True)
    result: list[dict[str, Any]] = []
    for mtime, run_dir in dirs[:limit]:
        artifact_count = 0
        images: list[str] = []
        has_contact_sheet = False
        try:
            for item in run_dir.rglob("*"):
                if not item.is_file():
                    continue
                artifact_count += 1
                suffix = item.suffix.lower()
                if suffix in ALLOWED_IMAGE_SUFFIXES:
                    rel = item.relative_to(run_dir).as_posix()
                    if "contact_sheet" in item.name.lower():
                        has_contact_sheet = True
                        images.insert(0, rel)
                    elif len(images) < MAX_IMAGES_PER_RUN:
                        images.append(rel)
        except OSError:
            pass

        result.append({
            "run_id": run_dir.name,
            "mtime_utc": datetime.fromtimestamp(mtime, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "artifact_count": artifact_count,
            "has_contact_sheet": has_contact_sheet,
            "images": images[:MAX_IMAGES_PER_RUN],
        })
    return result


class _SimulationManager:
    """Gestiona una unica instancia en segundo plano de ``simulate_factory_run.py``."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._proc: subprocess.Popen[bytes] | None = None

    def is_running(self) -> bool:
        with self._lock:
            return self._proc is not None and self._proc.poll() is None

    def start(self, speed: float = 1.0) -> tuple[bool, int | None]:
        script = _simulate_script_path()
        if not script.is_file():
            raise FileNotFoundError(f"No existe {script}")
        with self._lock:
            if self._proc is not None and self._proc.poll() is None:
                return False, self._proc.pid
            proc = subprocess.Popen(
                [sys.executable, str(script), "--speed", str(speed)],
                cwd=str(PROJECT_ROOT),
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            self._proc = proc
            return True, proc.pid


def build_state_payload(include_events: bool = False) -> dict[str, Any]:
    agents, recent, total, active_run_id = read_live_events(limit=RECENT_EVENTS_LIMIT)
    payload: dict[str, Any] = {
        "updated_at_utc": _utc_now_iso(),
        "active_run_id": active_run_id,
        "total_events": total,
        "simulation_running": sim_manager.is_running(),
        "agents": agents,
        "recent_runs": list_recent_runs(limit=RECENT_RUNS_LIMIT),
    }
    if include_events:
        payload["events"] = recent
    return payload


class _ConnectionHub:
    """Pool de clientes WebSocket conectados y broadcast fail-safe."""

    def __init__(self) -> None:
        self._clients: set[WebSocket] = set()
        self._lock = asyncio.Lock()

    async def connect(self, ws: WebSocket) -> None:
        await ws.accept()
        async with self._lock:
            self._clients.add(ws)

    async def disconnect(self, ws: WebSocket) -> None:
        async with self._lock:
            self._clients.discard(ws)

    async def has_clients(self) -> bool:
        async with self._lock:
            return bool(self._clients)

    async def broadcast(self, message: dict[str, Any]) -> None:
        async with self._lock:
            clients = list(self._clients)
        if not clients:
            return
        dead: list[WebSocket] = []
        for ws in clients:
            try:
                await ws.send_json(message)
            except Exception:
                dead.append(ws)
        if dead:
            async with self._lock:
                for ws in dead:
                    self._clients.discard(ws)


sim_manager = _SimulationManager()
hub = _ConnectionHub()


class _LiveTailer:
    """Sigue ``runs/factory_live.jsonl`` leyendo solo lineas nuevas completas."""

    def __init__(self) -> None:
        self._path: Path | None = None
        self._offset: int = 0

    def reset_to_current(self) -> None:
        live = _live_path()
        self._path = live
        try:
            self._offset = live.stat().st_size if live.is_file() else 0
        except OSError:
            self._offset = 0

    def poll(self) -> tuple[bool, list[dict[str, Any]]]:
        """Devuelve ``(truncated_or_reset, nuevos_eventos)``."""
        live = _live_path()
        if self._path != live:
            self._path = live
            self._offset = 0

        if not live.is_file():
            if self._offset > 0:
                self._offset = 0
                return True, []
            return False, []

        try:
            size = live.stat().st_size
        except OSError:
            return False, []

        truncated = False
        if size < self._offset:
            self._offset = 0
            truncated = True
        elif size == self._offset:
            return False, []

        events: list[dict[str, Any]] = []
        try:
            with live.open("rb") as fh:
                fh.seek(self._offset)
                chunk = fh.read()
        except OSError:
            return truncated, []

        last_nl = chunk.rfind(b"\n")
        if last_nl == -1:
            return truncated, []

        complete = chunk[: last_nl + 1]
        self._offset += len(complete)

        for raw in complete.decode("utf-8", errors="replace").splitlines():
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(ev, dict):
                events.append(ev)

        return truncated, events


tailer = _LiveTailer()


async def _watch_live_feed() -> None:
    tailer.reset_to_current()
    while True:
        await asyncio.sleep(POLL_INTERVAL_SEC)
        truncated, new_events = tailer.poll()
        if not await hub.has_clients():
            continue
        if truncated:
            await hub.broadcast({
                "type": "reset",
                "state": build_state_payload(include_events=False),
            })
        for ev in new_events:
            await hub.broadcast({
                "type": "event",
                "event": ev,
            })


@asynccontextmanager
async def _lifespan(_app: FastAPI):
    task = asyncio.create_task(_watch_live_feed())
    try:
        yield
    finally:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


app = FastAPI(title="Bee Ral Factory Telemetry", lifespan=_lifespan)


def _has_unsafe_segment(raw: str) -> bool:
    """Detecta caracteres o segmentos de path-traversal (incluyendo URL-encoded)."""
    if not raw or "\x00" in raw:
        return True
    decoded = unquote(unquote(raw))
    if "\x00" in decoded or "\\" in decoded or ":" in decoded:
        return True
    if decoded.startswith("/"):
        return True
    for part in decoded.split("/"):
        if part in ("", ".", ".."):
            return True
    return False


def _resolve_artifact_path(run_id: str, filename: str) -> Path:
    """Valida y resuelve de forma segura una imagen dentro de ``runs/<run_id>/``."""
    if _has_unsafe_segment(run_id) or "/" in unquote(unquote(run_id)):
        raise HTTPException(status_code=400, detail="run_id invalido")
    if _has_unsafe_segment(filename):
        raise HTTPException(status_code=400, detail="filename invalido")

    clean_run_id = unquote(run_id)
    clean_filename = unquote(filename)

    suffix = Path(clean_filename).suffix.lower()
    if suffix not in ALLOWED_IMAGE_SUFFIXES:
        raise HTTPException(status_code=400, detail="solo se permiten imagenes .png/.jpg/.jpeg")

    runs_root = _runs_root().resolve()
    run_dir = (runs_root / clean_run_id).resolve()
    if not run_dir.is_relative_to(runs_root) or run_dir == runs_root:
        raise HTTPException(status_code=400, detail="ruta fuera de runs/")
    if not run_dir.is_dir():
        raise HTTPException(status_code=404, detail="run_id no encontrado")

    candidate = (run_dir / clean_filename).resolve()
    if not candidate.is_relative_to(run_dir):
        raise HTTPException(status_code=400, detail="path traversal detectado")

    if candidate.is_file():
        return candidate

    # Fallback seguro: si solo se paso un nombre de archivo simple (ej. v2_contact_sheet.png),
    # buscar dentro de subcarpetas de este run_id verificando contencion.
    if "/" not in clean_filename and not any(ch in clean_filename for ch in "*?[]"):
        for match in sorted(run_dir.rglob(clean_filename)):
            if not match.is_file() or match.name != clean_filename:
                continue
            resolved = match.resolve()
            if resolved.is_relative_to(run_dir) and resolved.suffix.lower() in ALLOWED_IMAGE_SUFFIXES:
                return resolved

    raise HTTPException(status_code=404, detail="artefacto no encontrado")


@app.get("/", response_class=HTMLResponse)
def index():
    ui_file = _ui_path()
    if ui_file.is_file():
        return FileResponse(ui_file, media_type="text/html; charset=utf-8")
    return HTMLResponse(content=PLACEHOLDER_HTML)


@app.get("/api/state")
def get_state():
    return build_state_payload(include_events=False)


@app.post("/api/simulate")
def start_simulation(speed: float = Query(default=1.0, gt=0.0, le=50.0)):
    try:
        started, pid = sim_manager.start(speed=speed)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if not started:
        return JSONResponse(
            status_code=409,
            content={
                "status": "already_running",
                "pid": pid,
                "message": "ya hay una simulacion en ejecucion",
            },
        )
    return {
        "status": "started",
        "pid": pid,
        "speed": speed,
    }


@app.post("/api/reset")
async def reset_live_feed():
    live = _live_path()
    live.parent.mkdir(parents=True, exist_ok=True)
    # Solo se vacia el feed en vivo; NUNCA se eliminan directorios historicos en runs/.
    live.write_text("", encoding="utf-8")
    tailer.reset_to_current()
    state = build_state_payload(include_events=False)
    await hub.broadcast({"type": "reset", "state": state})
    return {"status": "reset", "state": state}


@app.get("/api/artifact/{run_id}/{filename:path}")
def get_artifact(run_id: str, filename: str):
    target = _resolve_artifact_path(run_id, filename)
    media_type = MEDIA_TYPES.get(target.suffix.lower(), "application/octet-stream")
    return FileResponse(target, media_type=media_type)


@app.websocket("/ws")
async def websocket_endpoint(ws: WebSocket):
    await hub.connect(ws)
    try:
        snapshot = build_state_payload(include_events=True)
        await ws.send_json({
            "type": "snapshot",
            "state": {k: v for k, v in snapshot.items() if k != "events"},
            "events": snapshot["events"],
        })
        while True:
            msg = await ws.receive_text()
            if msg.strip().lower() == "ping":
                await ws.send_json({"type": "pong"})
    except WebSocketDisconnect:
        pass
    finally:
        await hub.disconnect(ws)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Servidor local FastAPI + WebSocket para telemetria Bee Ral.")
    p.add_argument("--host", default="127.0.0.1", help="host de escucha (default 127.0.0.1)")
    p.add_argument("--port", type=int, default=8765, help="puerto de escucha (default 8765)")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    import uvicorn

    args = parse_args(argv)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Tests de scripts/render_run_batch.py — flags --shots-dir/--assets-dir y ayuda dinamica."""
import json
import subprocess

import pytest

import render_run_batch as rrb


def make_run(tmp_path, frames=30, total=1):
    run_dir = tmp_path / "runs" / "render_X"
    run_dir.mkdir(parents=True)
    scenes = [{"scene_index": i, "frames": frames, "duration_sec": 1.0}
              for i in range(1, total + 1)]
    manifest = {"script_id": "s1", "fps": 30, "total_duration_sec": float(total),
                "scenes": scenes}
    (run_dir / "timing_manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return run_dir


def test_parse_args_flags_shots_y_assets():
    a = rrb.parse_args(["--run-dir", "runs/render_X"])
    assert a.shots_dir is None and a.assets_dir is None
    b = rrb.parse_args(["--run-dir", "runs/render_X", "--shots-dir", "s", "--assets-dir", "a"])
    assert b.shots_dir == "s" and b.assets_dir == "a"


def test_ayuda_assemble_no_fija_8_escenas(capsys):
    with pytest.raises(SystemExit):
        rrb.parse_args(["--help"])
    help_text = capsys.readouterr().out
    assert "las 8 escenas" not in help_text
    assert "TODAS las escenas" in help_text


def test_find_blend_busca_en_shots_dir_custom(tmp_path):
    run_dir = tmp_path / "runs" / "render_X"
    run_dir.mkdir(parents=True)
    shots_dir = tmp_path / "mis_shots"
    shots_dir.mkdir()
    (shots_dir / "shot_02.blend").write_bytes(b"BLEND")
    assert rrb._find_blend(run_dir, 2, shots_dir) == shots_dir / "shot_02.blend"
    assert rrb._find_blend(run_dir, 2) is None


def test_run_assemble_pasa_assets_dir_custom(monkeypatch, tmp_path):
    captured = {}

    def fake_run(cmd, *a, **k):
        captured["cmd"] = [str(c) for c in cmd]
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(rrb.subprocess, "run", fake_run)
    run_dir = tmp_path / "runs" / "render_X"
    run_dir.mkdir(parents=True)
    custom = tmp_path / "assets_3d_v2"
    args = rrb.parse_args(["--run-dir", str(run_dir), "--assemble"])
    assert rrb._run_assemble(run_dir, None, args, custom) == 0
    cmd = captured["cmd"]
    assert cmd[cmd.index("--reuse-run") + 1] == str(run_dir)
    assert cmd[cmd.index("--assets-dir") + 1] == str(custom)


def test_run_assemble_assets_dir_por_defecto(monkeypatch, tmp_path):
    captured = {}

    def fake_run(cmd, *a, **k):
        captured["cmd"] = [str(c) for c in cmd]
        return subprocess.CompletedProcess(cmd, 0)

    monkeypatch.setattr(rrb.subprocess, "run", fake_run)
    run_dir = tmp_path / "runs" / "render_X"
    run_dir.mkdir(parents=True)
    args = rrb.parse_args(["--run-dir", str(run_dir), "--assemble"])
    assert rrb._run_assemble(run_dir, None, args) == 0
    assert captured["cmd"][captured["cmd"].index("--assets-dir") + 1] == str(run_dir / "assets_3d")


def test_run_batch_usa_assets_dir_custom(monkeypatch, tmp_path, capsys):
    run_dir = make_run(tmp_path, frames=30, total=1)
    custom = tmp_path / "custom_assets"
    custom.mkdir()
    (custom / "scene_01.mp4").write_bytes(b"x")
    monkeypatch.setattr(rrb, "_quiet_probe_frames", lambda p: 30)
    args = rrb.parse_args(["--run-dir", str(run_dir), "--assets-dir", str(custom)])
    assert rrb.run_batch(args) == 0
    out = capsys.readouterr().out
    assert f"assets_dir={custom.resolve()}" in out
    assert "[SKIP] escena 01" in out


def test_run_batch_assets_dir_por_defecto(monkeypatch, tmp_path, capsys):
    run_dir = make_run(tmp_path, frames=30, total=1)
    monkeypatch.setattr(rrb, "_quiet_probe_frames", lambda p: 30)
    args = rrb.parse_args(["--run-dir", str(run_dir)])
    assert rrb.run_batch(args) == 0
    out = capsys.readouterr().out
    assert f"assets_dir={run_dir / 'assets_3d'}" in out


def test_run_batch_busca_blend_en_shots_dir_custom(monkeypatch, tmp_path, capsys):
    run_dir = make_run(tmp_path, frames=30, total=1)
    shots_dir = tmp_path / "mis_shots"
    shots_dir.mkdir()
    (shots_dir / "shot_01.blend").write_bytes(b"BLEND")
    monkeypatch.setattr(rrb, "_quiet_probe_frames", lambda p: None)  # sin mp4 -> no SKIP
    called = {}

    def fake_render(assets_dir, idx, frames, blend, blender_exe):
        called["blend"] = blend
        return rrb.STATUS_OK, 0.1, frames, "ok"

    monkeypatch.setattr(rrb, "_render_scene", fake_render)
    args = rrb.parse_args(["--run-dir", str(run_dir), "--shots-dir", str(shots_dir)])
    assert rrb.run_batch(args) == 0
    assert called["blend"] == shots_dir / "shot_01.blend"

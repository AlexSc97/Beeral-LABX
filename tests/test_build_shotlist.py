"""Tests de scripts/build_shotlist.py — rutas relativas POSIX y aviso del cascaron vacio."""
import json
from pathlib import Path

import pytest

import build_shotlist as bs


def make_manifest(run_dir, *, master_audio_path="runs/render_X/output/master.wav"):
    manifest = {
        "script_id": "s1",
        "fps": 30,
        "total_duration_sec": 4.0,
        "total_frames": 120,
        "master_audio_path": master_audio_path,
        "ass_path": "runs/render_X/output/s1.ass",
        "scenes": [
            {"scene_index": 1, "frames": 60, "duration_sec": 2.0,
             "start_sec": 0.0, "end_sec": 2.0, "voiceover_text": "hola mundo",
             "on_screen_text": "H", "visual_prompt": "v", "audio_sfx": "",
             "camera_or_transition": "corte",
             "word_timings": [{"word": "hola", "start_sec": 0.0, "end_sec": 0.5}]},
            {"scene_index": 2, "frames": 60, "duration_sec": 2.0,
             "start_sec": 2.0, "end_sec": 4.0, "voiceover_text": "adios mundo",
             "on_screen_text": "", "visual_prompt": "v2", "audio_sfx": "",
             "camera_or_transition": "fade", "word_timings": []},
        ],
    }
    p = run_dir / "timing_manifest.json"
    p.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return p


@pytest.fixture
def project(tmp_path, monkeypatch):
    """Raiz de proyecto aislada: _rel/_norm resuelven contra PROJECT_ROOT."""
    monkeypatch.setattr(bs, "PROJECT_ROOT", tmp_path)
    return tmp_path


def make_run(project, *, master_audio_path="runs/render_X/output/master.wav"):
    run_dir = project / "runs" / "render_X"
    run_dir.mkdir(parents=True, exist_ok=True)
    return run_dir, make_manifest(run_dir, master_audio_path=master_audio_path)


def make_template(project, name):
    tpl = project / "assets" / "3d" / "templates" / name
    tpl.parent.mkdir(parents=True, exist_ok=True)
    tpl.write_bytes(b"BLEND")
    return tpl


def build(project, tm, template, all_shots=True):
    return bs.build(tm, template, project / "assets" / "3d" / "models",
                    project / "assets" / "3d" / "references",
                    tm.parent, all_shots=all_shots)


def test_is_shell_template():
    assert bs.is_shell_template(Path("a/b/short_template.blend")) is True
    assert bs.is_shell_template(Path("a/b/spino_hero_master.blend")) is False


def test_warn_cuando_template_es_el_cascaron(project, capsys):
    run_dir, tm = make_run(project)
    shell = make_template(project, "short_template.blend")
    bs.build(tm, shell, project / "assets/3d/models", project / "assets/3d/references",
             run_dir, all_shots=True)
    err = capsys.readouterr().err
    assert "[WARN]" in err
    assert "short_template.blend" in err
    assert "SIN el modelo/personaje" in err


def test_sin_warn_con_el_master(project, capsys):
    run_dir, tm = make_run(project)
    master = make_template(project, "spino_hero_master.blend")
    bs.build(tm, master, project / "assets/3d/models", project / "assets/3d/references",
             run_dir, all_shots=True)
    assert "[WARN]" not in capsys.readouterr().err


def test_shotlist_usa_rutas_relativas_posix(project):
    run_dir, tm = make_run(project)
    master = make_template(project, "spino_hero_master.blend")
    build(project, tm, master)

    shotlist = json.loads((run_dir / "shotlist.json").read_text(encoding="utf-8"))
    assert shotlist["timing_manifest"] == "runs/render_X/timing_manifest.json"
    assert shotlist["template_blend"] == "assets/3d/templates/spino_hero_master.blend"
    assert shotlist["master_audio"] == "runs/render_X/output/master.wav"
    for key in ("timing_manifest", "template_blend", "master_audio"):
        assert "\\" not in shotlist[key]
        assert not Path(shotlist[key]).is_absolute()


def test_shots_json_usa_rutas_relativas_posix(project):
    run_dir, tm = make_run(project)
    master = make_template(project, "spino_hero_master.blend")
    build(project, tm, master)

    shot1 = json.loads((run_dir / "shots" / "shot_01.json").read_text(encoding="utf-8"))
    assert shot1["template_blend"] == "assets/3d/templates/spino_hero_master.blend"
    assert shot1["output_blend"] == "runs/render_X/shots/shot_01.blend"
    assert shot1["preview_png"] == "runs/render_X/shots/shot_01.png"
    assert shot1["output_mp4"] == "runs/render_X/assets_3d/scene_01.mp4"
    assert "\\" not in shot1["output_mp4"]
    assert not Path(shot1["output_mp4"]).is_absolute()


def test_shot_01_sin_all_shots_tambien_es_relativo(project):
    run_dir, tm = make_run(project)
    master = make_template(project, "spino_hero_master.blend")
    build(project, tm, master, all_shots=False)

    shot1 = json.loads((run_dir / "shot_01.json").read_text(encoding="utf-8"))
    assert shot1["output_blend"] == "runs/render_X/shot_01.blend"
    assert shot1["preview_png"] == "runs/render_X/shot_01.png"
    assert "\\" not in shot1["output_blend"]


def test_lee_manifest_previo_con_separadores_windows(project):
    """Compatibilidad: un manifiesto viejo con `runs\\...\\master.wav` se normaliza a POSIX."""
    run_dir, tm = make_run(project, master_audio_path="runs\\render_X\\output\\master.wav")
    master = make_template(project, "spino_hero_master.blend")
    build(project, tm, master)

    shotlist = json.loads((run_dir / "shotlist.json").read_text(encoding="utf-8"))
    assert shotlist["master_audio"] == "runs/render_X/output/master.wav"
    assert "\\" not in shotlist["master_audio"]

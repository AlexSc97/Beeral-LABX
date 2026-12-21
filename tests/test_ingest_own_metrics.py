"""Tests de scripts/ingest_own_metrics.py. Cero red, SQLite en tmp_path."""
import csv
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

import db
import ingest_own_metrics as io

T0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)

FIELDS = ["schema_version", "captured_at", "source", "own_video_id", "platform", "published_at",
          "niche_tag", "hook_variant", "hypothesis_tested", "views_24h", "views_72h",
          "viewed_vs_swiped_pct", "apv_pct", "avg_view_duration_sec", "verdict", "duration_sec",
          "reference_video_ids"]


def iso(dt):
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def rec(own_video_id="v1", **over):
    r = {
        "schema_version": "1.0",
        "captured_at": iso(T0),
        "source": "manual/1.0",
        "own_video_id": own_video_id,
        "platform": "youtube",
        "published_at": iso(T0 - timedelta(hours=24)),
        "niche_tag": "fitness",
        "hook_variant": "pregunta",
        "hypothesis_tested": "hip A",
        "views_24h": 1000,
        "views_72h": 2000,
        "viewed_vs_swiped_pct": 60.0,
        "apv_pct": 80.0,
        "avg_view_duration_sec": 25.0,
        "verdict": "confirmada",
        "duration_sec": 30.0,
        "reference_video_ids": ["ref1"],
    }
    r.update(over)
    return r


def write_csv(tmp_path, records, name="m.csv"):
    p = tmp_path / name
    with p.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=FIELDS)
        w.writeheader()
        for r in records:
            row = {}
            for k in FIELDS:
                v = r.get(k)
                if k == "reference_video_ids":
                    v = ";".join(v or [])
                elif v is None:
                    v = ""
                row[k] = v
            w.writerow(row)
    return str(p)


def write_json(tmp_path, records, name="m.json"):
    p = tmp_path / name
    p.write_text(json.dumps(records, ensure_ascii=False), encoding="utf-8")
    return str(p)


def db_args(path, db_name="radar.sqlite"):
    return ["--input", path, "--db", str(Path(path).parent / db_name)]


def last_audit(tmp_path):
    return sorted((tmp_path / "runs").iterdir())[-1] / "audit.json"


def count_rows(tmp_path, db_name="radar.sqlite"):
    conn = db.connect(tmp_path / db_name)
    db.init_db(conn)
    n = conn.execute("SELECT COUNT(*) FROM own_video_metrics").fetchone()[0]
    conn.close()
    return n


# 1) ingesta desde CSV y desde JSON ------------------------------------------------------------
def test_ingesta_csv(tmp_path):
    p = write_csv(tmp_path, [rec("v1")])
    assert io.run(io.parse_args(db_args(p, "a.sqlite")), root=tmp_path) == 0
    assert count_rows(tmp_path, "a.sqlite") == 1


def test_ingesta_json(tmp_path):
    p = write_json(tmp_path, [rec("v1"), rec("v2")])
    assert io.run(io.parse_args(db_args(p, "b.sqlite")), root=tmp_path) == 0
    assert count_rows(tmp_path, "b.sqlite") == 2


# 2) metricas en null y verdict pendiente pasa --------------------------------------------------
def test_null_metrics_pendiente_pasa(tmp_path):
    p = write_json(tmp_path, [rec("v1", views_24h=None, views_72h=None,
                                  viewed_vs_swiped_pct=None, apv_pct=None,
                                  avg_view_duration_sec=None, verdict="pendiente",
                                  reference_video_ids=[])])
    assert io.run(io.parse_args(db_args(p, "c.sqlite")), root=tmp_path) == 0
    assert count_rows(tmp_path, "c.sqlite") == 1


# 3) atomicidad: 1 registro malo en lote de 3 deja 0 filas --------------------------------------
def test_atomicidad_un_malo_cero_filas(tmp_path):
    bad = rec("vbad", verdict="inventado")  # verdict fuera del enum
    p = write_json(tmp_path, [rec("v1"), bad, rec("v2")])
    assert io.run(io.parse_args(db_args(p, "d.sqlite")), root=tmp_path) == 2
    assert count_rows(tmp_path, "d.sqlite") == 0


# 4) idempotencia en doble corrida --------------------------------------------------------------
def test_idempotencia_doble_corrida(tmp_path):
    p = write_json(tmp_path, [rec("v1")])
    assert io.run(io.parse_args(db_args(p, "e.sqlite")), root=tmp_path) == 0
    assert io.run(io.parse_args(db_args(p, "e.sqlite")), root=tmp_path) == 0
    assert count_rows(tmp_path, "e.sqlite") == 1


# 5) audit.json: sample_sufficient False con 2 videos, True con 3 --------------------------------
def test_audit_sample_sufficient(tmp_path):
    p = write_json(tmp_path, [rec(f"v{i}", niche_tag="fitness", hook_variant="pregunta") for i in range(2)])
    assert io.run(io.parse_args(db_args(p, "f.sqlite")), root=tmp_path) == 0
    audit = json.loads(last_audit(tmp_path).read_text(encoding="utf-8"))
    agg = next(a for a in audit["aggregates"] if a["hook_variant"] == "pregunta")
    assert agg["video_count"] == 2 and agg["sample_sufficient"] is False

    p2 = write_json(tmp_path, [rec("v3", niche_tag="fitness", hook_variant="pregunta")], name="m2.json")
    assert io.run(io.parse_args(db_args(p2, "f.sqlite")), root=tmp_path) == 0
    audit2 = json.loads(last_audit(tmp_path).read_text(encoding="utf-8"))
    agg2 = next(a for a in audit2["aggregates"] if a["hook_variant"] == "pregunta")
    assert agg2["video_count"] == 3 and agg2["sample_sufficient"] is True


# extra: parseo de reference_video_ids (separado por ; y por JSON array) -------------------------
def test_parse_ref_ids():
    assert io.parse_ref_ids("") == []
    assert io.parse_ref_ids("a;b;c") == ["a", "b", "c"]
    assert io.parse_ref_ids('["a", "b"]') == ["a", "b"]
    assert io.parse_ref_ids(" solo ") == ["solo"]


# --- parches de auditoria del bloque 4 ---------------------------------------------------------

def test_json_malformado_devuelve_2(tmp_path):
    p = tmp_path / "bad.json"
    p.write_text("{esto no es json", encoding="utf-8")
    assert io.main(["--input", str(p), "--db", str(tmp_path / "g.sqlite")]) == 2


def test_parse_ref_ids_malformado():
    with pytest.raises(io.ParseError):
        io.parse_ref_ids("[malformado")

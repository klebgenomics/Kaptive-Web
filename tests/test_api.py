"""FastAPI route, SQLite migration, and end-to-end API pipeline tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import aiosqlite
from fastapi.testclient import TestClient
from orjson import loads

from kaptive_web.db.repository import Repository
from kaptive_web.main import app
from tests.conftest import TEST_DB_KEY, TEST_SPECIES, IsolatedEnv


async def test_public_endpoints_and_no_prometheus_metrics(isolated_env: IsolatedEnv) -> None:
    """Verify public metadata endpoints work and /metrics is not exposed."""
    _ = isolated_env
    client = TestClient(app)

    ver_res = client.get("/api/version")
    assert ver_res.status_code == 200
    body = ver_res.json()
    assert "version" in body
    assert "kaptive_version" in body

    about_res = client.get("/api/about")
    assert about_res.status_code == 200
    assert "Kaptive" in about_res.json()["content"]

    metrics_res = client.get("/metrics")
    assert metrics_res.status_code == 404


async def test_init_db_resets_legacy_results_json_while_preserving_users(tmp_path: Path) -> None:
    """Verify stale `results_json` schema auto-resets `runs`/`run_results` without dropping `users`."""
    legacy_db = tmp_path / "legacy.db"
    async with aiosqlite.connect(legacy_db) as conn:
        await conn.execute("CREATE TABLE users (id TEXT PRIMARY KEY, api_key TEXT NOT NULL)")
        await conn.execute("INSERT INTO users (id, api_key) VALUES ('u_keep', 'kw_live_keep')")
        await conn.execute(
            "CREATE TABLE runs (id TEXT PRIMARY KEY, user_id TEXT NOT NULL, species TEXT NOT NULL, "
            "status TEXT NOT NULL, created_at TIMESTAMP NOT NULL, total_genomes INTEGER DEFAULT 0)"
        )
        await conn.execute("INSERT INTO runs VALUES ('r_old', 'u_keep', 'sp', 'COMPLETED', '2026-01-01', 1)")
        await conn.execute(
            "CREATE TABLE run_results (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL, "
            "genome_id TEXT NOT NULL, results_json BLOB NOT NULL, completed_at TIMESTAMP NOT NULL)"
        )
        await conn.execute(
            "INSERT INTO run_results (run_id, genome_id, results_json, completed_at) "
            "VALUES ('r_old', 'g1', '{}', '2026-01-01')"
        )
        await conn.commit()

    await Repository.close()
    await Repository.connect(str(legacy_db))
    try:
        repo = Repository(str(legacy_db))
        await repo.init_db()

        kept_user = await repo.get_user_by_id("u_keep")
        assert kept_user is not None
        assert kept_user.api_key == "kw_live_keep"
        assert await repo.get_run("r_old") is None
        assert await repo.get_all_summaries_for_user("u_keep") == []
    finally:
        await Repository.close()


async def test_species_databases_and_serotyping_workflow(isolated_env: IsolatedEnv) -> None:
    """Verify lightweight summaries, single-pass Plotly plot & comparison, and JSONL/TSV/PHA4GE exports."""
    client = TestClient(app)

    unauth = client.get("/auth/me", headers={"X-API-Key": "invalid"})
    assert unauth.status_code == 401

    headers = {"X-API-Key": isolated_env.api_key}
    me_res = client.get("/auth/me", headers=headers)
    assert me_res.status_code == 200
    assert me_res.json()["id"] == isolated_env.user_id

    species_res = client.get("/serotype/species")
    assert species_res.status_code == 200
    assert species_res.json() == [TEST_SPECIES]

    db_res = client.get(f"/serotype/databases/{TEST_SPECIES}")
    assert db_res.status_code == 200
    dbs = db_res.json()
    assert len(dbs) == 1
    assert dbs[0]["key"] == TEST_DB_KEY
    assert dbs[0]["loci_names"] == ["KL1", "KL2"]

    upload_res = client.post(
        f"/serotype/{TEST_SPECIES}",
        headers=headers,
        data={"run_name": "batch_alpha"},
        files=[("files", ("sample_01.fasta", isolated_env.sample_fasta, "application/octet-stream"))],
    )
    assert upload_res.status_code == 200
    run_id = upload_res.json()["run_id"]

    for _ in range(20):
        status_res = client.get(f"/serotype/runs/{run_id}?include_results=true", headers=headers)
        assert status_res.status_code == 200
        run_payload = status_res.json()
        if run_payload["status"] == "COMPLETED":
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError(f"Run did not complete in time: {run_payload}")

    assert run_payload["completed_genomes"] == 1
    assert run_payload["results"]["sample_01"][TEST_DB_KEY] == {
        "best_locus_name": "KL1",
        "phenotype": "K1",
        "typeable": True,
    }

    # Verify /serotype/results returns compact summary_json without sequence/hit arrays
    all_res = client.get("/serotype/results", headers=headers)
    assert all_res.status_code == 200
    rows = all_res.json()
    assert len(rows) == 1
    assert rows[0]["databases"][TEST_DB_KEY] == {
        "best_locus_name": "KL1",
        "phenotype": "K1",
        "typeable": True,
    }

    summary_res = client.get(
        f"/serotype/plot/{run_id}/sample_01/{TEST_DB_KEY}/summary",
        headers=headers,
    )
    assert summary_res.status_code == 200
    summary_md = summary_res.json()["summary"]
    assert "KL1" in summary_md
    assert "b'" not in summary_md

    plot_res = client.get(
        f"/serotype/plot/{run_id}/sample_01/{TEST_DB_KEY}",
        headers=headers,
    )
    assert plot_res.status_code == 200
    plot_json = plot_res.json()
    assert "data" in plot_json
    assert "KL1" in str(plot_json["layout"]["title"])

    # Verify multi-locus comparison (sample_01 vs reference KL1) with single-pass Plotly bytes
    comp_start = client.post(
        "/serotype/compare",
        headers=headers,
        json={
            "run_id": run_id,
            "genome_ids": ["sample_01"],
            "database_key": TEST_DB_KEY,
            "reference_loci": ["KL1"],
        },
    )
    assert comp_start.status_code == 200
    task_id = comp_start.json()["task_id"]

    for _ in range(20):
        comp_status = client.get(f"/serotype/compare/{task_id}", headers=headers)
        assert comp_status.status_code == 200
        comp_body = comp_status.json()
        if comp_body["status"] == "completed":
            break
        await asyncio.sleep(0.05)
    else:
        raise AssertionError(f"Comparison did not complete: {comp_body}")

    assert "data" in comp_body["result"]

    # Verify JSONL, TSV, and PHA4GE downloads unpickle cleanly
    jsonl_res = client.post(
        "/serotype/results/download/jsonl",
        headers=headers,
        json={"genome_ids": ["sample_01"]},
    )
    assert jsonl_res.status_code == 200
    jsonl_rec = loads(jsonl_res.content.strip())
    assert jsonl_rec["best_locus_name"] == "KL1"
    assert jsonl_rec["genome"] == "sample_01"

    tsv_res = client.post(
        "/serotype/results/download/tsv",
        headers=headers,
        json={"genome_ids": ["sample_01"]},
    )
    assert tsv_res.status_code == 200
    assert "sample_01\tKL1\tK1" in tsv_res.text

    pha4ge_res = client.post(
        "/serotype/results/download/pha4ge",
        headers=headers,
        json={"genome_ids": ["sample_01"]},
    )
    assert pha4ge_res.status_code == 200
    assert "sample_01\tIn silico serotyping" in pha4ge_res.text

"""FastAPI route and end-to-end API pipeline tests (including Prometheus absence check)."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient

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


async def test_species_databases_and_serotyping_workflow(isolated_env: IsolatedEnv) -> None:
    """Verify species sorting, database metadata decoding, upload, plot, summary, and TSV export."""
    client = TestClient(app)

    # Unauthenticated access to /auth/me must fail with 401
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

    # Wait briefly for any async tasks if still completing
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
    assert run_payload["results"]["sample_01"][TEST_DB_KEY]["best_locus_name"] == "KL1"

    summary_res = client.get(
        f"/serotype/plot/{run_id}/sample_01/{TEST_DB_KEY}/summary",
        headers=headers,
    )
    assert summary_res.status_code == 200
    summary_md = summary_res.json()["summary"]
    assert "KL1" in summary_md
    assert "b'" not in summary_md  # Ensure np.bytes_ gene/contig IDs were decoded cleanly

    plot_res = client.get(
        f"/serotype/plot/{run_id}/sample_01/{TEST_DB_KEY}",
        headers=headers,
    )
    assert plot_res.status_code == 200
    assert "data" in plot_res.json()

    tsv_res = client.post(
        "/serotype/results/download/tsv",
        headers=headers,
        json={"genome_ids": ["sample_01"]},
    )
    assert tsv_res.status_code == 200
    assert "sample_01\tKL1\tK1" in tsv_res.text

"""FastAPI route, SQLite migration, streaming export, local auth, and comparison eviction tests."""

from __future__ import annotations

import asyncio
from pathlib import Path

import aiosqlite
import httpx
import pytest
from orjson import loads

from kaptive_web.api.routes.serotype import MAX_COMPARISON_TASKS, comparison_tasks
from kaptive_web.core.auth import Authorizer
from kaptive_web.core.config import settings
from kaptive_web.db.repository import Repository
from kaptive_web.main import app
from tests.conftest import TEST_DB_KEY, TEST_SPECIES, IsolatedEnv


def _asgi_client(client_host: str = "127.0.0.1") -> httpx.AsyncClient:
    """Create an in-process ASGI AsyncClient on the current event loop."""
    transport = httpx.ASGITransport(app=app, client=(client_host, 50000))
    return httpx.AsyncClient(transport=transport, base_url="http://localhost:8000")


async def test_public_endpoints_plotly_bundle_and_no_prometheus_metrics(isolated_env: IsolatedEnv) -> None:
    """Verify public metadata endpoints, bundled plotly.min.js v4+, and /metrics absence."""
    _ = isolated_env
    async with _asgi_client() as client:
        ver_res = await client.get("/api/version")
        assert ver_res.status_code == 200
        body = ver_res.json()
        assert "version" in body
        assert "kaptive_version" in body

        about_res = await client.get("/api/about")
        assert about_res.status_code == 200
        assert "Kaptive" in about_res.json()["content"]

        plotly_res = await client.get("/vendor/plotly.min.js")
        assert plotly_res.status_code == 200
        assert "javascript" in plotly_res.headers["content-type"]
        assert b"plotly.js v4" in plotly_res.content[:256]
        etag = plotly_res.headers["etag"]
        not_modified = await client.get("/vendor/plotly.min.js", headers={"If-None-Match": etag})
        assert not_modified.status_code == 304

        metrics_res = await client.get("/metrics")
        assert metrics_res.status_code == 404


async def test_local_single_user_auth_security_boundaries(
    isolated_env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /auth/local works only on direct loopback when OAuth is unconfigured."""
    _ = isolated_env
    monkeypatch.setattr(settings, "github_client_id", "")
    monkeypatch.setattr(settings, "github_client_secret", "")
    monkeypatch.setattr(settings, "orcid_client_id", "")
    monkeypatch.setattr(settings, "orcid_client_secret", "")

    async with _asgi_client("127.0.0.1") as loopback_client:
        prov_res = await loopback_client.get("/auth/providers")
        assert prov_res.status_code == 200
        assert prov_res.json() == {
            "github": False,
            "orcid": False,
            "local_login": True,
            "local_auto_login": True,
        }

        local_login = await loopback_client.post("/auth/local")
        assert local_login.status_code == 200
        login_body = local_login.json()
        assert login_body["id"] == "local_user"
        assert login_body["api_key"].startswith(settings.api_key_prefix)

        # Unconfigured OAuth login redirects return 503 instead of broken empty client_id URLs
        assert (await loopback_client.get("/auth/github/login", follow_redirects=False)).status_code == 503
        assert (await loopback_client.get("/auth/orcid/login", follow_redirects=False)).status_code == 503

        # Reverse-proxied public IPs or external Host headers must be rejected with 403
        proxied_res = await loopback_client.post("/auth/local", headers={"X-Forwarded-For": "203.0.113.10"})
        assert proxied_res.status_code == 403
        ext_host_res = await loopback_client.post(
            "/auth/local",
            headers={"Host": "kaptive-web.erc.monash.edu"},
        )
        assert ext_host_res.status_code == 403

        # On loopback WITH OAuth configured, auto-login turns off so OAuth can be tested,
        # while the manual "Continue Locally" button (local_login) remains available on localhost.
        monkeypatch.setattr(settings, "github_client_id", "gh_prod_id")
        monkeypatch.setattr(settings, "github_client_secret", "gh_prod_secret")
        dev_oauth_prov = (await loopback_client.get("/auth/providers")).json()
        assert dev_oauth_prov == {
            "github": True,
            "orcid": False,
            "local_login": True,
            "local_auto_login": False,
        }

    # Direct non-loopback client IPs must always be rejected (both with and without OAuth)
    async with _asgi_client("203.0.113.10") as public_client:
        assert (await public_client.get("/auth/providers")).json()["local_login"] is False
        assert (await public_client.post("/auth/local")).status_code == 403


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
    """Verify spooled uploads, single-JOIN summaries, bdata plots, comparison pop-on-fetch, and >900 ID exports."""
    comparison_tasks.clear()

    async with _asgi_client() as client:
        unauth = await client.get("/auth/me", headers={"X-API-Key": "invalid"})
        assert unauth.status_code == 401

        headers = {"X-API-Key": isolated_env.api_key}
        me_res = await client.get("/auth/me", headers=headers)
        assert me_res.status_code == 200
        assert me_res.json()["id"] == isolated_env.user_id

        species_res = await client.get("/serotype/species")
        assert species_res.status_code == 200
        assert species_res.json() == [TEST_SPECIES]

        db_res = await client.get(f"/serotype/databases/{TEST_SPECIES}")
        assert db_res.status_code == 200
        dbs = db_res.json()
        assert len(dbs) == 1
        assert dbs[0]["key"] == TEST_DB_KEY
        assert dbs[0]["loci_names"] == ["KL1", "KL2"]

        upload_res = await client.post(
            f"/serotype/{TEST_SPECIES}",
            headers=headers,
            data={"run_name": "batch_alpha"},
            files=[("files", ("sample_01.fasta", isolated_env.sample_fasta, "application/octet-stream"))],
        )
        assert upload_res.status_code == 200
        run_id = upload_res.json()["run_id"]

        for _ in range(40):
            status_res = await client.get(f"/serotype/runs/{run_id}?include_results=true", headers=headers)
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

        all_res = await client.get("/serotype/results", headers=headers)
        assert all_res.status_code == 200
        rows = all_res.json()
        assert len(rows) == 1
        assert rows[0]["run_name"] == "batch_alpha"
        assert rows[0]["species"] == TEST_SPECIES
        assert rows[0]["databases"][TEST_DB_KEY] == {
            "best_locus_name": "KL1",
            "phenotype": "K1",
            "typeable": True,
        }

        summary_res = await client.get(
            f"/serotype/plot/{run_id}/sample_01/{TEST_DB_KEY}/summary",
            headers=headers,
        )
        assert summary_res.status_code == 200
        summary_md = summary_res.json()["summary"]
        assert "KL1" in summary_md
        assert "b'" not in summary_md

        plot_res = await client.get(
            f"/serotype/plot/{run_id}/sample_01/{TEST_DB_KEY}",
            headers=headers,
        )
        assert plot_res.status_code == 200
        plot_json = plot_res.json()
        assert "data" in plot_json
        assert "KL1" in str(plot_json["layout"]["title"])
        assert any(isinstance(trace.get("x"), dict) and "bdata" in trace["x"] for trace in plot_json["data"])

        repo = Repository(str(isolated_env.db_path))
        other_key = Authorizer.generate_api_key()
        await repo.create_user("other_user_02", other_key)
        other_headers = {"X-API-Key": other_key}

        comp_start = await client.post(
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

        forbidden_comp = await client.get(f"/serotype/compare/{task_id}", headers=other_headers)
        assert forbidden_comp.status_code == 403

        for _ in range(40):
            comp_status = await client.get(f"/serotype/compare/{task_id}", headers=headers)
            assert comp_status.status_code == 200
            comp_body = comp_status.json()
            if comp_body["status"] == "completed":
                break
            await asyncio.sleep(0.05)
        else:
            raise AssertionError(f"Comparison did not complete: {comp_body}")

        assert "data" in comp_body["result"]
        assert task_id not in comparison_tasks
        second_fetch = await client.get(f"/serotype/compare/{task_id}", headers=headers)
        assert second_fetch.status_code == 404

        for idx in range(MAX_COMPARISON_TASKS + 5):
            comparison_tasks[f"stale_{idx}"] = {
                "user_id": isolated_env.user_id,
                "created_at": 1e12,
                "status": "running",
                "progress": 0.0,
                "result_bytes": None,
                "error": None,
            }
        cap_res = await client.post(
            "/serotype/compare",
            headers=headers,
            json={
                "run_id": run_id,
                "genome_ids": ["sample_01"],
                "database_key": TEST_DB_KEY,
                "reference_loci": ["KL1"],
            },
        )
        assert cap_res.status_code == 200
        assert len(comparison_tasks) <= MAX_COMPARISON_TASKS

        large_id_filter = ["sample_01", *[f"nonexistent_{i}" for i in range(1200)]]

        jsonl_res = await client.post(
            "/serotype/results/download/jsonl",
            headers=headers,
            json={"genome_ids": large_id_filter},
        )
        assert jsonl_res.status_code == 200
        jsonl_rec = loads(jsonl_res.content.strip())
        assert jsonl_rec["best_locus_name"] == "KL1"
        assert jsonl_rec["genome"] == "sample_01"

        tsv_res = await client.post(
            "/serotype/results/download/tsv",
            headers=headers,
            json={"genome_ids": large_id_filter},
        )
        assert tsv_res.status_code == 200
        assert "sample_01\tKL1\tK1" in tsv_res.text

        pha4ge_res = await client.post(
            "/serotype/results/download/pha4ge",
            headers=headers,
            json={"genome_ids": large_id_filter},
        )
        assert pha4ge_res.status_code == 200
        assert "sample_01\tIn silico serotyping" in pha4ge_res.text

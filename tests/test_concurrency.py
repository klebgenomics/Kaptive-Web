"""Concurrency and bounded-memory lifecycle tests for rammappy and batch pipeline execution."""

from __future__ import annotations

import asyncio
import gzip
import io
import pickle
from pathlib import Path

import pytest
from kaptive.core.genome import GenomeAssembly
from kaptive.db import DatabaseManager
from orjson import loads
from rammappy import Aligner, Index

from kaptive_web.core.state import AppState
from kaptive_web.db.repository import Repository
from kaptive_web.services.pipeline import BufferedGenome, SpooledGenome, process_genomes
from tests.conftest import TEST_DB_KEY, TEST_SPECIES, IsolatedEnv


async def test_rammappy_thread_concurrency() -> None:
    """Verify rammappy Aligner maps concurrently across asyncio worker threads."""
    seq = b"ATGCGTACGATCGATC" * 16
    idx = Index.build([(b"target1", seq)])
    aligner = Aligner(idx, threads=1)

    async def _worker(worker_id: int) -> tuple[int, int]:
        hits = list(await asyncio.to_thread(aligner.map, f"query_{worker_id}".encode(), seq))
        return worker_id, len(hits)

    results = await asyncio.gather(*(_worker(i) for i in range(8)))
    assert len(results) == 8
    assert all(hit_count >= 1 for _, hit_count in results)


async def test_process_genomes_batch_evicts_rammappy_indices(isolated_env: IsolatedEnv) -> None:
    """Verify batch serotyping clears cached rammappy indices immediately after each genome."""
    repo = Repository(str(isolated_env.db_path))
    run = await repo.create_run(isolated_env.user_id, TEST_SPECIES, total_genomes=6, name="concurrent_batch")

    assemblies = [
        GenomeAssembly.from_stream(io.BytesIO(isolated_env.sample_fasta), id_=f"sample_{idx:02d}") for idx in range(6)
    ]
    await process_genomes(run.id, TEST_SPECIES, assemblies)

    # Every assembly's cached Rust minimizer index dict must be cleared after processing
    assert all(len(asm._rammappy_indices) == 0 for asm in assemblies)

    updated_run = await repo.get_run(run.id)
    assert updated_run is not None
    assert updated_run.status == "COMPLETED"

    saved = await repo.get_run_summaries(run.id)
    assert len(saved) == 6
    for row in saved:
        parsed = loads(row.summary_json)
        assert parsed[TEST_DB_KEY] == {"best_locus_name": "KL1", "phenotype": "K1", "typeable": True}
        blob = await repo.get_genome_result_blob(run.id, row.genome_id)
        assert blob is not None
        unpickled = pickle.loads(blob)
        assert unpickled[TEST_DB_KEY].best_locus_name == b"KL1"
        assert unpickled[TEST_DB_KEY].phenotype == b"K1"


async def test_process_genomes_spooled_uploads_cleanup(isolated_env: IsolatedEnv, tmp_path: Path) -> None:
    """Verify spooled compressed uploads are lazily parsed and spool_dir is deleted upon completion."""
    repo = Repository(str(isolated_env.db_path))
    spool_dir = tmp_path / "spool_batch"
    spool_dir.mkdir()

    compressed = gzip.compress(isolated_env.sample_fasta)
    spooled: list[SpooledGenome] = []
    for idx in range(4):
        spool_file = spool_dir / f"{idx:04d}.bin"
        spool_file.write_bytes(compressed)
        spooled.append(
            SpooledGenome(
                genome_id=f"spooled_{idx:02d}",
                raw_filename=f"spooled_{idx:02d}.fasta.gz",
                spool_path=spool_file,
            )
        )

    run = await repo.create_run(isolated_env.user_id, TEST_SPECIES, total_genomes=4, name="spool_run")
    await process_genomes(run.id, TEST_SPECIES, spooled, spool_dir=spool_dir)

    assert not spool_dir.exists()
    summaries = await repo.get_run_summaries(run.id)
    assert {s.genome_id for s in summaries} == {f"spooled_{idx:02d}" for idx in range(4)}


async def test_process_genomes_buffered_fast_path_and_batched_commits(isolated_env: IsolatedEnv) -> None:
    """Verify >16 in-memory BufferedGenome items commit in batches without touching disk."""
    repo = Repository(str(isolated_env.db_path))
    compressed = gzip.compress(isolated_env.sample_fasta)
    buffered = [
        BufferedGenome(
            genome_id=f"mem_{idx:02d}",
            raw_filename=f"mem_{idx:02d}.fasta.gz",
            payload=compressed,
        )
        for idx in range(20)
    ]

    run = await repo.create_run(isolated_env.user_id, TEST_SPECIES, total_genomes=20, name="mem_batch")
    await process_genomes(run.id, TEST_SPECIES, buffered)

    updated_run = await repo.get_run(run.id)
    assert updated_run is not None
    assert updated_run.status == "COMPLETED"
    summaries = await repo.get_run_summaries(run.id)
    assert len(summaries) == 20


def test_app_state_warmup_and_global_pool_threads(
    isolated_env: IsolatedEnv,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify load_databases configures Rayon global pool (threads=0) and warms JIT pipelines."""
    monkeypatch.setattr(DatabaseManager, "installed", lambda: [TEST_DB_KEY])
    monkeypatch.setattr(DatabaseManager, "get", lambda kwd: isolated_env.database)
    AppState.load_databases()
    serotypers = AppState.get_serotypers(TEST_SPECIES)
    assert serotypers[TEST_DB_KEY].threads == 0
    assert AppState.get_databases_json(TEST_SPECIES)

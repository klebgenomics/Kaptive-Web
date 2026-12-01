"""Concurrency tests for thread-safe rammappy alignment and batch pipeline execution."""

from __future__ import annotations

import asyncio
import io
import pickle

from kaptive.core.genome import GenomeAssembly
from orjson import loads
from rammappy import Aligner, Index

from kaptive_web.db.repository import Repository
from kaptive_web.services.pipeline import process_genomes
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


async def test_process_genomes_batch_concurrency(isolated_env: IsolatedEnv) -> None:
    """Verify concurrent batch serotyping completes cleanly without Numba workqueue race conditions."""
    repo = Repository(str(isolated_env.db_path))
    run = await repo.create_run(isolated_env.user_id, TEST_SPECIES, total_genomes=6, name="concurrent_batch")

    assemblies = [
        GenomeAssembly.from_stream(io.BytesIO(isolated_env.sample_fasta), id_=f"sample_{idx:02d}") for idx in range(6)
    ]
    await process_genomes(run.id, TEST_SPECIES, assemblies)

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

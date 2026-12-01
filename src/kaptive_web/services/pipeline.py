"""Pipeline services module."""

import asyncio
import dataclasses
import pickle
from datetime import UTC, datetime
from weakref import WeakKeyDictionary

import structlog
from kaptive.core.genome import GenomeAssembly
from kaptive.serotyping import SerotypingResult
from orjson import dumps

from kaptive_web.core.config import settings
from kaptive_web.core.state import AppState
from kaptive_web.db.repository import Repository

# Globals --------------------------------------------------------------------------------------------------------------
logger = structlog.get_logger(__name__)
# Numba's default `workqueue` parallel runtime is single-caller per process (entering `@njit(parallel=True)`
# concurrently from 2+ OS threads aborts), so serialize Serotyper entry per event loop while `Serotyper`
# parallelizes internally across `settings.max_pipeline_workers` threads.
_pipeline_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def get_pipeline_lock() -> asyncio.Lock:
    """Get the pipeline concurrency lock for the active event loop."""
    loop = asyncio.get_running_loop()
    lock = _pipeline_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _pipeline_locks[loop] = lock
    return lock


# Functions ------------------------------------------------------------------------------------------------------------
async def process_genomes(run_id: str, species: str, genomes: list[GenomeAssembly]) -> None:
    """Background task to process a batch of genome assemblies."""
    repo = Repository(settings.database_url.replace("sqlite+aiosqlite:///", ""))

    try:
        await repo.update_run_status(run_id, "RUNNING")

        # Get the pipeline for the requested species
        pipeline_dict = AppState.get_serotypers(species)
        lock = get_pipeline_lock()
        prefix_bytes = f"{run_id}_".encode()

        async def _process_single_genome(genome: GenomeAssembly) -> None:
            try:
                # Remove the temporary UUID prefix from the genome ID if it exists
                if genome.id.startswith(prefix_bytes):
                    genome = dataclasses.replace(genome, id=genome.id[len(prefix_bytes) :])

                genome_id_str = genome.id.decode("utf-8")
                genome_results: dict[str, SerotypingResult] = {}
                summary_payload: dict[str, dict[str, str | bool]] = {}

                for kwd, serotyper in pipeline_dict.items():
                    async with lock:
                        if result := await asyncio.to_thread(serotyper, genome):
                            genome_results[kwd] = result
                            summary_payload[kwd] = {
                                "best_locus_name": result.best_locus_name.decode("utf-8"),
                                "phenotype": result.phenotype.decode("utf-8"),
                                "typeable": result.typeable,
                            }

                summary_json = dumps(summary_payload)
                results_blob = pickle.dumps(genome_results, protocol=5)
                completed_at = datetime.now(UTC).isoformat()
                await repo.add_run_result(run_id, genome_id_str, summary_json, results_blob, completed_at)
            except Exception as e:
                logger.exception(f"Failed to process genome {genome.id!r}: {e}")

        await asyncio.gather(*[_process_single_genome(g) for g in genomes])

        # All completed
        await repo.update_run_status(run_id, "COMPLETED")

    except Exception as e:
        logger.exception(f"Pipeline failed for run {run_id}: {e}")
        await repo.update_run_status(run_id, "FAILED")

"""Pipeline services module."""

import asyncio
import bz2
import dataclasses
import gzip
import io
import lzma
import pickle
import shutil
import time
from collections import deque
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, cast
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
# parallelizes internally across Rayon's global pool and Numba threads.
_pipeline_locks: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()

COMMIT_BATCH_SIZE = 16
COMMIT_INTERVAL_SECONDS = 0.25


@dataclass(frozen=True, slots=True)
class BufferedGenome:
    """In-memory upload descriptor used for batches within the 64 MB fast-path budget."""

    genome_id: str
    raw_filename: str
    payload: bytes


@dataclass(frozen=True, slots=True)
class SpooledGenome:
    """On-disk spooled upload descriptor used when batch uploads exceed the in-memory budget."""

    genome_id: str
    raw_filename: str
    spool_path: Path


type PipelineItem = BufferedGenome | SpooledGenome | GenomeAssembly


def get_pipeline_lock() -> asyncio.Lock:
    """Get the pipeline concurrency lock for the active event loop."""
    loop = asyncio.get_running_loop()
    lock = _pipeline_locks.get(loop)
    if lock is None:
        lock = asyncio.Lock()
        _pipeline_locks[loop] = lock
    return lock


def _parse_stream_by_name(raw_fh: IO[bytes], genome_id: str, original_fname: str) -> GenomeAssembly:
    """Decompress (if `.gz`/`.bz2`/`.xz`) and parse a binary stream into a `GenomeAssembly`."""
    lower_name = original_fname.lower()
    if lower_name.endswith(".gz"):
        with gzip.GzipFile(fileobj=raw_fh, mode="rb") as gz_fh:
            return GenomeAssembly.from_stream(cast(IO[bytes], gz_fh), id_=genome_id.encode("utf-8"))
    if lower_name.endswith(".bz2"):
        with bz2.BZ2File(raw_fh, mode="rb") as bz_fh:
            return GenomeAssembly.from_stream(cast(IO[bytes], bz_fh), id_=genome_id.encode("utf-8"))
    if lower_name.endswith(".xz"):
        with lzma.LZMAFile(raw_fh, mode="rb") as xz_fh:
            return GenomeAssembly.from_stream(cast(IO[bytes], xz_fh), id_=genome_id.encode("utf-8"))
    return GenomeAssembly.from_stream(raw_fh, id_=genome_id.encode("utf-8"))


def parse_buffered_genome(payload: bytes, genome_id: str, original_fname: str) -> GenomeAssembly:
    """Parse an in-memory raw or compressed FASTA buffer into a `GenomeAssembly` with zero disk I/O."""
    return _parse_stream_by_name(io.BytesIO(payload), genome_id, original_fname)


def parse_spooled_genome(spool_path: Path, genome_id: str, original_fname: str) -> GenomeAssembly:
    """Parse an on-disk spooled upload file into a `GenomeAssembly`."""
    with spool_path.open("rb") as raw_fh:
        return _parse_stream_by_name(raw_fh, genome_id, original_fname)


def _serialize_genome_outputs(
    genome_results: dict[str, SerotypingResult],
    summary_payload: dict[str, dict[str, str | bool]],
) -> tuple[bytes, bytes]:
    """Serialize summary JSON and protocol-5 pickle off the main asyncio event loop."""
    return dumps(summary_payload), pickle.dumps(genome_results, protocol=5)


# Functions ------------------------------------------------------------------------------------------------------------
async def process_genomes(
    run_id: str,
    species: str,
    genomes: Sequence[PipelineItem],
    spool_dir: Path | None = None,
) -> None:
    """Background task to process a batch of buffered, spooled, or in-memory genome assemblies."""
    repo = Repository(settings.database_url.replace("sqlite+aiosqlite:///", ""))

    try:
        await repo.update_run_status(run_id, "RUNNING")

        pipeline_dict = AppState.get_serotypers(species)
        lock = get_pipeline_lock()
        prefix_bytes = f"{run_id}_".encode()
        pending: deque[PipelineItem] = deque(genomes)
        immediate_commit = len(pending) <= 4
        uncommitted = 0
        last_commit = time.monotonic()

        async def _worker() -> None:
            nonlocal uncommitted, last_commit
            while pending:
                item = pending.popleft()
                genome: GenomeAssembly | None = None
                label: str | bytes = item.id if isinstance(item, GenomeAssembly) else item.genome_id
                try:
                    if isinstance(item, BufferedGenome):
                        genome = await asyncio.to_thread(
                            parse_buffered_genome,
                            item.payload,
                            item.genome_id,
                            item.raw_filename,
                        )
                    elif isinstance(item, SpooledGenome):
                        try:
                            genome = await asyncio.to_thread(
                                parse_spooled_genome,
                                item.spool_path,
                                item.genome_id,
                                item.raw_filename,
                            )
                        finally:
                            item.spool_path.unlink(missing_ok=True)
                    else:
                        genome = item
                        if genome.id.startswith(prefix_bytes):
                            genome = dataclasses.replace(genome, id=genome.id[len(prefix_bytes) :])

                    genome_id_str = genome.id.decode("utf-8")
                    genome_results: dict[str, SerotypingResult] = {}
                    summary_payload: dict[str, dict[str, str | bool]] = {}

                    try:
                        for kwd, serotyper in pipeline_dict.items():
                            async with lock:
                                if result := await asyncio.to_thread(serotyper, genome):
                                    genome_results[kwd] = result
                                    summary_payload[kwd] = {
                                        "best_locus_name": result.best_locus_name.decode("utf-8"),
                                        "phenotype": result.phenotype.decode("utf-8"),
                                        "typeable": result.typeable,
                                    }
                    finally:
                        # Release cached ~15-25 MB Rust minimizer indices immediately after typing
                        genome._rammappy_indices.clear()

                    summary_json, results_blob = await asyncio.to_thread(
                        _serialize_genome_outputs,
                        genome_results,
                        summary_payload,
                    )
                    completed_at = datetime.now(UTC).isoformat()
                    await repo.add_run_result(
                        run_id,
                        genome_id_str,
                        summary_json,
                        results_blob,
                        completed_at,
                        commit=immediate_commit,
                    )
                    if not immediate_commit:
                        uncommitted += 1
                        now = time.monotonic()
                        if uncommitted >= COMMIT_BATCH_SIZE or (now - last_commit) >= COMMIT_INTERVAL_SECONDS:
                            uncommitted = 0
                            last_commit = now
                            await repo.commit()
                except Exception as e:
                    logger.exception(f"Failed to process genome {label!r}: {e}")
                finally:
                    genome = None

        # Two pipelined workers overlap next-file decompression, pickle serialization, and SQLite writes
        # with Serotyper execution while capping peak in-flight GenomeAssembly instances to at most 2.
        n_workers = min(2, len(pending))
        if n_workers > 0:
            await asyncio.gather(*(_worker() for _ in range(n_workers)))

        if uncommitted > 0:
            await repo.commit()

        await repo.update_run_status(run_id, "COMPLETED")

    except Exception as e:
        logger.exception(f"Pipeline failed for run {run_id}: {e}")
        await repo.update_run_status(run_id, "FAILED")
    finally:
        if spool_dir is not None:
            shutil.rmtree(spool_dir, ignore_errors=True)

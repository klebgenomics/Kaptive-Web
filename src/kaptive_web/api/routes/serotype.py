"""Serotyping routes module."""

import asyncio
import bz2
import gzip
import lzma
import pickle
import re
import shutil
import tempfile
import time
import uuid
from collections import OrderedDict
from collections.abc import AsyncIterator
from pathlib import Path
from typing import IO, Any, cast

import numpy as np
import structlog
from fastapi import APIRouter, BackgroundTasks, Depends, File, Form, HTTPException, UploadFile
from fastapi.responses import Response, StreamingResponse
from kaptive.compare import LocusComparator
from kaptive.core.genome import GenomeAssembly
from kaptive.plotting import LocusComparisonPlotter, SerotypingResultPlotter
from kaptive.serotyping import GeneState, KaptiveRow, Pha4geRow, SerotypingProblem, SerotypingResult
from orjson import OPT_APPEND_NEWLINE, OPT_SERIALIZE_NUMPY, dumps
from pydantic import BaseModel

from kaptive_web.api.routes.auth import get_current_user, get_repository
from kaptive_web.core.responses import KaptiveORJSONResponse
from kaptive_web.core.state import AppState
from kaptive_web.db.repository import Repository, User
from kaptive_web.services.pipeline import BufferedGenome, PipelineItem, SpooledGenome, process_genomes

# Globals --------------------------------------------------------------------------------------------------------------
logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/serotype", tags=["serotyping"])

MAX_COMPARISON_TASKS = 32
COMPARISON_TTL_SECONDS = 600.0
MAX_CONCURRENT_SPOOLS = 16
MAX_IN_MEMORY_UPLOAD_BYTES = 64 * 1024 * 1024  # 64 MB fast-path before spilling uploads to disk

# Bounded LRU + TTL cache for ephemeral locus comparison tasks
comparison_tasks: OrderedDict[str, dict[str, Any]] = OrderedDict()


# Models ---------------------------------------------------------------------------------------------------------------
class DownloadRequest(BaseModel):
    """Request model for downloading results."""

    genome_ids: list[str]


class CompareRequest(BaseModel):
    """Request model for comparison."""

    run_id: str
    genome_ids: list[str]
    database_key: str
    dark_mode: bool = False
    show_all_links: bool = False
    reference_loci: list[str] = []


# Functions ------------------------------------------------------------------------------------------------------------
def _evict_stale_comparison_tasks(now: float | None = None, *, reserve_slot: bool = False) -> None:
    """Evict expired (>TTL) and overflow comparison tasks so `result_bytes` never accumulate."""
    ts = time.monotonic() if now is None else now
    expired = [tid for tid, entry in comparison_tasks.items() if ts - entry["created_at"] > COMPARISON_TTL_SECONDS]
    for tid in expired:
        comparison_tasks.pop(tid, None)

    limit = MAX_COMPARISON_TASKS - 1 if reserve_slot else MAX_COMPARISON_TASKS
    while len(comparison_tasks) > max(0, limit):
        comparison_tasks.popitem(last=False)


def parse_genome_upload(u_file: UploadFile, genome_id: str, original_fname: str) -> GenomeAssembly:
    """Parse a raw or compressed (.gz, .bz2, .xz) UploadFile stream into a GenomeAssembly."""
    lower_name = original_fname.lower()
    stream: IO[bytes] = u_file.file
    if lower_name.endswith(".gz"):
        stream = cast(IO[bytes], gzip.GzipFile(fileobj=u_file.file, mode="rb"))
    elif lower_name.endswith(".bz2"):
        stream = cast(IO[bytes], bz2.BZ2File(u_file.file, mode="rb"))
    elif lower_name.endswith(".xz"):
        stream = cast(IO[bytes], lzma.LZMAFile(u_file.file, mode="rb"))

    return GenomeAssembly.from_stream(stream, id_=genome_id.encode("utf-8"))


def _spool_upload_to_disk(u_file: UploadFile, dest_path: Path, prefix: bytes = b"") -> None:
    """Stream raw uploaded bytes onto disk without decompressing into RAM."""
    with dest_path.open("wb") as dst_fh:
        if prefix:
            dst_fh.write(prefix)
        else:
            u_file.file.seek(0)
        shutil.copyfileobj(u_file.file, dst_fh, length=1024 * 1024)


def summarise_result(result: SerotypingResult) -> str:
    """Generates a markdown-formatted text report of the serotyping result."""
    genome_str = result.genome.decode("utf-8")
    best_locus_str = result.best_locus_name.decode("utf-8")
    pheno_str = result.phenotype.decode("utf-8")
    has_len_disc = result.length_discrepancy is not None and not np.isnan(result.length_discrepancy)

    lines = [
        f"**Genome:** {genome_str}",
        f"**Best Match:** {best_locus_str} ({'Typeable' if result.typeable else 'Untypeable'})",
        f"**Phenotype:** {pheno_str or 'Unknown'}",
        "\n### Match Statistics",
        f"- **Score:** {result.best_locus_score:.2f}",
        f"- **Completeness:** {result.best_locus_completeness * 100:.2f}%",
        f"- **Coverage:** {result.percent_coverage:.2f}%",
        f"- **Identity:** {result.percent_identity:.2f}%",
        f"- **Length Discrepancy:** {result.length_discrepancy:.2f}"
        if has_len_disc
        else "- **Length Discrepancy:** N/A",
        "\n### Problems",
    ]

    problems = result.problems
    if problems == SerotypingProblem.NONE:
        lines.append("- None")
    else:
        if problems & SerotypingProblem.FRAGMENTED:
            lines.append(f"- Fragmented (found in {len(result.locus_pieces)} pieces)")
        if problems & SerotypingProblem.MISSING_GENES:
            lines.append("- Missing expected genes")
        if problems & SerotypingProblem.NOVEL_GENES:
            lines.append("- Novel genes present")
        if problems & SerotypingProblem.TRUNCATED_GENES:
            lines.append("- Truncated or partial genes present")
        if problems & SerotypingProblem.UNEXPECTED_GENES:
            lines.append("- Unexpected genes present")

    lines.append("\n### Gene Hits")

    state_names = {
        GeneState.PARTIAL.value: "Partial",
        GeneState.TRUNCATED.value: "Truncated",
        GeneState.NOVEL.value: "Novel",
    }

    expected_genes = []
    extra_genes = []

    for i in range(len(result.gene_hits)):
        name = result.gene_hits.gene_ids[i].decode("utf-8")
        identity = result.protein_identities[i]
        coverage = result.gene_hits.coverages[i]

        state_val = result.gene_states[i]
        if state_val == GeneState.NORMAL.value:
            state_str = ""
        else:
            state_str = f" (*{state_names.get(state_val, 'Unknown')}*)"

        s = result.gene_hits.t_starts[i]
        e = result.gene_hits.t_ends[i]
        strand = "+" if result.gene_hits.strands[i] > 0 else "-"
        coords = f"`{s}-{e} ({strand})`"

        line = f" - **{name}**: {identity:.1f}% ID, {coverage:.1f}% Cov, {coords}{state_str}"

        if result.gene_hits.is_expected[i]:
            expected_genes.append((result.gene_hits.expected_positions[i], line))
        else:
            extra_genes.append(line)

    for _, line in expected_genes:
        lines.append(line)

    if len(result.missing_expected_genes) > 0:
        lines.append("\n### Missing Expected Genes")
        for gene_bytes in result.missing_expected_genes.tolist():
            lines.append(f"- **{bytes(gene_bytes).decode('utf-8')}**: Missing")

    if extra_genes:
        lines.append("\n### Extra/Unexpected Genes")
        for line in extra_genes:
            lines.append(line)

    lines.append("\n### Locus Coordinates")
    for i in range(len(result.locus_pieces)):
        ctg = result.locus_seqs.ids[i].decode("utf-8")
        s = result.locus_pieces.starts[i]
        e = result.locus_pieces.ends[i]
        strand = "+" if result.locus_pieces.strands[i] > 0 else "-"
        lines.append(f"- **Piece {i + 1}**: `{ctg}` at `{s}-{e} ({strand})`")

    return "\n".join(lines)


async def run_locus_comparison_task(
    task_id: str,
    run_id: str,
    genome_ids: list[str],
    database_key: str,
    dark_mode: bool,
    show_all_links: bool,
    reference_loci: list[str],
    repo: Repository,
) -> None:
    """Run locus comparison task in background."""
    try:
        blobs = await repo.get_run_result_blobs(run_id, genome_ids)

        serotyping_results: list[SerotypingResult] = []
        for blob in blobs:
            parsed: dict[str, SerotypingResult] = pickle.loads(blob)
            if database_key in parsed:
                serotyping_results.append(parsed[database_key])

        if (task := comparison_tasks.get(task_id)) is None:
            return
        task["progress"] = 25.0

        locus_inputs = [res.to_locus_data() for res in serotyping_results]

        # Include reference loci from the database
        run = await repo.get_run(run_id)
        if run and run.species in AppState.databases and database_key in AppState.databases[run.species]:
            db = AppState.databases[run.species][database_key]
            for loc_name in set(reference_loci or []):
                try:
                    locus_inputs.append(db.get_locus_data(loc_name))
                except ValueError:
                    pass

        if len(locus_inputs) < 2:
            if (task := comparison_tasks.get(task_id)) is not None:
                task["status"] = "failed"
                task["error"] = "Not enough valid results found for comparison."
            return

        if (task := comparison_tasks.get(task_id)) is None:
            return
        task["progress"] = 50.0

        comparator = LocusComparator()
        comparisons = await asyncio.to_thread(comparator, locus_inputs)

        if (task := comparison_tasks.get(task_id)) is None:
            return
        task["progress"] = 75.0

        plotter = LocusComparisonPlotter()
        fig = await asyncio.to_thread(
            plotter,
            comparisons=comparisons,
            dark_mode=dark_mode,
            show_all_links=show_all_links,
        )
        fig_bytes = dumps(fig.to_plotly_json(), option=OPT_SERIALIZE_NUMPY)

        if (task := comparison_tasks.get(task_id)) is not None:
            task["progress"] = 100.0
            task["status"] = "completed"
            task["result_bytes"] = fig_bytes

    except Exception as e:
        if (task := comparison_tasks.get(task_id)) is not None:
            task["status"] = "failed"
            task["error"] = str(e)


async def get_target_serotyping_result(
    run_id: str,
    genome_id: str,
    database_key: str,
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> SerotypingResult:
    """Reusable dependency to fetch and unpickle a single `(run_id, genome_id)` SerotypingResult."""
    run = await repo.get_run(run_id)
    if not run or run.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized or run not found.")

    blob = await repo.get_genome_result_blob(run_id, genome_id)
    if blob is None:
        raise HTTPException(status_code=404, detail="Genome result not found.")

    try:
        parsed_results: dict[str, SerotypingResult] = pickle.loads(blob)
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Failed to deserialize result: {e}")

    if database_key not in parsed_results:
        raise HTTPException(
            status_code=404,
            detail=f"Database {database_key} not found for this genome.",
        )

    return parsed_results[database_key]


# Router GET -----------------------------------------------------------------------------------------------------------
@router.get("/species", response_class=KaptiveORJSONResponse)
async def get_species() -> list[str]:
    """Returns a list of all installed species."""
    return sorted(AppState.databases.keys())


@router.get("/databases/{species}")
async def get_databases(species: str) -> Response:
    """Returns pre-serialized JSON metadata for all loaded databases of a species."""
    try:
        payload = AppState.get_databases_json(species)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"Species '{species}' is not supported or initialized.")
    return Response(content=payload, media_type="application/json")


@router.get("/runs", response_class=KaptiveORJSONResponse)
async def list_runs(
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> list[Any]:
    """Lists all past serotyping runs for the current user."""
    return await repo.get_runs_for_user(current_user.id)


@router.get("/runs/{run_id}", response_class=KaptiveORJSONResponse)
async def get_run_results(
    run_id: str,
    include_results: bool = False,
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> Response:
    """Fetches the status and optionally lightweight per-genome summaries for a specific run."""
    run = await repo.get_run(run_id)
    if not run:
        raise HTTPException(status_code=404, detail="Run not found.")

    if run.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to view this run.")

    if not include_results:
        count = await repo.count_run_results(run_id)
        meta = {
            "run_id": run.id,
            "status": run.status,
            "species": run.species,
            "created_at": run.created_at,
            "total_genomes": run.total_genomes,
            "completed_genomes": count,
        }
        return Response(content=dumps(meta), media_type="application/json")

    summaries = await repo.get_run_summaries(run_id)
    results_bytes = b"{%b}" % b",".join(b"%b: %b" % (dumps(r.genome_id), r.summary_json) for r in summaries)

    meta = {
        "run_id": run.id,
        "status": run.status,
        "species": run.species,
        "created_at": run.created_at,
        "total_genomes": run.total_genomes,
        "completed_genomes": len(summaries),
    }
    meta_bytes = dumps(meta)
    final_bytes = b'%b, "results": %b}' % (meta_bytes[:-1], results_bytes)

    return Response(
        content=final_bytes,
        media_type="application/json",
    )


@router.get("/results")
async def get_all_results(
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> Response:
    """Fetches a flattened, time-sorted list of lightweight genome summaries in a single SQL JOIN."""
    payload = await repo.get_all_results_json_for_user(current_user.id)
    return Response(content=payload, media_type="application/json")


@router.get("/plot/{run_id}/{genome_id}/{database_key}")
async def get_plot(
    dark_mode: bool = False, result_obj: SerotypingResult = Depends(get_target_serotyping_result)
) -> Response:
    """Generates a single-pass serialized Plotly JSON schema for the frontend."""
    plotter = SerotypingResultPlotter()
    fig = plotter(result_obj, dark_mode=dark_mode)
    return Response(content=dumps(fig.to_plotly_json(), option=OPT_SERIALIZE_NUMPY), media_type="application/json")


@router.get(
    "/plot/{run_id}/{genome_id}/{database_key}/summary",
    response_class=KaptiveORJSONResponse,
)
async def get_summary(result_obj: SerotypingResult = Depends(get_target_serotyping_result)) -> dict[str, str]:
    """Generates a text summary for the frontend."""
    return {"summary": summarise_result(result_obj)}


# Router POST ----------------------------------------------------------------------------------------------------------
@router.post("/compare")
async def start_comparison(
    req: CompareRequest,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> dict[str, str]:
    """Starts a locus comparison background task."""
    run = await repo.get_run(req.run_id)
    if not run or run.user_id != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized or run not found.")

    now = time.monotonic()
    _evict_stale_comparison_tasks(now, reserve_slot=True)

    task_id = str(uuid.uuid4())
    comparison_tasks[task_id] = {
        "user_id": current_user.id,
        "created_at": now,
        "status": "running",
        "progress": 0.0,
        "result_bytes": None,
        "error": None,
    }

    background_tasks.add_task(
        run_locus_comparison_task,
        task_id=task_id,
        run_id=req.run_id,
        genome_ids=req.genome_ids,
        database_key=req.database_key,
        dark_mode=req.dark_mode,
        show_all_links=req.show_all_links,
        reference_loci=req.reference_loci,
        repo=repo,
    )

    return {"task_id": task_id}


@router.get("/compare/{task_id}")
async def get_comparison_status(
    task_id: str,
    current_user: User = Depends(get_current_user),
) -> Response:
    """Gets the status of a comparison task, popping terminal payloads on delivery."""
    _evict_stale_comparison_tasks()

    task = comparison_tasks.get(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="Task not found")
    if task.get("user_id") != current_user.id:
        raise HTTPException(status_code=403, detail="Not authorized to view this comparison task.")

    status = task["status"]
    if status == "completed" and task.get("result_bytes") is not None:
        comparison_tasks.pop(task_id, None)
        payload = b'{"status":"completed","progress":100.0,"result":%b,"error":null}' % task["result_bytes"]
        return Response(content=payload, media_type="application/json")

    if status == "failed":
        comparison_tasks.pop(task_id, None)

    meta = {
        "status": status,
        "progress": task["progress"],
        "result": None,
        "error": task["error"],
    }
    return Response(content=dumps(meta), media_type="application/json")


@router.post("/{species}", response_class=KaptiveORJSONResponse)
async def submit_serotyping_job(
    species: str,
    background_tasks: BackgroundTasks,
    run_name: str = Form(None),
    files: list[UploadFile] = File(...),
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> dict[str, Any]:
    """Submits a batch of genome FASTA files for in silico serotyping.

    Spools raw uploaded files onto disk, creates a Run record, and launches a bounded-RAM background task.
    """
    try:
        AppState.get_serotypers(species)
    except KeyError:
        raise HTTPException(
            status_code=400,
            detail=f"Species '{species}' is not supported or initialized.",
        )

    if not files:
        raise HTTPException(status_code=400, detail="No files provided.")

    if len(files) > 1000:
        raise HTTPException(status_code=400, detail="Maximum 1000 files allowed per run.")

    run = await repo.create_run(current_user.id, species, len(files), run_name)
    spool_dir: Path | None = None
    spool_sem = asyncio.Semaphore(MAX_CONCURRENT_SPOOLS)
    in_memory_bytes = 0

    def _ensure_spool_dir() -> Path:
        nonlocal spool_dir
        if spool_dir is None:
            spool_dir = Path(tempfile.mkdtemp(prefix=f"kaptive_run_{run.id}_"))
        return spool_dir

    async def _spool_one(u_file: UploadFile, dest_path: Path, prefix: bytes = b"") -> None:
        async with spool_sem:
            await asyncio.to_thread(_spool_upload_to_disk, u_file, dest_path, prefix)

    queued_items: list[PipelineItem] = []
    spool_tasks = []
    seen_filenames: set[str] = set()

    try:
        for idx, upload_file in enumerate(files):
            raw_filename = upload_file.filename or "unknown.fasta"
            filename = re.sub(r"[^\w.-]", "_", raw_filename)

            if m := GenomeAssembly._SEQUENCE_FILE_REGEX.search(filename):
                filename = filename[: m.start()]

            if not filename or filename.strip("._-") == "":
                filename = f"genome_{uuid.uuid4().hex[:8]}"

            original_base = filename
            counter = 1
            while filename in seen_filenames:
                filename = f"{original_base}_{counter}"
                counter += 1
            seen_filenames.add(filename)

            known_size = upload_file.size
            if known_size is not None and in_memory_bytes + known_size <= MAX_IN_MEMORY_UPLOAD_BYTES:
                payload = await upload_file.read()
                in_memory_bytes += len(payload)
                queued_items.append(
                    BufferedGenome(
                        genome_id=filename,
                        raw_filename=raw_filename,
                        payload=payload,
                    )
                )
            elif known_size is None and in_memory_bytes < MAX_IN_MEMORY_UPLOAD_BYTES:
                remaining = MAX_IN_MEMORY_UPLOAD_BYTES - in_memory_bytes
                probe = await upload_file.read(remaining + 1)
                if len(probe) <= remaining:
                    in_memory_bytes += len(probe)
                    queued_items.append(
                        BufferedGenome(
                            genome_id=filename,
                            raw_filename=raw_filename,
                            payload=probe,
                        )
                    )
                else:
                    spool_path = _ensure_spool_dir() / f"{idx:04d}.bin"
                    queued_items.append(
                        SpooledGenome(
                            genome_id=filename,
                            raw_filename=raw_filename,
                            spool_path=spool_path,
                        )
                    )
                    spool_tasks.append(_spool_one(upload_file, spool_path, prefix=probe))
            else:
                spool_path = _ensure_spool_dir() / f"{idx:04d}.bin"
                queued_items.append(
                    SpooledGenome(
                        genome_id=filename,
                        raw_filename=raw_filename,
                        spool_path=spool_path,
                    )
                )
                spool_tasks.append(_spool_one(upload_file, spool_path))

        if spool_tasks:
            await asyncio.gather(*spool_tasks)
    except Exception:
        if spool_dir is not None:
            shutil.rmtree(spool_dir, ignore_errors=True)
        raise

    background_tasks.add_task(process_genomes, run.id, species, queued_items, spool_dir)

    return {
        "message": "Job submitted successfully.",
        "run_id": run.id,
        "status": run.status,
        "genome_count": len(files),
    }


@router.post("/results/download/jsonl")
async def download_jsonl(
    request: DownloadRequest,
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> StreamingResponse:
    """Streams a JSONL download for selected genomes in O(1) memory."""
    target_ids = request.genome_ids or None

    async def iter_jsonl() -> AsyncIterator[bytes]:
        async for blob in repo.iter_result_blobs_for_user(current_user.id, target_ids):
            parsed: dict[str, SerotypingResult] = pickle.loads(blob)
            for res_obj in parsed.values():
                yield dumps(res_obj.to_dict(), option=OPT_APPEND_NEWLINE | OPT_SERIALIZE_NUMPY)

    return StreamingResponse(
        content=iter_jsonl(),
        media_type="application/x-ndjson",
        headers={"Content-Disposition": 'attachment; filename="kaptive_results.jsonl"'},
    )


@router.post("/results/download/tsv")
async def download_tsv(
    request: DownloadRequest,
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> StreamingResponse:
    """Streams a combined TSV report for selected genomes in O(1) memory."""
    target_ids = request.genome_ids or None

    async def iter_tsv() -> AsyncIterator[bytes]:
        yield KaptiveRow.header()
        async for blob in repo.iter_result_blobs_for_user(current_user.id, target_ids):
            parsed: dict[str, SerotypingResult] = pickle.loads(blob)
            for res_obj in parsed.values():
                yield bytes(KaptiveRow.from_result(res_obj))

    return StreamingResponse(
        content=iter_tsv(),
        media_type="text/tab-separated-values",
        headers={"Content-Disposition": 'attachment; filename="kaptive_results.tsv"'},
    )


@router.post("/results/download/pha4ge")
async def download_pha4ge(
    request: DownloadRequest,
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> StreamingResponse:
    """Streams a combined PHA4GE TSV report for selected genomes in O(1) memory."""
    target_ids = request.genome_ids or None

    async def iter_pha4ge() -> AsyncIterator[bytes]:
        yield Pha4geRow.header()
        async for blob in repo.iter_result_blobs_for_user(current_user.id, target_ids):
            parsed: dict[str, SerotypingResult] = pickle.loads(blob)
            for res_obj in parsed.values():
                yield bytes(Pha4geRow.from_result(res_obj))

    return StreamingResponse(
        content=iter_pha4ge(),
        media_type="text/tab-separated-values",
        headers={"Content-Disposition": 'attachment; filename="kaptive_results.pha4ge"'},
    )


@router.post("/results/delete")
async def delete_results(
    request: DownloadRequest,
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> dict[str, str]:
    """Deletes selected genomes from the database."""
    await repo.delete_results(current_user.id, request.genome_ids)
    return {"status": "deleted"}

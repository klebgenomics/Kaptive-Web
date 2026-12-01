"""Serotyping routes module."""

import asyncio
import bz2
import gzip
import lzma
import pickle
import re
import uuid
from collections.abc import Iterator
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
from kaptive_web.services.pipeline import process_genomes

# Globals --------------------------------------------------------------------------------------------------------------
logger = structlog.get_logger(__name__)

router = APIRouter(prefix="/serotype", tags=["serotyping"])

# Global memory cache for ephemeral locus comparison tasks
comparison_tasks: dict[str, dict[str, Any]] = {}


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
def parse_genome_upload(u_file: UploadFile, genome_id: str, original_fname: str) -> GenomeAssembly:
    """Parse a raw or compressed (.gz, .bz2, .xz) UploadFile stream into a GenomeAssembly."""
    stream: IO[bytes] = u_file.file
    if original_fname.endswith(".gz"):
        stream = cast(IO[bytes], gzip.GzipFile(fileobj=u_file.file, mode="rb"))
    elif original_fname.endswith(".bz2"):
        stream = cast(IO[bytes], bz2.BZ2File(u_file.file, mode="rb"))
    elif original_fname.endswith(".xz"):
        stream = cast(IO[bytes], lzma.LZMAFile(u_file.file, mode="rb"))

    return GenomeAssembly.from_stream(stream, id_=genome_id.encode("utf-8"))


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

        comparison_tasks[task_id]["progress"] = 25.0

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
            comparison_tasks[task_id]["status"] = "failed"
            comparison_tasks[task_id]["error"] = "Not enough valid results found for comparison."
            return

        comparison_tasks[task_id]["progress"] = 50.0

        comparator = LocusComparator()
        comparisons = comparator(locus_inputs)

        comparison_tasks[task_id]["progress"] = 75.0

        plotter = LocusComparisonPlotter()
        fig = plotter(comparisons=comparisons, dark_mode=dark_mode, show_all_links=show_all_links)
        fig_bytes = dumps(fig.to_plotly_json(), option=OPT_SERIALIZE_NUMPY)

        comparison_tasks[task_id]["progress"] = 100.0
        comparison_tasks[task_id]["status"] = "completed"
        comparison_tasks[task_id]["result_bytes"] = fig_bytes

    except Exception as e:
        comparison_tasks[task_id]["status"] = "failed"
        comparison_tasks[task_id]["error"] = str(e)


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


@router.get("/databases/{species}", response_class=KaptiveORJSONResponse)
async def get_databases(species: str) -> list[dict[str, Any]]:
    """Fetches metadata for all loaded databases for a species."""
    if species not in AppState.databases:
        raise HTTPException(status_code=400, detail=f"Species '{species}' is not supported or initialized.")

    db_info = []
    for key, db in AppState.databases[species].items():
        meta = db.metadata
        db_info.append(
            {
                "key": key,
                "name": meta.name,
                "version": meta.version,
                "organism": meta.organism,
                "doi": meta.doi,
                "antigen": meta.antigen,
                "pathway": meta.pathway,
                "loci_count": len(db.loci),
                "genes_count": len(db.genes),
                "contact": meta.contact,
                "loci_names": np.strings.decode(db.loci.ids, "utf-8").tolist(),
            }
        )

    return db_info


@router.get("/runs", response_class=KaptiveORJSONResponse)
async def list_runs(
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> list[Any]:
    """Lists all past serotyping runs for the current user."""
    runs = await repo.get_runs_for_user(current_user.id)
    return runs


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


@router.get("/results", response_class=KaptiveORJSONResponse)
async def get_all_results(
    current_user: User = Depends(get_current_user),
    repo: Repository = Depends(get_repository),
) -> Response:
    """Fetches a flattened, time-sorted list of lightweight genome summaries for the current user."""
    summaries = await repo.get_all_summaries_for_user(current_user.id)
    runs = await repo.get_runs_for_user(current_user.id)
    run_species_map = {run.id: run.species for run in runs}
    run_name_map = {run.id: run.name for run in runs}

    json_parts = []
    for res in summaries:
        meta = {
            "genome_id": res.genome_id,
            "completed_at": res.completed_at,
            "run_id": res.run_id,
            "run_name": run_name_map.get(res.run_id) or res.run_id,
            "species": run_species_map.get(res.run_id, "Unknown"),
        }
        meta_bytes = dumps(meta)
        row_bytes = b'%b, "databases": %b}' % (meta_bytes[:-1], res.summary_json)
        json_parts.append(row_bytes)

    final_json = b"[%b]" % b",".join(json_parts)
    return Response(content=final_json, media_type="application/json")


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

    task_id = str(uuid.uuid4())
    comparison_tasks[task_id] = {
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
async def get_comparison_status(task_id: str) -> Response:
    """Gets the status of a comparison task, splicing pre-serialized Plotly bytes on completion."""
    if task_id not in comparison_tasks:
        raise HTTPException(status_code=404, detail="Task not found")
    task = comparison_tasks[task_id]
    if task["status"] == "completed" and task.get("result_bytes") is not None:
        payload = b'{"status":"completed","progress":100.0,"result":%b,"error":null}' % task["result_bytes"]
        return Response(content=payload, media_type="application/json")
    meta = {
        "status": task["status"],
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

    Saves files temporarily, creates a Run record, and launches a background task.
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

    async def _parse_async(u_file: UploadFile, fname: str, original_fname: str) -> GenomeAssembly:
        return await asyncio.to_thread(parse_genome_upload, u_file, fname, original_fname)

    parse_tasks = []
    seen_filenames = set()
    for upload_file in files:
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

        parse_tasks.append(_parse_async(upload_file, filename, raw_filename))

    genomes = await asyncio.gather(*parse_tasks)
    background_tasks.add_task(process_genomes, run.id, species, genomes)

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
    """Generates a JSONL download for selected genomes."""
    blobs = await repo.get_result_blobs_for_user(current_user.id, request.genome_ids or None)

    def iter_jsonl() -> Iterator[bytes]:
        for blob in blobs:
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
    """Generates a combined TSV report for selected genomes."""
    blobs = await repo.get_result_blobs_for_user(current_user.id, request.genome_ids or None)

    def iter_tsv() -> Iterator[bytes]:
        yield KaptiveRow.header()
        for blob in blobs:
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
    """Generates a combined PHA4GE TSV report for selected genomes."""
    blobs = await repo.get_result_blobs_for_user(current_user.id, request.genome_ids or None)

    def iter_tsv() -> Iterator[bytes]:
        yield Pha4geRow.header()
        for blob in blobs:
            parsed: dict[str, SerotypingResult] = pickle.loads(blob)
            for res_obj in parsed.values():
                yield bytes(Pha4geRow.from_result(res_obj))

    return StreamingResponse(
        content=iter_tsv(),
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

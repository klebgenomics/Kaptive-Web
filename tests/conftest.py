"""Shared pytest fixtures for offline Kaptive-Web unit, API, and Playwright E2E tests."""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from pathlib import Path

if "PYTEST_XDIST_WORKER" in os.environ:
    os.environ.setdefault("NUMBA_NUM_THREADS", "1")

import numpy as np
import pytest
from kaptive.db import Database
from kaptive.serotyping import Serotyper

from kaptive_web.core.auth import Authorizer
from kaptive_web.core.config import settings
from kaptive_web.core.state import AppState
from kaptive_web.db.repository import Repository

TEST_SPECIES = "Synthetic_Organism_Alpha"
TEST_DB_KEY = "synth_k"


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    """Treat NO_TESTS_COLLECTED (exit code 5 under --testmon) as OK."""
    if exitstatus == pytest.ExitCode.NO_TESTS_COLLECTED:
        session.exitstatus = pytest.ExitCode.OK


def _make_orf(seed: int, codons: int = 200) -> str:
    """Generate a deterministic, stop-free coding DNA sequence starting with ATG and ending with TAA."""
    rng = np.random.default_rng(seed)
    sense_codons = [
        "GCT",
        "GCC",
        "GCA",
        "CGT",
        "CGC",
        "AAT",
        "AAC",
        "GAT",
        "GAC",
        "TGT",
        "CAA",
        "CAG",
        "GAA",
        "GAG",
        "GGT",
        "GGC",
        "CAT",
        "CAC",
        "ATT",
        "ATC",
        "CTT",
        "CTC",
        "AAA",
        "AAG",
        "ATG",
        "TTT",
        "TTC",
        "CCT",
        "CCC",
        "TCT",
        "TCC",
        "ACT",
        "ACC",
        "TGG",
        "TAT",
        "TAC",
        "GTT",
        "GTC",
    ]
    internal = "".join(rng.choice(sense_codons, size=codons - 2))
    return f"ATG{internal}TAA"


def _format_gbk_origin(seq: str) -> str:
    """Format a nucleotide string into standard GenBank ORIGIN lines."""
    lines: list[str] = []
    seq_lower = seq.lower()
    for offset in range(0, len(seq_lower), 60):
        chunk = seq_lower[offset : offset + 60]
        groups = " ".join(chunk[i : i + 10] for i in range(0, len(chunk), 10))
        lines.append(f"{offset + 1:>9} {groups}")
    return "\n".join(lines)


def build_synthetic_database(tmp_dir: Path) -> tuple[Database, bytes]:
    """Compile a minimal 2-locus v2 Kaptive Database and matching sample FASTA."""
    spacer = "ACGTACGTAC" * 10  # 100 bp intergenic spacer
    g1_a = _make_orf(101, codons=200)  # 600 bp
    g1_b = _make_orf(102, codons=200)  # 600 bp
    locus1_seq = f"{spacer}{g1_a}{spacer}{g1_b}{spacer}"
    g1_a_start, g1_a_end = 101, 700
    g1_b_start, g1_b_end = 801, 1400

    g2_a = _make_orf(201, codons=200)
    g2_b = _make_orf(202, codons=200)
    locus2_seq = f"{spacer}{g2_a}{spacer}{g2_b}{spacer}"

    gbk_text = (
        f"LOCUS       KL1                     {len(locus1_seq)} bp    DNA     linear   BCT 01-JAN-2026\n"
        "DEFINITION  Synthetic locus KL1.\n"
        "FEATURES             Location/Qualifiers\n"
        f"     source          1..{len(locus1_seq)}\n"
        '                     /note="K locus: KL1"\n'
        '                     /note="K type: K1"\n'
        f"     CDS             {g1_a_start}..{g1_a_end}\n"
        '                     /gene="synA"\n'
        '                     /product="Synthase subunit A"\n'
        f"     CDS             {g1_b_start}..{g1_b_end}\n"
        '                     /gene="synB"\n'
        '                     /product="Synthase subunit B"\n'
        "ORIGIN\n"
        f"{_format_gbk_origin(locus1_seq)}\n"
        "//\n"
        f"LOCUS       KL2                     {len(locus2_seq)} bp    DNA     linear   BCT 01-JAN-2026\n"
        "DEFINITION  Synthetic locus KL2.\n"
        "FEATURES             Location/Qualifiers\n"
        f"     source          1..{len(locus2_seq)}\n"
        '                     /note="K locus: KL2"\n'
        '                     /note="K type: K2"\n'
        f"     CDS             {g1_a_start}..{g1_a_end}\n"
        '                     /gene="altA"\n'
        '                     /product="Transferase subunit A"\n'
        f"     CDS             {g1_b_start}..{g1_b_end}\n"
        '                     /gene="altB"\n'
        '                     /product="Transferase subunit B"\n'
        "ORIGIN\n"
        f"{_format_gbk_origin(locus2_seq)}\n"
        "//\n"
    )

    toml_text = f"""
name = "Synthetic Organism Alpha K"
keyword = "{TEST_DB_KEY}"
genbank = "synth_k.gbk"
organism = "{TEST_SPECIES}"
taxon = 1
antigen = "K"
pathway = "Wzx/Wzy-dependent"
version = "1.0.0"
id_threshold = 80.0
doi = ["TBD"]
owner = "klebgenomics"
repo = "synth"
branch = "main"

[contact]
"Test Curator" = "curator@example.org"

[phenotype_logic.K1]
loci = ["KL1"]

[phenotype_logic.K2]
loci = ["KL2"]

[antigenic_units]
"""
    gbk_path = tmp_dir / "synth_k.gbk"
    toml_path = tmp_dir / "synth_k.toml"
    gbk_path.write_text(gbk_text, encoding="utf-8")
    toml_path.write_text(toml_text.strip() + "\n", encoding="utf-8")

    db = Database.from_genbank(gbk_path)
    flank = _make_orf(999, codons=150)
    fasta_bytes = f">contig_1\n{flank}{locus1_seq}{flank}\n".encode()
    return db, fasta_bytes


@dataclass(frozen=True, slots=True)
class IsolatedEnv:
    """Container holding isolated SQLite, synthetic Database, and test user credentials."""

    db_path: Path
    database: Database
    serotyper: Serotyper
    sample_fasta: bytes
    user_id: str
    api_key: str


@pytest.fixture(scope="session")
def synthetic_bundle(tmp_path_factory: pytest.TempPathFactory) -> tuple[Database, bytes]:
    """Session-scoped synthetic Database and matching FASTA bytes."""
    tmp_dir = tmp_path_factory.mktemp("synthetic_kaptive_db")
    return build_synthetic_database(tmp_dir)


@pytest.fixture
async def isolated_env(
    tmp_path: Path,
    synthetic_bundle: tuple[Database, bytes],
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[IsolatedEnv, None]:
    """Configure AppState and SQLite Repository against an isolated temporary database."""
    db_obj, fasta_bytes = synthetic_bundle
    sqlite_path = tmp_path / "test_kaptive_web.db"
    monkeypatch.setattr(settings, "database_url", f"sqlite+aiosqlite:///{sqlite_path}")

    await Repository.close()
    await Repository.connect(str(sqlite_path))
    repo = Repository(str(sqlite_path))
    await repo.init_db()

    api_key = Authorizer.generate_api_key()
    user_id = "test_user_01"
    await repo.create_user(user_id, api_key)

    serotyper = Serotyper(db_obj, threads=1)
    prev_dbs = AppState.databases.copy()
    prev_serotypers = AppState.serotypers.copy()
    AppState.databases = {TEST_SPECIES: {TEST_DB_KEY: db_obj}}
    AppState.serotypers = {TEST_SPECIES: {TEST_DB_KEY: serotyper}}

    try:
        yield IsolatedEnv(
            db_path=sqlite_path,
            database=db_obj,
            serotyper=serotyper,
            sample_fasta=fasta_bytes,
            user_id=user_id,
            api_key=api_key,
        )
    finally:
        AppState.databases = prev_dbs
        AppState.serotypers = prev_serotypers
        await Repository.close()
        await asyncio.sleep(0)

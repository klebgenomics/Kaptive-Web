"""Tests for compressed and uncompressed FASTA upload stream parsing."""

from __future__ import annotations

import bz2
import gzip
import io
import lzma
from collections.abc import Callable

import pytest
from fastapi import UploadFile

from kaptive_web.api.routes.serotype import parse_genome_upload


@pytest.mark.parametrize(
    ("suffix", "compressor"),
    [
        ("", lambda b: b),
        (".gz", gzip.compress),
        (".bz2", bz2.compress),
        (".xz", lzma.compress),
    ],
)
def test_parse_fasta_streams(suffix: str, compressor: Callable[[bytes], bytes]) -> None:
    """Ensure raw and compressed FASTA uploads decode identically into GenomeAssembly."""
    raw_fasta = b">contig_alpha\nATGCGTACGATCGATCGATCGATC\n>contig_beta\nGGCCAATTGGCCAATT\n"
    payload = compressor(raw_fasta)
    filename = f"sample_01.fasta{suffix}"
    upload = UploadFile(filename=filename, file=io.BytesIO(payload))

    asm = parse_genome_upload(upload, "sample_01", filename)
    assert asm.id == b"sample_01"
    assert len(asm.contigs) == 2
    assert list(asm.contigs.ids) == [b"contig_alpha", b"contig_beta"]

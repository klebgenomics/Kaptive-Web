"""State module."""

import numpy as np
import structlog
from kaptive.core.genome import GenomeAssembly
from kaptive.db import Database, DatabaseManager
from kaptive.serotyping import Serotyper
from orjson import dumps

# Importing `config` ensures RAYON_NUM_THREADS / NUMBA_NUM_THREADS are pinned first
from kaptive_web.core.config import settings as _settings  # noqa: F401

# Globals --------------------------------------------------------------------------------------------------------------
logger = structlog.get_logger(__name__)


# Classes --------------------------------------------------------------------------------------------------------------
class AppState:
    """Application state manager."""

    # Shared Database objects grouped by organism.
    databases: dict[str, dict[str, Database]] = {}
    # Serotyper pipelines grouped by organism.
    serotypers: dict[str, dict[str, Serotyper]] = {}
    # Pre-serialized `/serotype/databases/{species}` JSON bytes keyed by `(id(databases[species]), payload)`.
    _databases_json_cache: dict[str, tuple[int, bytes]] = {}

    @staticmethod
    def _serialize_species_databases(db_map: dict[str, Database]) -> bytes:
        """Serialize all database metadata and decoded locus names for a single species to JSON bytes."""
        db_info = []
        for key, db in db_map.items():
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
        return dumps(db_info)

    @classmethod
    def _warmup_pipelines(cls) -> None:
        """Warm Numba JIT kernels and Rayon's global thread pool once at startup using a single reference locus."""
        for db_serotypers in cls.serotypers.values():
            for serotyper in db_serotypers.values():
                if len(serotyper.db.loci) == 0:
                    continue
                try:
                    warmup_asm = GenomeAssembly(b"_warmup", serotyper.db.loci[:1])
                    _ = serotyper(warmup_asm)
                    warmup_asm._rammappy_indices.clear()
                    logger.info("Warmed Numba JIT kernels and Rayon global pool.")
                    return
                except Exception as e:
                    logger.warning(f"JIT warmup skipped: {e}")
                    return

    @classmethod
    def load_databases(cls) -> None:
        """Discovers and initializes all installed databases, pre-warms JSON caches, and warms JIT kernels."""
        logger.info("Discovering and loading databases into memory...")
        cls.databases = {}
        cls.serotypers = {}
        cls._databases_json_cache = {}

        installed_kwds = DatabaseManager.installed()
        logger.info(f"Found {len(installed_kwds)} installed databases.")

        for kwd in installed_kwds:
            try:
                db = DatabaseManager.get(kwd)
                organism = db.metadata.organism
                if organism not in cls.databases:
                    cls.databases[organism] = {}
                    cls.serotypers[organism] = {}
                cls.databases[organism][kwd] = db
                # `threads=0` reuses Rayon's persistent global pool (capped via RAYON_NUM_THREADS)
                # instead of spawning/joining custom OS thread pools per Aligner instance.
                cls.serotypers[organism][kwd] = Serotyper(db, threads=0)
                logger.info(f"Initialized Serotyper for {organism}: {kwd}")

            except Exception as e:
                logger.exception(f"Failed to load database {kwd}: {e}")

        for organism, db_map in cls.databases.items():
            cls._databases_json_cache[organism] = (id(db_map), cls._serialize_species_databases(db_map))

        cls._warmup_pipelines()
        logger.info("Initialization complete.")

    @classmethod
    def get_databases_json(cls, species: str) -> bytes:
        """Return pre-serialized JSON metadata bytes for `species`."""
        if species not in cls.databases:
            raise KeyError(f"Species '{species}' is not supported or initialized.")
        db_map = cls.databases[species]
        cached = cls._databases_json_cache.get(species)
        if cached is not None and cached[0] == id(db_map):
            return cached[1]
        payload = cls._serialize_species_databases(db_map)
        cls._databases_json_cache[species] = (id(db_map), payload)
        return payload

    @classmethod
    def get_serotypers(cls, species: str) -> dict[str, Serotyper]:
        """Returns the serotyper instances for the requested species."""
        if species not in cls.serotypers:
            raise KeyError(f"No Serotypers initialized for species: {species}")
        return cls.serotypers[species]

"""Kaptive Web application package."""

# Pin RAYON_NUM_THREADS and NUMBA_NUM_THREADS before any submodule imports kaptive/numba/rammappy
from kaptive_web.core.config import settings as _settings  # noqa: F401

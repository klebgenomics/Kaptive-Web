"""Database repository module."""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime

import aiosqlite
import structlog
from orjson import dumps

# Globals --------------------------------------------------------------------------------------------------------------
logger = structlog.get_logger(__name__)


# Models ---------------------------------------------------------------------------------------------------------------
@dataclass(frozen=True, slots=True)
class User:
    """User database model."""

    id: str  # Github ID or custom UUID
    api_key: str


@dataclass(frozen=True, slots=True)
class Run:
    """Run database model."""

    id: str
    user_id: str
    species: str
    status: str
    created_at: str
    total_genomes: int
    name: str | None = None


@dataclass(frozen=True, slots=True)
class RunSummary:
    """Lightweight per-genome summary model without heavy pickled sequence/hit arrays."""

    id: int
    run_id: str
    genome_id: str
    summary_json: bytes
    completed_at: str


@dataclass(frozen=True, slots=True)
class RunResult:
    """Full run result database model including pickled `SerotypingResult` BLOB."""

    id: int
    run_id: str
    genome_id: str
    summary_json: bytes
    results_blob: bytes
    completed_at: str


# Classes --------------------------------------------------------------------------------------------------------------
class Repository:
    """Database repository manager."""

    _db: aiosqlite.Connection | None = None

    @staticmethod
    def _to_bytes(val: bytes | str) -> bytes:
        return val if isinstance(val, bytes) else val.encode("utf-8")

    @staticmethod
    def _map_run(row: aiosqlite.Row) -> Run:
        return Run(
            row["id"],
            row["user_id"],
            row["species"],
            row["status"],
            row["created_at"],
            row["total_genomes"],
            row["name"],
        )

    @classmethod
    def _map_summary(cls, row: aiosqlite.Row) -> RunSummary:
        return RunSummary(
            row["id"],
            row["run_id"],
            row["genome_id"],
            cls._to_bytes(row["summary_json"]),
            row["completed_at"],
        )

    @classmethod
    def _map_result(cls, row: aiosqlite.Row) -> RunResult:
        return RunResult(
            row["id"],
            row["run_id"],
            row["genome_id"],
            cls._to_bytes(row["summary_json"]),
            bytes(row["results_blob"]),
            row["completed_at"],
        )

    def __init__(self, db_path: str | None = None) -> None:
        """Initialize repository."""
        self.db_path = db_path

    @property
    def db(self) -> aiosqlite.Connection:
        """Database connection."""
        if self._db is None:
            raise RuntimeError("Database connection is not initialized. Call Repository.connect() first.")
        return self._db

    @classmethod
    async def connect(cls, db_path: str) -> None:
        """Connect to database."""
        if cls._db is None:
            cls._db = await aiosqlite.connect(db_path)
            await cls._db.execute("PRAGMA journal_mode=WAL;")
            await cls._db.execute("PRAGMA synchronous=NORMAL;")
            cls._db.row_factory = aiosqlite.Row

    @classmethod
    async def close(cls) -> None:
        """Close database connection."""
        if cls._db:
            await cls._db.close()
            cls._db = None

    async def init_db(self) -> None:
        """Initialize database schema, resetting stale pre-blob `runs`/`run_results` tables while preserving `users`."""
        db = self.db
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                api_key TEXT NOT NULL
            )
        """)

        async with db.execute("PRAGMA table_info(run_results)") as cursor:
            existing_cols = {row["name"] for row in await cursor.fetchall()}

        if existing_cols and not {"summary_json", "results_blob"}.issubset(existing_cols):
            logger.info(
                "Resetting stale run_results/runs tables to binary blob schema (users preserved)",
                existing_columns=sorted(existing_cols),
            )
            await db.execute("DROP TABLE IF EXISTS run_results")
            await db.execute("DROP TABLE IF EXISTS runs")

        await db.execute("""
            CREATE TABLE IF NOT EXISTS runs (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                species TEXT NOT NULL,
                status TEXT NOT NULL,
                created_at TIMESTAMP NOT NULL,
                total_genomes INTEGER DEFAULT 0,
                name TEXT,
                FOREIGN KEY(user_id) REFERENCES users(id)
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS run_results (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                genome_id TEXT NOT NULL,
                summary_json BLOB NOT NULL,
                results_blob BLOB NOT NULL,
                completed_at TIMESTAMP NOT NULL,
                FOREIGN KEY(run_id) REFERENCES runs(id)
            )
        """)
        await db.execute("CREATE INDEX IF NOT EXISTS idx_users_api_key ON users(api_key)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_runs_user_id ON runs(user_id)")
        await db.execute("CREATE INDEX IF NOT EXISTS idx_run_results_run_id ON run_results(run_id)")
        await db.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_run_results_run_genome ON run_results(run_id, genome_id)"
        )
        await db.commit()

    async def create_user(self, user_id: str, api_key: str) -> User:
        """Create a new user."""
        await self.db.execute("INSERT INTO users (id, api_key) VALUES (?, ?)", (user_id, api_key))
        await self.db.commit()
        return User(user_id, api_key)

    async def get_user_by_id(self, user_id: str) -> User | None:
        """Get user by ID."""
        async with self.db.execute("SELECT * FROM users WHERE id = ?", (user_id,)) as cursor:
            row = await cursor.fetchone()
            if row:
                return User(row["id"], row["api_key"])
            return None

    async def get_user_by_api_key(self, api_key: str) -> User | None:
        """Get user by API key."""
        async with self.db.execute("SELECT * FROM users WHERE api_key = ?", (api_key,)) as cursor:
            row = await cursor.fetchone()
            if row:
                return User(row["id"], row["api_key"])
            return None

    async def delete_user_cascade(self, user_id: str) -> None:
        """Delete user and all associated data."""
        await self.db.execute(
            """
            DELETE FROM run_results
            WHERE run_id IN (SELECT id FROM runs WHERE user_id = ?)
        """,
            (user_id,),
        )
        await self.db.execute("DELETE FROM runs WHERE user_id = ?", (user_id,))
        await self.db.execute("DELETE FROM users WHERE id = ?", (user_id,))
        await self.db.commit()

    async def get_all_users(self) -> list[User]:
        """Get all users."""
        async with self.db.execute("SELECT * FROM users") as cursor:
            rows = await cursor.fetchall()
            return [User(row["id"], row["api_key"]) for row in rows]

    async def create_run(self, user_id: str, species: str, total_genomes: int, name: str | None = None) -> Run:
        """Create a new run."""
        run_id = str(uuid.uuid4())
        created_at = datetime.now(UTC).isoformat()
        status = "PENDING"
        await self.db.execute(
            "INSERT INTO runs (id, user_id, species, status, created_at, total_genomes, name) VALUES (?, ?, ?, ?, ?, ?, ?)",  # noqa: E501
            (run_id, user_id, species, status, created_at, total_genomes, name),
        )
        await self.db.commit()
        return Run(run_id, user_id, species, status, created_at, total_genomes, name)

    async def update_run_status(self, run_id: str, status: str) -> None:
        """Update run status."""
        await self.db.execute("UPDATE runs SET status = ? WHERE id = ?", (status, run_id))
        await self.db.commit()

    async def get_run(self, run_id: str) -> Run | None:
        """Get run by ID."""
        async with self.db.execute("SELECT * FROM runs WHERE id = ?", (run_id,)) as cursor:
            row = await cursor.fetchone()
            if row:
                return self._map_run(row)
            return None

    async def get_runs_for_user(self, user_id: str) -> list[Run]:
        """Get runs for user."""
        async with self.db.execute(
            "SELECT * FROM runs WHERE user_id = ? ORDER BY created_at DESC", (user_id,)
        ) as cursor:
            rows = await cursor.fetchall()
            return [self._map_run(row) for row in rows]

    async def add_run_result(
        self,
        run_id: str,
        genome_id: str,
        summary_json: bytes,
        results_blob: bytes,
        completed_at: str,
        *,
        commit: bool = True,
    ) -> None:
        """Insert or replace lightweight summary JSON and pickled `SerotypingResult` BLOB for a genome."""
        await self.db.execute(
            """
            INSERT OR REPLACE INTO run_results (run_id, genome_id, summary_json, results_blob, completed_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run_id, genome_id, summary_json, results_blob, completed_at),
        )
        if commit:
            await self.db.commit()

    async def commit(self) -> None:
        """Flush any batched pending SQLite writes."""
        await self.db.commit()

    async def get_run_summaries(self, run_id: str) -> list[RunSummary]:
        """Fetch lightweight summary rows for a single run without reading `results_blob`."""
        async with self.db.execute(
            "SELECT id, run_id, genome_id, summary_json, completed_at FROM run_results WHERE run_id = ?",
            (run_id,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [self._map_summary(row) for row in rows]

    async def get_all_summaries_for_user(self, user_id: str) -> list[RunSummary]:
        """Fetch time-sorted lightweight summary rows across all runs for a user without reading `results_blob`."""
        async with self.db.execute(
            """
            SELECT rr.id, rr.run_id, rr.genome_id, rr.summary_json, rr.completed_at
            FROM run_results rr
            JOIN runs r ON rr.run_id = r.id
            WHERE r.user_id = ?
            ORDER BY rr.completed_at DESC
            """,
            (user_id,),
        ) as cursor:
            rows = await cursor.fetchall()
            return [self._map_summary(row) for row in rows]

    async def get_all_results_json_for_user(self, user_id: str) -> bytes:
        """Assemble the `/serotype/results` JSON array in a single SQL JOIN without intermediate dataclasses."""
        query = """
            SELECT rr.genome_id, rr.completed_at, rr.run_id, COALESCE(r.name, rr.run_id), r.species, rr.summary_json
            FROM run_results rr
            JOIN runs r ON rr.run_id = r.id
            WHERE r.user_id = ?
            ORDER BY rr.completed_at DESC
        """
        run_suffix_cache: dict[str, bytes] = {}
        json_parts: list[bytes] = []

        async with self.db.execute(query, (user_id,)) as cursor:
            cursor.row_factory = None
            async for row in cursor:
                genome_id, completed_at, run_id, run_name, species, summary_json = row
                suffix = run_suffix_cache.get(run_id)
                if suffix is None:
                    suffix = b',"run_id":%b,"run_name":%b,"species":%b,"databases":' % (
                        dumps(run_id),
                        dumps(run_name),
                        dumps(species),
                    )
                    run_suffix_cache[run_id] = suffix
                summary_bytes = self._to_bytes(summary_json)
                json_parts.append(
                    b'{"genome_id":%b,"completed_at":%b%b%b}'
                    % (dumps(genome_id), dumps(completed_at), suffix, summary_bytes)
                )

        return b"[%b]" % b",".join(json_parts)

    async def get_genome_result_blob(self, run_id: str, genome_id: str) -> bytes | None:
        """Fetch the pickled `results_blob` for a single `(run_id, genome_id)` pair via the composite index."""
        async with self.db.execute(
            "SELECT results_blob FROM run_results WHERE run_id = ? AND genome_id = ?",
            (run_id, genome_id),
        ) as cursor:
            row = await cursor.fetchone()
            return bytes(row["results_blob"]) if row else None

    async def get_run_result_blobs(self, run_id: str, genome_ids: list[str] | None = None) -> list[bytes]:
        """Fetch pickled `results_blob` payloads for selected genomes within a specific run."""
        if genome_ids is not None:
            if not genome_ids:
                return []
            query = """
                SELECT results_blob
                FROM run_results
                WHERE run_id = ? AND genome_id IN (SELECT value FROM json_each(?))
            """
            params: tuple[str, ...] = (run_id, dumps(genome_ids).decode("utf-8"))
        else:
            query = "SELECT results_blob FROM run_results WHERE run_id = ?"
            params = (run_id,)

        async with self.db.execute(query, params) as cursor:
            cursor.row_factory = None
            return [bytes(blob) async for (blob,) in cursor]

    async def iter_result_blobs_for_user(
        self, user_id: str, genome_ids: list[str] | None = None
    ) -> AsyncIterator[bytes | memoryview]:
        """Stream time-sorted pickled `results_blob` payloads one row at a time in O(1) memory."""
        if genome_ids:
            query = """
                SELECT rr.results_blob
                FROM run_results rr
                JOIN runs r ON rr.run_id = r.id
                WHERE r.user_id = ?
                  AND rr.genome_id IN (SELECT value FROM json_each(?))
                ORDER BY rr.completed_at DESC
            """
            params: tuple[str, ...] = (user_id, dumps(genome_ids).decode("utf-8"))
        else:
            query = """
                SELECT rr.results_blob
                FROM run_results rr
                JOIN runs r ON rr.run_id = r.id
                WHERE r.user_id = ?
                ORDER BY rr.completed_at DESC
            """
            params = (user_id,)

        async with self.db.execute(query, params) as cursor:
            cursor.row_factory = None
            async for (blob,) in cursor:
                yield blob

    async def get_result_blobs_for_user(self, user_id: str, genome_ids: list[str] | None = None) -> list[bytes]:
        """Fetch time-sorted pickled `results_blob` payloads for a user, optionally filtered by `genome_ids`."""
        return [bytes(blob) async for blob in self.iter_result_blobs_for_user(user_id, genome_ids)]

    async def get_run_results(self, run_id: str) -> list[RunResult]:
        """Fetch full `RunResult` rows for a run."""
        async with self.db.execute("SELECT * FROM run_results WHERE run_id = ?", (run_id,)) as cursor:
            rows = await cursor.fetchall()
            return [self._map_result(row) for row in rows]

    async def count_run_results(self, run_id: str) -> int:
        """Count results for run."""
        async with self.db.execute("SELECT COUNT(*) FROM run_results WHERE run_id = ?", (run_id,)) as cursor:
            row = await cursor.fetchone()
            return row[0] if row else 0

    async def delete_results(self, user_id: str, genome_ids: list[str]) -> None:
        """Delete results."""
        if not genome_ids:
            return
        placeholders = ",".join("?" for _ in genome_ids)
        query = f"""
            DELETE FROM run_results
            WHERE genome_id IN ({placeholders})
            AND run_id IN (SELECT id FROM runs WHERE user_id = ?)
        """
        params = list(genome_ids) + [user_id]
        await self.db.execute(query, params)
        await self.db.commit()

"""Personal workspace binding and canonical PostgreSQL publication."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime

from atlasrag.domain.enums import ClassificationLevel
from atlasrag.domain.errors import CanonicalDataError
from atlasrag.repositories.postgres.documents import DocumentRepository
from atlasrag.repositories.postgres.domain_security import DomainSecurityRepository
from atlasrag.repositories.postgres.pool import PostgresPool
from atlasrag.repositories.postgres.records import IngestionStatus
from atlasrag.repositories.postgres.records import StoredDocument as AtlasDocument
from psycopg import AsyncConnection, sql
from psycopg.rows import DictRow

from strata.config import StrataConfig, milvus_endpoint
from strata.models import ChunkAnchor, SectionRole, StoredDocument

PERSONAL_DOMAIN = "strata-personal"
PERSONAL_CLASSIFICATION_LEVEL = ClassificationLevel.PUBLIC_INTERNAL
PERSONAL_CLASSIFICATION_RANK = PERSONAL_CLASSIFICATION_LEVEL.classification_rank()
PERSONAL_PRINCIPALS = ("personal",)
PERSONAL_VALID_FROM_TS = 0
PERSONAL_VALID_TO_TS = 253402300799

_SCHEMA = """
CREATE TABLE IF NOT EXISTS strata_personal_workspace (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    docs_root TEXT NOT NULL,
    data_dir TEXT NOT NULL,
    milvus_endpoint TEXT NOT NULL,
    milvus_collection TEXT NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS strata_personal_docs (
    doc_id TEXT PRIMARY KEY,
    file_path TEXT NOT NULL UNIQUE,
    content_sha256 TEXT NOT NULL,
    metadata_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    doc_status TEXT NOT NULL CHECK (doc_status IN ('active', 'draft', 'deprecated', 'superseded')),
    raw_status TEXT NOT NULL,
    version TEXT NOT NULL DEFAULT '',
    applies_to TEXT[] NOT NULL DEFAULT '{}',
    see_also TEXT[] NOT NULL DEFAULT '{}',
    supersedes TEXT[] NOT NULL DEFAULT '{}',
    superseded_by TEXT[] NOT NULL DEFAULT '{}',
    physical_document_id TEXT NOT NULL UNIQUE,
    physical_revision_id TEXT NOT NULL,
    pipeline_fingerprint TEXT NOT NULL,
    published BOOLEAN NOT NULL DEFAULT FALSE,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);

CREATE TABLE IF NOT EXISTS strata_personal_chunks (
    physical_document_id TEXT NOT NULL,
    physical_revision_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    parent_id TEXT,
    chunk_type TEXT NOT NULL CHECK (chunk_type IN ('parent', 'child')),
    section_path TEXT NOT NULL,
    section_role TEXT NOT NULL CHECK (section_role IN ('normative', 'rejected_alternatives')),
    content_sha256 TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    PRIMARY KEY (physical_document_id, physical_revision_id, chunk_id),
    CHECK (line_start >= 1 AND line_start <= line_end),
    CHECK ((chunk_type = 'child') = (parent_id IS NOT NULL))
);
"""

_DOC_COLUMNS = tuple(StoredDocument.model_fields)
_ANCHOR_COLUMNS = tuple(ChunkAnchor.model_fields)
_DOC_UPSERT = sql.SQL("""
    INSERT INTO strata_personal_docs ({columns}) VALUES ({params})
    ON CONFLICT (doc_id) DO UPDATE SET {changes}, updated_at=NOW()
""").format(
    columns=sql.SQL(", ").join(map(sql.Identifier, _DOC_COLUMNS)),
    params=sql.SQL(", ").join(sql.Placeholder(name) for name in _DOC_COLUMNS),
    changes=sql.SQL(", ").join(
        sql.SQL("{0} = EXCLUDED.{0}").format(sql.Identifier(name))
        for name in _DOC_COLUMNS
        if name != "doc_id"
    ),
)
_CHUNK_INSERT = sql.SQL("""
    INSERT INTO strata_personal_chunks
        (physical_document_id, physical_revision_id, {columns})
    VALUES (%s,%s,{params})
""").format(
    columns=sql.SQL(", ").join(map(sql.Identifier, _ANCHOR_COLUMNS)),
    params=sql.SQL(", ").join(sql.Placeholder() for _ in _ANCHOR_COLUMNS),
)
_VISIBLE = """
    JOIN documents AS d ON d.document_id=p.physical_document_id
      AND d.current_revision_id=p.physical_revision_id AND d.ingestion_status='READY'
      AND d.domain_id=%s AND d.classification_rank=%s
"""
_VISIBLE_PARAMS = (PERSONAL_DOMAIN, PERSONAL_CLASSIFICATION_RANK)


async def apply_personal_schema(conn: AsyncConnection[DictRow]) -> None:
    await conn.execute(_SCHEMA)


@asynccontextmanager
async def transaction(pool: PostgresPool) -> AsyncIterator[AsyncConnection[DictRow]]:
    conn = await pool.getconn()
    try:
        async with conn.transaction():
            yield conn
    finally:
        await pool.putconn(conn)


@dataclass(frozen=True)
class WorkspaceBinding:
    docs_root: str
    data_dir: str
    milvus_endpoint: str
    milvus_collection: str

    @classmethod
    def from_config(cls, config: StrataConfig) -> "WorkspaceBinding":
        docs = config.docs_dir.resolve()
        data = config.data_dir.resolve()
        if docs.is_relative_to(data) or any(
            directory.is_relative_to(docs)
            and not any(
                part.startswith(".") for part in directory.relative_to(docs).parts
            )
            for directory in (data, (data / "objects").resolve())
        ):
            raise ValueError(
                "workspace directories overlap; set STRATA_DATA_DIR outside STRATA_DOCS_DIR "
                "or use a hidden subdirectory such as .strata-data"
            )
        return cls(
            str(docs),
            str(data),
            milvus_endpoint(config.milvus_uri),
            config.milvus_collection,
        )

    def check(self, other: "WorkspaceBinding") -> None:
        if self != other:
            raise ValueError(
                "workspace binding differs; use a separate PG database/schema, "
                "STRATA_MILVUS_COLLECTION and STRATA_DATA_DIR"
            )


def is_ready(stored: AtlasDocument | None, revision: str) -> bool:
    return (
        stored is not None
        and stored.ingestion_status is IngestionStatus.READY
        and stored.current_revision_id == revision
        and stored.building_revision_id is None
    )


def security_matches(stored: AtlasDocument | None) -> bool:
    return stored is not None and (
        stored.domain_id,
        stored.classification_rank,
        stored.acl_principals,
    ) == (PERSONAL_DOMAIN, PERSONAL_CLASSIFICATION_RANK, PERSONAL_PRINCIPALS)


def _doc(row: DictRow) -> StoredDocument:
    return StoredDocument.model_validate({name: row[name] for name in _DOC_COLUMNS})


async def _binding(conn: AsyncConnection[DictRow]) -> WorkspaceBinding | None:
    result = await conn.execute(
        "SELECT docs_root, data_dir, milvus_endpoint, milvus_collection "
        "FROM strata_personal_workspace WHERE id=1"
    )
    row = await result.fetchone()
    return WorkspaceBinding(**row) if row is not None else None


async def _put(
    conn: AsyncConnection[DictRow], doc: StoredDocument, *, published: bool
) -> None:
    await conn.execute(
        _DOC_UPSERT, {**doc.model_dump(mode="json"), "published": published}
    )


async def _lock_current(
    conn: AsyncConnection[DictRow], doc: StoredDocument
) -> AtlasDocument:
    d, r = doc.physical_pair
    cursor = await conn.execute(
        "SELECT document_id FROM documents WHERE document_id=%s FOR UPDATE", (d,)
    )
    if await cursor.fetchone() is None:
        raise CanonicalDataError
    stored = await DocumentRepository(conn).get_by_id(d)
    if stored is None or not is_ready(stored, r):
        raise CanonicalDataError
    return stored


class PersonalCatalog:
    def __init__(self, pool: PostgresPool, binding: WorkspaceBinding) -> None:
        self.pool = pool
        self.binding = binding

    async def snapshot(
        self,
    ) -> tuple[WorkspaceBinding | None, tuple[StoredDocument, ...]]:
        async with transaction(self.pool) as conn:
            (tables,) = await (
                await conn.execute(
                    "SELECT to_regclass('strata_personal_workspace') AS binding, "
                    "to_regclass('strata_personal_docs') AS documents"
                )
            ).fetchall()
            bound = await _binding(conn) if tables["binding"] is not None else None
            if bound is not None:
                bound.check(self.binding)
            rows = (
                await (
                    await conn.execute(
                        "SELECT * FROM strata_personal_docs ORDER BY file_path"
                    )
                ).fetchall()
                if tables["documents"] is not None
                else []
            )
        if bound is None and rows:
            raise ValueError("personal documents exist without a workspace binding")
        return bound, tuple(map(_doc, rows))

    async def bind_first(self) -> None:
        async with transaction(self.pool) as conn:
            await conn.execute(
                "INSERT INTO strata_personal_workspace "
                "(id, docs_root, data_dir, milvus_endpoint, milvus_collection) VALUES (1,%s,%s,%s,%s)",
                (
                    self.binding.docs_root,
                    self.binding.data_dir,
                    self.binding.milvus_endpoint,
                    self.binding.milvus_collection,
                ),
            )
            await DomainSecurityRepository(conn).ensure_domain(PERSONAL_DOMAIN)

    async def require_binding(self) -> None:
        async with transaction(self.pool) as conn:
            bound = await _binding(conn)
        if bound is None:
            raise ValueError("workspace has not been ingested")
        bound.check(self.binding)

    async def published(self) -> tuple[StoredDocument, ...]:
        await self.require_binding()
        async with transaction(self.pool) as conn:
            rows = await (
                await conn.execute(
                    sql.SQL(
                        "SELECT p.* FROM strata_personal_docs AS p {} WHERE p.published ORDER BY p.doc_id"
                    ).format(sql.SQL(_VISIBLE)),
                    _VISIBLE_PARAMS,
                )
            ).fetchall()
        return tuple(map(_doc, rows))

    async def anchors(self, pair: tuple[str, str]) -> dict[str, ChunkAnchor]:
        async with transaction(self.pool) as conn:
            rows = await (
                await conn.execute(
                    "SELECT * FROM strata_personal_chunks WHERE physical_document_id=%s AND physical_revision_id=%s",
                    pair,
                )
            ).fetchall()
        return {
            row["chunk_id"]: ChunkAnchor.model_validate(
                {name: row[name] for name in _ANCHOR_COLUMNS}
            )
            for row in rows
        }

    async def visible_anchors(
        self, ids: Sequence[str]
    ) -> dict[str, tuple[StoredDocument, ChunkAnchor]]:
        async with transaction(self.pool) as conn:
            rows = await (
                await conn.execute(
                    sql.SQL("""
                    SELECT p.*, a.chunk_id, a.parent_id, a.chunk_type, a.section_path, a.section_role,
                           a.content_sha256 AS anchor_hash, a.line_start, a.line_end
                    FROM strata_personal_docs AS p {}
                    JOIN strata_personal_chunks AS a USING (physical_document_id, physical_revision_id)
                    WHERE p.published AND a.chunk_id=ANY(%s)
                """).format(sql.SQL(_VISIBLE)),
                    (*_VISIBLE_PARAMS, list(ids)),
                )
            ).fetchall()
        result = {}
        for row in rows:
            anchor = {
                name: row["anchor_hash" if name == "content_sha256" else name]
                for name in _ANCHOR_COLUMNS
            }
            result[row["chunk_id"]] = (_doc(row), ChunkAnchor.model_validate(anchor))
        if len(result) != len(rows):
            raise CanonicalDataError
        return result

    async def literal_children(
        self,
        documents: Sequence[StoredDocument],
        pattern: str,
        roles: tuple[SectionRole, ...],
    ) -> list[DictRow]:
        async with transaction(self.pool) as conn:
            return await (
                await conn.execute(
                    sql.SQL("""
                    SELECT c.chunk_id, c.document_id, c.revision_id, c.parent_id, c.content
                    FROM strata_personal_docs AS p {}
                    JOIN strata_personal_chunks AS a USING (physical_document_id, physical_revision_id)
                    JOIN chunks AS c ON (c.document_id,c.revision_id,c.chunk_id)=
                        (a.physical_document_id,a.physical_revision_id,a.chunk_id)
                    WHERE p.published AND a.chunk_type='child' AND c.chunk_type='TEXT_CHILD'
                      AND a.section_role=ANY(%s) AND c.content ~ %s
                      AND (c.document_id,c.revision_id) IN (SELECT * FROM unnest(%s::text[],%s::text[]))
                """).format(sql.SQL(_VISIBLE)),
                    (
                        *_VISIBLE_PARAMS,
                        list(roles),
                        pattern,
                        [doc.physical_document_id for doc in documents],
                        [doc.physical_revision_id for doc in documents],
                    ),
                )
            ).fetchall()

    async def atlas_document(self, document_id: str) -> AtlasDocument | None:
        async with transaction(self.pool) as conn:
            return await DocumentRepository(conn).get_by_id(document_id)

    async def stage(self, document: StoredDocument) -> None:
        async with transaction(self.pool) as conn:
            await _put(conn, document, published=False)

    async def check_pending(self, document: StoredDocument) -> None:
        async with transaction(self.pool) as conn:
            await _lock_current(conn, document)
            await self._check_side_row(conn, document, published=False)

    async def _check_side_row(
        self, conn: AsyncConnection[DictRow], doc: StoredDocument, *, published: bool
    ) -> None:
        row = await (
            await conn.execute(
                "SELECT * FROM strata_personal_docs WHERE doc_id=%s FOR UPDATE",
                (doc.doc_id,),
            )
        ).fetchone()
        if (
            row is None
            or row["published"] is not published
            or row["file_path"] != doc.file_path
            or (row["physical_document_id"], row["physical_revision_id"])
            != doc.physical_pair
            or row["pipeline_fingerprint"] != doc.pipeline_fingerprint
        ):
            raise CanonicalDataError

    async def update_metadata(self, document: StoredDocument) -> None:
        async with transaction(self.pool) as conn:
            if not security_matches(await _lock_current(conn, document)):
                raise CanonicalDataError
            await self._check_side_row(conn, document, published=True)
            await _put(conn, document, published=True)

    async def publish(
        self, document: StoredDocument, anchors: Sequence[ChunkAnchor]
    ) -> None:
        d, r = document.physical_pair
        async with transaction(self.pool) as conn:
            await _lock_current(conn, document)
            await self._check_side_row(conn, document, published=False)
            await conn.execute(
                "DELETE FROM strata_personal_chunks WHERE physical_document_id=%s AND physical_revision_id<>%s",
                (d, r),
            )
            await conn.execute(
                "DELETE FROM chunks WHERE document_id=%s AND revision_id<>%s", (d, r)
            )
            await conn.execute(
                "DELETE FROM document_elements WHERE document_id=%s AND revision_id<>%s",
                (d, r),
            )
            await conn.execute(
                "DELETE FROM strata_personal_chunks WHERE physical_document_id=%s AND physical_revision_id=%s",
                (d, r),
            )
            async with conn.cursor() as cursor:
                await cursor.executemany(
                    _CHUNK_INSERT,
                    [
                        (d, r, *(getattr(anchor, name) for name in _ANCHOR_COLUMNS))
                        for anchor in anchors
                    ],
                )
            await DocumentRepository(conn).update_security_metadata(
                d,
                domain_id=PERSONAL_DOMAIN,
                classification_rank=PERSONAL_CLASSIFICATION_RANK,
                acl_principals=list(PERSONAL_PRINCIPALS),
                updated_at=datetime.now(UTC),
            )
            await _put(conn, document, published=True)

    async def hide(self, document_id: str) -> None:
        async with transaction(self.pool) as conn:
            await conn.execute(
                "UPDATE strata_personal_docs SET published=FALSE WHERE physical_document_id=%s",
                (document_id,),
            )

    async def purge(self, document_id: str) -> None:
        async with transaction(self.pool) as conn:
            await conn.execute(
                "DELETE FROM strata_personal_chunks WHERE physical_document_id=%s",
                (document_id,),
            )
            await conn.execute(
                "DELETE FROM strata_personal_docs WHERE physical_document_id=%s",
                (document_id,),
            )
            await conn.execute(
                "DELETE FROM chunks WHERE document_id=%s", (document_id,)
            )
            await conn.execute(
                "DELETE FROM document_elements WHERE document_id=%s", (document_id,)
            )
            await conn.execute(
                "DELETE FROM documents WHERE document_id=%s", (document_id,)
            )

"""PostgreSQL facts for the Strata v2-ACL projection."""

from psycopg import AsyncConnection
from psycopg.rows import DictRow

_SCHEMA = """
CREATE TABLE IF NOT EXISTS strata_corpus_state (
    id SMALLINT PRIMARY KEY CHECK (id = 1),
    generation BIGINT NOT NULL DEFAULT 1 CHECK (generation >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS strata_kep_acl (
    doc_id TEXT PRIMARY KEY,
    domain_id TEXT NOT NULL DEFAULT 'strata-sig-apps',
    classification_rank SMALLINT NOT NULL DEFAULT 0
        CHECK (classification_rank BETWEEN 0 AND 3),
    acl_principals TEXT[] NOT NULL DEFAULT '{}',
    acl_version BIGINT NOT NULL DEFAULT 1 CHECK (acl_version >= 1),
    updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
);
CREATE TABLE IF NOT EXISTS strata_content_versions (
    file_path TEXT NOT NULL,
    blob_sha TEXT NOT NULL,
    kep_status TEXT NOT NULL,
    doc_id TEXT NOT NULL REFERENCES strata_kep_acl(doc_id),
    kep_id TEXT NOT NULL,
    physical_document_id TEXT NOT NULL UNIQUE,
    physical_revision_id TEXT NOT NULL,
    pipeline_fingerprint TEXT NOT NULL,
    envelope_valid_from_ts BIGINT NOT NULL,
    envelope_valid_to_ts BIGINT NOT NULL,
    state TEXT NOT NULL DEFAULT 'STAGING' CHECK (state IN ('STAGING', 'READY')),
    PRIMARY KEY (file_path, blob_sha, kep_status),
    UNIQUE (physical_document_id, physical_revision_id),
    UNIQUE (physical_document_id, physical_revision_id,
            doc_id, kep_id, file_path, blob_sha, kep_status),
    UNIQUE (physical_document_id, physical_revision_id, blob_sha),
    CHECK (envelope_valid_from_ts < envelope_valid_to_ts)
);
CREATE TABLE IF NOT EXISTS strata_observations (
    observation_id TEXT PRIMARY KEY,
    snapshot_id TEXT NOT NULL,
    doc_id TEXT NOT NULL,
    kep_id TEXT NOT NULL,
    repo TEXT NOT NULL,
    doc_commit_sha TEXT NOT NULL,
    doc_commit_ts BIGINT NOT NULL,
    file_path TEXT NOT NULL,
    blob_sha TEXT NOT NULL,
    kep_yaml_blob_sha TEXT NOT NULL,
    kep_status TEXT NOT NULL,
    title TEXT NOT NULL,
    stage TEXT NOT NULL,
    latest_milestone TEXT NOT NULL,
    see_also TEXT[] NOT NULL,
    supersedes TEXT[] NOT NULL,
    superseded_by TEXT[] NOT NULL,
    synthetic BOOLEAN NOT NULL DEFAULT FALSE,
    valid_from_ts BIGINT NOT NULL,
    declared_valid_to_ts BIGINT NOT NULL,
    valid_to_ts BIGINT NOT NULL,
    closed_at_ts BIGINT,
    physical_document_id TEXT NOT NULL,
    physical_revision_id TEXT NOT NULL,
    published BOOLEAN NOT NULL DEFAULT FALSE,
    CHECK (valid_from_ts < valid_to_ts AND valid_to_ts <= declared_valid_to_ts),
    CHECK (closed_at_ts IS NULL OR (published AND closed_at_ts = valid_to_ts)),
    FOREIGN KEY (physical_document_id, physical_revision_id,
                 doc_id, kep_id, file_path, blob_sha, kep_status)
        REFERENCES strata_content_versions (physical_document_id, physical_revision_id,
                                           doc_id, kep_id, file_path, blob_sha, kep_status),
    UNIQUE (snapshot_id, doc_id)
);
CREATE INDEX IF NOT EXISTS strata_observation_time
    ON strata_observations (doc_id, valid_from_ts, valid_to_ts) WHERE published;
CREATE TABLE IF NOT EXISTS strata_chunk_provenance (
    physical_document_id TEXT NOT NULL,
    physical_revision_id TEXT NOT NULL,
    chunk_id TEXT NOT NULL,
    parent_id TEXT,
    chunk_type TEXT NOT NULL CHECK (chunk_type IN ('parent', 'child')),
    section_path TEXT NOT NULL,
    section_role TEXT NOT NULL CHECK (section_role IN ('normative', 'rejected_alternatives')),
    blob_sha TEXT NOT NULL,
    line_start INTEGER NOT NULL,
    line_end INTEGER NOT NULL,
    PRIMARY KEY (physical_document_id, physical_revision_id, chunk_id),
    FOREIGN KEY (physical_document_id, physical_revision_id, blob_sha)
        REFERENCES strata_content_versions (physical_document_id, physical_revision_id, blob_sha),
    CHECK (line_start >= 1 AND line_start <= line_end),
    CHECK ((chunk_type = 'child') = (parent_id IS NOT NULL))
);
INSERT INTO strata_corpus_state (id, generation) VALUES (1, 1)
ON CONFLICT (id) DO NOTHING;
"""


async def apply_strata_schema(conn: AsyncConnection[DictRow]) -> None:
    """Create the side tables inside the caller's transaction."""
    # PostgreSQL CREATE IF NOT EXISTS alone does not serialize concurrent creation.
    await conn.execute("SELECT pg_advisory_xact_lock(%s)", (0x5354524154410001,))
    await conn.execute(_SCHEMA)

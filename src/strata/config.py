"""Trusted host settings for the Strata read pipeline."""

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal, Self

from pydantic import Field, SecretStr, field_validator, model_validator

from strata.models import (
    FrozenModel,
    FrozenSnapshotManifest,
    GitSha,
    Nonblank,
    Timestamp,
    parse_milestone_version,
)

_MANIFEST = Path("data/snapshots/manifest.json")
_PROBE_MAP = Path("data/probe_map.yaml")


class TargetSnapshotContext(FrozenModel):
    repo: Nonblank
    tag: Nonblank | None = None
    commit_sha: GitSha
    commit_ts: Timestamp
    version: Nonblank

    @model_validator(mode="after")
    def check_version(self) -> Self:
        if parse_milestone_version(self.version) is None:
            raise ValueError("invalid target version")
        return self


class StrataConfig(FrozenModel):
    token_budget: Annotated[int, Field(ge=1)] = 1800
    rerank_min_score: Annotated[float, Field(ge=0, le=1)] = 0.35
    include_alternatives: bool = True
    enable_llm_router: bool = False
    enable_llm_verifier: bool = False
    llm_base_url: str | None = None
    llm_api_key: SecretStr | None = None
    llm_model: str | None = None
    llm_timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 4.0
    snapshot_manifest: Path = _MANIFEST
    probe_map_path: Path = _PROBE_MAP
    jwt_secret: SecretStr
    jwt_issuer: Nonblank = "strata-local"
    jwt_audience: Nonblank = "strata-mcp"
    jwt_clock_skew_sec: Literal[0] = 0
    jwt_max_ttl_sec: Annotated[int, Field(ge=1, le=86400)] = 3600
    target: TargetSnapshotContext
    postgres_dsn: Nonblank = Field(repr=False)
    milvus_uri: Nonblank = "http://127.0.0.1:29530"
    redis_url: Nonblank = "redis://127.0.0.1:16379/0"
    embedding_device: Nonblank = "cuda"
    reranker_device: Nonblank = "cuda"
    evidence_cache_enabled: bool = True
    evidence_cache_ttl_sec: Annotated[int, Field(ge=1, le=86400)] = 300
    cache_recovery_interval_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = (
        10.0
    )
    cache_redis_timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 2.0
    mcp_host: Nonblank = "127.0.0.1"
    mcp_port: Annotated[int, Field(ge=1, le=65535)] = 8080
    mcp_mount_path: Nonblank = "/mcp"
    mcp_allowed_hosts: tuple[Nonblank, ...] = ("127.0.0.1:*", "localhost:*")
    mcp_allowed_origins: tuple[Nonblank, ...] = (
        "http://127.0.0.1:*",
        "http://localhost:*",
    )
    mcp_max_request_bytes: Annotated[int, Field(ge=1024, le=1_048_576)] = 65_536
    mcp_max_response_bytes: Annotated[int, Field(ge=1024, le=33_554_432)] = 1_048_576
    mcp_send_timeout_sec: Annotated[float, Field(gt=0, allow_inf_nan=False)] = 5.0

    @field_validator("mcp_mount_path")
    @classmethod
    def check_mount_path(cls, path: str) -> str:
        if not path.startswith("/") or path in {"/", "/healthz"}:
            raise ValueError("invalid MCP mount path")
        return path

    @field_validator("mcp_allowed_hosts", "mcp_allowed_origins", mode="before")
    @classmethod
    def split_allowlist(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(item.strip() for item in value.split(","))
        return value


def load_strata_config(
    environ: Mapping[str, str] | None = None, *, workspace: Path | None = None
) -> StrataConfig:
    env = os.environ if environ is None else environ
    root = Path.cwd() if workspace is None else workspace.resolve()
    manifest_path = root / env.get("STRATA_SNAPSHOT_MANIFEST", str(_MANIFEST))
    manifest = FrozenSnapshotManifest.model_validate_json(manifest_path.read_bytes())
    frozen = manifest.default_target_code
    commit = env.get("STRATA_TARGET_COMMIT", frozen.commit_sha)
    repo = env.get("STRATA_TARGET_REPO", frozen.repo)
    same_target = (repo, commit) == (frozen.repo, frozen.commit_sha)
    if not same_target:
        missing = {
            "STRATA_TARGET_COMMIT",
            "STRATA_TARGET_COMMIT_TS",
            "STRATA_TARGET_VERSION",
        } - env.keys()
        if missing:
            raise ValueError("target change requires " + ", ".join(sorted(missing)))
    target = TargetSnapshotContext(
        repo=repo,
        tag=frozen.tag if same_target else None,
        commit_sha=commit,
        commit_ts=int(env.get("STRATA_TARGET_COMMIT_TS", str(frozen.commit_ts))),
        version=env.get("STRATA_TARGET_VERSION", frozen.version),
    )
    values: dict[str, object] = {
        name: env[key]
        for name in StrataConfig.model_fields
        if (key := f"STRATA_{name.upper()}") in env
        and name
        not in {"target", "snapshot_manifest", "probe_map_path", "jwt_clock_skew_sec"}
    }
    return StrataConfig.model_validate(
        dict(
            values,
            target=target,
            snapshot_manifest=manifest_path,
            probe_map_path=root / env.get("STRATA_PROBE_MAP_PATH", str(_PROBE_MAP)),
            jwt_clock_skew_sec=int(env.get("STRATA_JWT_CLOCK_SKEW_SEC", "0")),
        )
    )

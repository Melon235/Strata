"""Configuration shared by the offline CLI and the MCP transports."""

import os
import re
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import Field, field_validator

from strata.models import FrozenModel, Nonblank, PathPattern

LoopbackHost = Literal["127.0.0.1", "localhost", "::1"]


class StrataConfig(FrozenModel):
    postgres_dsn: Nonblank = Field(
        default="postgresql://strata:strata@127.0.0.1:15432/strata", repr=False
    )
    milvus_uri: Nonblank = Field(default="http://127.0.0.1:29530", repr=False)
    milvus_collection: Annotated[
        str, Field(pattern=r"^[a-zA-Z_][a-zA-Z0-9_]{0,254}$")
    ] = "strata_personal"
    docs_dir: Path = Path("docs")
    data_dir: Path = Path(".strata-data")
    probe_map_path: Path | None = None
    exclude_globs: tuple[PathPattern, ...] = ()
    token_budget: Annotated[int, Field(ge=100, le=16000)] = 1800
    rerank_min_score: Annotated[float, Field(ge=0, le=1)] = 0.35
    include_alternatives: bool = True
    embedding_device: Nonblank = "cuda"
    reranker_device: Nonblank = "cuda"
    mcp_host: LoopbackHost = "127.0.0.1"
    mcp_port: Annotated[int, Field(ge=1, le=65535)] = 8080
    mcp_mount_path: Nonblank = "/mcp"
    mcp_allowed_hosts: tuple[Nonblank, ...] = ("127.0.0.1:*", "localhost:*", "[::1]:*")
    mcp_allowed_origins: tuple[Nonblank, ...] = (
        "http://127.0.0.1:*",
        "http://localhost:*",
        "http://[::1]:*",
    )
    mcp_max_request_bytes: Annotated[int, Field(ge=1024, le=1_048_576)] = 65_536
    mcp_max_response_bytes: Annotated[int, Field(ge=1024, le=33_554_432)] = 1_048_576

    @field_validator("reranker_device")
    @classmethod
    def require_cuda(cls, value: str) -> str:
        if not re.fullmatch(r"cuda(?::[0-9]+)?", value):
            raise ValueError("BGE reranking requires a CUDA device (cuda or cuda:N)")
        return value

    @field_validator("mcp_mount_path")
    @classmethod
    def check_mount_path(cls, path: str) -> str:
        if not path.startswith("/") or path in {"/", "/healthz"}:
            raise ValueError("invalid MCP mount path")
        return path

    @field_validator(
        "mcp_allowed_hosts", "mcp_allowed_origins", "exclude_globs", mode="before"
    )
    @classmethod
    def split_csv(cls, value: object) -> object:
        if isinstance(value, str):
            return tuple(item.strip() for item in value.split(",")) if value else ()
        return value

    @field_validator("milvus_uri")
    @classmethod
    def check_milvus_uri(cls, uri: str) -> str:
        milvus_endpoint(uri)
        return uri


def milvus_endpoint(uri: str) -> str:
    parsed = urlsplit(uri)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        raise ValueError("Milvus URI must name an HTTP or HTTPS endpoint")
    if parsed.path not in ("", "/") or parsed.query or parsed.fragment:
        raise ValueError(
            "Milvus URI must be an endpoint without a database path or query"
        )
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port or (443 if parsed.scheme == "https" else 19530)
    return f"{parsed.scheme.lower()}://{host}:{port}"


def load_config(
    environ: Mapping[str, str] | None = None, **overrides: object
) -> StrataConfig:
    env = os.environ if environ is None else environ
    values: dict[str, object] = {
        name: env[key]
        for name in StrataConfig.model_fields
        if (key := f"STRATA_{name.upper()}") in env
    }
    values.update(
        {name: value for name, value in overrides.items() if value is not None}
    )
    return StrataConfig.model_validate(values)

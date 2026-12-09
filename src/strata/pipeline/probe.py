"""Resolve static path matches against authoritative, current PG metadata."""

from contextlib import AsyncExitStack
from pathlib import Path

import yaml  # type: ignore[import-untyped]
from pydantic import field_validator

from strata.adapters.atlasrag_adapter import AtlasRagAdapter
from strata.auth import StrataAuthenticator
from strata.config import TargetSnapshotContext
from strata.models import (
    FrozenModel,
    KepId,
    Nonblank,
    ProbeConstraintItem,
    ProbeDesignConstraintsRequest,
    ProbeDesignConstraintsResponse,
    ProbeExecution,
    is_active_kep,
    normalize_relative_posix_path,
    unique_dependencies,
)


class ProbeMapping(FrozenModel):
    path_prefixes: tuple[Nonblank, ...]
    kep_ids: tuple[KepId, ...]
    rationale: Nonblank

    @field_validator("path_prefixes")
    @classmethod
    def normalize_prefixes(cls, prefixes: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(
            normalize_relative_posix_path(prefix.removesuffix("/"))
            + ("/" if prefix.endswith("/") else "")
            for prefix in prefixes
        )


class ProbeMap(FrozenModel):
    mappings: tuple[ProbeMapping, ...]

    def match_paths(self, file_paths: tuple[str, ...]) -> dict[str, tuple[str, ...]]:
        matched: dict[str, set[str]] = {}
        for path in file_paths:
            for mapping in self.mappings:
                if any(
                    path.startswith(prefix)
                    if prefix.endswith("/")
                    else path == prefix or path.startswith(prefix + "/")
                    for prefix in mapping.path_prefixes
                ):
                    for doc_id in mapping.kep_ids:
                        matched.setdefault(doc_id, set()).add(path)
        return {
            doc_id: tuple(sorted(paths)) for doc_id, paths in sorted(matched.items())
        }


def load_probe_map(path: Path) -> ProbeMap:
    return ProbeMap.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))


async def probe_design_constraints_with_receipt(
    adapter: AtlasRagAdapter,
    authenticator: StrataAuthenticator,
    target: TargetSnapshotContext,
    probe_map: ProbeMap,
    authorization_header: str | None,
    request: ProbeDesignConstraintsRequest,
    *,
    publication: AsyncExitStack | None = None,
) -> ProbeExecution:
    try:
        request = ProbeDesignConstraintsRequest.model_validate(request)
        principal = await authenticator.authenticate(authorization_header)
        ctx = await adapter.open_read_context(
            principal, authenticator.resolve_scope(principal), target
        )
        matched = probe_map.match_paths(request.file_paths)
        metadata = await adapter.probe_metadata(ctx, tuple(matched)) if matched else ()
        dependencies = unique_dependencies(record.dependency for record in metadata)
        constraints = tuple(
            ProbeConstraintItem(
                kep_id=rec.doc_id,
                title=rec.title,
                stage=rec.stage,
                latest_milestone=rec.latest_milestone,
                matched_paths=matched[rec.doc_id],
            )
            for rec in sorted(metadata, key=lambda item: item.doc_id)
            if is_active_kep(
                kep_status=rec.kep_status,
                latest_milestone=rec.latest_milestone,
                target_version=ctx.target.version,
                is_superseded=rec.is_superseded,
            )
        )
        receipt = ProbeExecution(
            response=ProbeDesignConstraintsResponse(
                status="OK", target_commit=target.commit_sha, constraints=constraints
            ),
            dependencies=dependencies,
            stamp=ctx.stamp(),
        )
        await adapter.revalidate_before_publication(
            ctx, dependencies=dependencies, publication=publication
        )
        return receipt
    except Exception:  # noqa: BLE001 - the tool boundary returns only a safe status on failure.
        return ProbeExecution(
            response=ProbeDesignConstraintsResponse(
                status="AUTH_OR_SERVICE_ERROR", target_commit=target.commit_sha
            ),
            dependencies=(),
        )

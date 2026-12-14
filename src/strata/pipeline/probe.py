"""Match explicit project path patterns against current PG metadata."""

from pathlib import Path

import yaml  # type: ignore[import-untyped]

from strata.ingestion.schema import PersonalCatalog
from strata.models import (
    FrozenModel,
    Nonblank,
    PathPattern,
    ProbeConstraintItem,
    ProbeDesignConstraintsRequest,
    ProbeDesignConstraintsResponse,
    StrataStatus,
)
from strata.paths import matches_path


class ProbeMapping(FrozenModel):
    paths: tuple[PathPattern, ...]
    doc_ids: tuple[Nonblank, ...]


class ProbeMap(FrozenModel):
    mappings: tuple[ProbeMapping, ...]


async def probe(
    catalog: PersonalCatalog,
    request: ProbeDesignConstraintsRequest,
    map_path: Path | None,
) -> ProbeDesignConstraintsResponse:
    rules = (
        ProbeMap.model_validate(
            yaml.safe_load(map_path.read_text(encoding="utf-8"))
        ).mappings
        if map_path is not None
        else ()
    )
    constraints = []
    for doc in await catalog.published():
        if not doc.is_current:
            continue
        patterns = (
            *doc.applies_to,
            *(
                path
                for rule in rules
                if doc.doc_id in rule.doc_ids
                for path in rule.paths
            ),
        )
        matched = tuple(
            dict.fromkeys(
                path
                for path in request.file_paths
                if any(matches_path(pattern, path) for pattern in patterns)
            )
        )
        if matched:
            constraints.append(
                ProbeConstraintItem(
                    doc_id=doc.doc_id,
                    title=doc.title,
                    file_path=doc.file_path,
                    doc_status=doc.doc_status,
                    version=doc.version,
                    matched_paths=matched,
                )
            )
    return ProbeDesignConstraintsResponse(
        status=StrataStatus.OK, constraints=tuple(constraints)
    )

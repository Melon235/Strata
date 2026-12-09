"""Authenticate callers and bind their effective scope to a trusted cut."""

from collections.abc import Callable
from time import time

from atlasrag.domain.mcp import (
    EffectiveAuthorizationScope,
    McpReasonCode,
    McpScopeDeniedError,
    PrincipalContext,
    compute_acl_scope_hash,
)
from atlasrag.mcp.auth import JwtPrincipalResolver, McpAuthenticationError
from atlasrag.mcp.config import McpAuthMode, McpConfig

from strata.config import StrataConfig, TargetSnapshotContext
from strata.models import (
    KEP_DOMAIN,
    DisplayPolicy,
    FrozenModel,
    QueryMode,
    ReadContextStamp,
)


class ReadContext(FrozenModel):
    principal: PrincipalContext
    scope: EffectiveAuthorizationScope
    target: TargetSnapshotContext
    epochs: tuple[tuple[str, int], ...]
    corpus_generation: int

    @property
    def epochs_map(self) -> dict[str, int]:
        return dict(self.epochs)

    def stamp(
        self,
        *,
        request_mode: QueryMode | None = None,
        display_policy: DisplayPolicy | None = None,
    ) -> ReadContextStamp:
        return ReadContextStamp(
            scope_hash=self.scope.scope_hash,
            target_commit=self.target.commit_sha,
            target_commit_ts=self.target.commit_ts,
            target_version=self.target.version,
            epochs=self.epochs,
            corpus_generation=self.corpus_generation,
            request_mode=request_mode,
            display_policy=display_policy,
        )


class StrataAuthenticator:
    def __init__(
        self, config: StrataConfig, *, clock: Callable[[], float] = time
    ) -> None:
        self._clock = clock
        self._resolver = JwtPrincipalResolver(
            McpConfig(
                enabled=True,
                auth_mode=McpAuthMode.HS256_SHARED_SECRET,
                issuer=config.jwt_issuer,
                audience=config.jwt_audience,
                hs256_secret=config.jwt_secret,
                clock_skew_seconds=0,
                max_token_ttl_seconds=config.jwt_max_ttl_sec,
            )
        )

    async def authenticate(
        self, authorization_header: str | None, *, now_epoch: int | None = None
    ) -> PrincipalContext:
        now = self._clock() if now_epoch is None else now_epoch
        principal = await self._resolver.resolve(
            authorization_header, now_epoch=int(now)
        )
        self.require_not_expired(principal, now=now)
        return principal

    @staticmethod
    def resolve_scope(principal: PrincipalContext) -> EffectiveAuthorizationScope:
        if KEP_DOMAIN not in principal.authorized_domains:
            raise McpScopeDeniedError(
                McpReasonCode.AUTHORIZATION_DENIED, "Authorization denied."
            )
        return EffectiveAuthorizationScope(
            principal_id=principal.principal_id,
            effective_domains=(KEP_DOMAIN,),
            classification_ceiling=principal.classification_ceiling,
            acl_principals=principal.acl_principals,
            scope_hash=compute_acl_scope_hash(
                (KEP_DOMAIN,),
                principal.classification_ceiling,
                principal.acl_principals,
            ),
        )

    def require_not_expired(
        self, principal: PrincipalContext, *, now: float | None = None
    ) -> None:
        current = self._clock() if now is None else now
        if not current < principal.expires_at_epoch_seconds:
            raise McpAuthenticationError("Bearer token has expired.")

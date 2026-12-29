"""Control surface for dev servers in an already-open workspace."""

from __future__ import annotations

from typing import Literal, Protocol, runtime_checkable

from pydantic import BaseModel


class Preview(BaseModel):
    id: str
    state: Literal["starting", "ready", "stopped", "expired", "error"]
    reason: str | None = None
    port: int


class PreviewLimits(BaseModel):
    connections: int = 16
    header_bytes: int = 16384
    body_bytes: int = 8388608
    lifetime_seconds: int = 1800


class PreviewCapabilities(BaseModel):
    supported: bool
    reason: str | None = None
    allowed_ports: tuple[int, ...] = ()
    limits: PreviewLimits | None = None


@runtime_checkable
class SupportsPreviews(Protocol):
    async def preview_capabilities(self) -> PreviewCapabilities: ...
    async def register_preview(self, port: int) -> Preview: ...
    async def list_previews(self) -> list[Preview]: ...
    async def inspect_preview(self, preview_id: str) -> Preview: ...
    async def close_preview(self, preview_id: str) -> None: ...

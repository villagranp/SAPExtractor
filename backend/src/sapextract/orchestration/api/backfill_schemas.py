"""Esquemas de la carga inicial por tramos (ADR 0008 §9)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from sapextract.orchestration.application.backfill_service import BackfillView
from sapextract.orchestration.domain.backfill import (
    DEFAULT_PARALLEL,
    MAX_PARALLEL,
    BackfillStatus,
    LoadStrategy,
    SliceDef,
    SliceStatus,
)
from sapextract.orchestration.infrastructure.models import BackfillSlice


class DimensionBody(BaseModel):
    field: str = Field(min_length=1, max_length=120)
    kind: Literal["range", "values"]
    start: int | None = Field(None, description="Rango: primer valor (incluido)")
    end: int | None = Field(None, description="Rango: último valor (incluido)")
    step: int | None = Field(None, ge=1, description="Rango: cuántos valores entran en un tramo")
    width: int | None = Field(
        None, ge=1, le=20, description="Rango: relleno con ceros (NUMC, p. ej. POPER = 3)"
    )
    values: list[str] | None = Field(None, max_length=500, description="Lista de valores")


class PartitionSpecBody(BaseModel):
    dimensions: list[DimensionBody] = Field(min_length=1, max_length=2)

    def to_raw(self) -> dict[str, Any]:
        return {"dimensions": [d.model_dump(exclude_none=True) for d in self.dimensions]}


class BackfillPreviewRequest(BaseModel):
    spec: PartitionSpecBody


class BackfillStartRequest(BaseModel):
    spec: PartitionSpecBody
    parallel: int = Field(DEFAULT_PARALLEL, ge=1, le=MAX_PARALLEL)
    load_strategy: LoadStrategy = LoadStrategy.UPSERT
    values_complete: bool = Field(
        False, description="Confirma que una lista de valores incluye todos los posibles"
    )


class BackfillCancelRequest(BaseModel):
    reason: str = Field(min_length=5, max_length=500)


class FilterConditionResponse(BaseModel):
    field: str
    op: str
    value: str | int | float | bool


class SlicePreviewResponse(BaseModel):
    seq: int
    label: str
    filters: list[FilterConditionResponse]

    @classmethod
    def of(cls, piece: SliceDef) -> SlicePreviewResponse:
        return cls(
            seq=piece.seq,
            label=piece.label,
            filters=[FilterConditionResponse(**f) for f in piece.filters()],
        )


class BackfillPreviewResponse(BaseModel):
    total: int
    slices: list[SlicePreviewResponse] = Field(description="Los primeros 200 tramos")


class BackfillSliceResponse(BaseModel):
    id: uuid.UUID
    seq: int
    label: str
    filters: list[FilterConditionResponse]
    status: SliceStatus
    run_id: uuid.UUID | None
    rows_loaded: int | None
    error_code: str | None
    finished_at: datetime | None

    @classmethod
    def of(cls, piece: BackfillSlice) -> BackfillSliceResponse:
        return cls(
            id=piece.id,
            seq=piece.seq,
            label=piece.label,
            filters=[FilterConditionResponse(**f) for f in piece.filters],
            status=SliceStatus(piece.status),
            run_id=piece.run_id,
            rows_loaded=piece.rows_loaded,
            error_code=piece.error_code,
            finished_at=piece.finished_at,
        )


class BackfillResponse(BaseModel):
    id: uuid.UUID
    pipeline_id: uuid.UUID
    status: BackfillStatus
    generation: int | None
    parallel: int
    load_strategy: LoadStrategy
    partition_spec: dict[str, Any]
    anchor_run_id: uuid.UUID | None
    slices_total: int
    slices_done: int
    slices_failed: int
    slices_pending: int
    slices_live: int
    rows_loaded: int
    rows_per_second: float | None
    error_message: str | None
    created_by: str | None
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None

    @classmethod
    def of(cls, view: BackfillView) -> BackfillResponse:
        b = view.backfill
        return cls(
            id=b.id,
            pipeline_id=b.pipeline_id,
            status=BackfillStatus(b.status),
            generation=b.generation,
            parallel=b.parallel,
            load_strategy=LoadStrategy(b.load_strategy),
            partition_spec=b.partition_spec,
            anchor_run_id=b.anchor_run_id,
            slices_total=b.slices_total,
            slices_done=b.slices_done,
            slices_failed=b.slices_failed,
            slices_pending=view.slices_pending,
            slices_live=view.slices_live,
            rows_loaded=b.rows_loaded,
            rows_per_second=view.rows_per_second,
            error_message=b.error_message,
            created_by=b.created_by,
            created_at=b.created_at,
            started_at=b.started_at,
            finished_at=b.finished_at,
        )

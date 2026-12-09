"""Endpoints de la carga inicial por tramos (ADR 0008 §9)."""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Query, status

from sapextract.audit.api.openapi import audited, not_audited
from sapextract.core.dependencies import SessionDep
from sapextract.core.pagination import Page
from sapextract.identity.api.deps import RequestInfoDep, require_permission
from sapextract.identity.domain.model import Principal
from sapextract.orchestration.api.backfill_schemas import (
    BackfillCancelRequest,
    BackfillPreviewRequest,
    BackfillPreviewResponse,
    BackfillResponse,
    BackfillSliceResponse,
    BackfillStartRequest,
    SlicePreviewResponse,
)
from sapextract.orchestration.api.routes import Paging, Reader, Runner, ToolkitDep
from sapextract.orchestration.application.backfill_service import (
    BackfillRequest,
    BackfillService,
)
from sapextract.orchestration.domain.backfill import SliceStatus

DeltaResetter = Annotated[Principal, Depends(require_permission("pipeline:reset_delta"))]
PREVIEW_LIMIT = 200

router = APIRouter(prefix="/pipelines/{pipeline_id}/backfill", tags=["Pipelines"])


@router.post(
    "/preview",
    response_model=BackfillPreviewResponse,
    summary="Tramos que generaría una especificación, sin guardar",
    openapi_extra=not_audited("Solo calcula los tramos; no guarda ni llama a SAP"),
)
def preview_backfill(
    pipeline_id: uuid.UUID,
    body: BackfillPreviewRequest,
    _: Runner,
    session: SessionDep,
    toolkit: ToolkitDep,
) -> BackfillPreviewResponse:
    slices = BackfillService(session, toolkit).preview(pipeline_id, body.spec.to_raw())
    return BackfillPreviewResponse(
        total=len(slices), slices=[SlicePreviewResponse.of(s) for s in slices[:PREVIEW_LIMIT]]
    )


@router.post(
    "",
    response_model=BackfillResponse,
    status_code=status.HTTP_201_CREATED,
    summary="Iniciar la carga inicial por tramos (abre la suscripción sin datos)",
    openapi_extra=audited("backfill.started"),
)
def start_backfill(
    pipeline_id: uuid.UUID,
    body: BackfillStartRequest,
    actor: Runner,
    session: SessionDep,
    toolkit: ToolkitDep,
    info: RequestInfoDep,
) -> BackfillResponse:
    request = BackfillRequest(
        spec=body.spec.to_raw(),
        parallel=body.parallel,
        load_strategy=body.load_strategy,
        values_complete=body.values_complete,
    )
    view = BackfillService(session, toolkit).start(pipeline_id, request, actor, info)
    return BackfillResponse.of(view)


@router.get("", response_model=BackfillResponse, summary="Última carga por tramos del pipeline")
def get_backfill(
    pipeline_id: uuid.UUID, _: Reader, session: SessionDep, toolkit: ToolkitDep
) -> BackfillResponse:
    return BackfillResponse.of(BackfillService(session, toolkit).view(pipeline_id))


@router.get(
    "/slices",
    response_model=Page[BackfillSliceResponse],
    summary="Tramos de la última carga por tramos",
)
def list_slices(
    pipeline_id: uuid.UUID,
    _: Reader,
    session: SessionDep,
    toolkit: ToolkitDep,
    page: Paging,
    status_filter: Annotated[SliceStatus | None, Query(alias="status")] = None,
) -> Page[BackfillSliceResponse]:
    items, total = BackfillService(session, toolkit).slices(pipeline_id, status_filter, page)
    return Page[BackfillSliceResponse].of([BackfillSliceResponse.of(s) for s in items], total, page)


@router.post(
    "/pause",
    response_model=BackfillResponse,
    summary="Pausar: no encola tramos nuevos; los que están en curso terminan",
    openapi_extra=audited("backfill.paused"),
)
def pause_backfill(
    pipeline_id: uuid.UUID,
    actor: Runner,
    session: SessionDep,
    toolkit: ToolkitDep,
    info: RequestInfoDep,
) -> BackfillResponse:
    return BackfillResponse.of(BackfillService(session, toolkit).pause(pipeline_id, actor, info))


@router.post(
    "/resume",
    response_model=BackfillResponse,
    summary="Reanudar una carga por tramos en pausa",
    openapi_extra=audited("backfill.resumed"),
)
def resume_backfill(
    pipeline_id: uuid.UUID,
    actor: Runner,
    session: SessionDep,
    toolkit: ToolkitDep,
    info: RequestInfoDep,
) -> BackfillResponse:
    return BackfillResponse.of(BackfillService(session, toolkit).resume(pipeline_id, actor, info))


@router.post(
    "/retry-failed",
    response_model=BackfillResponse,
    summary="Reintentar los tramos fallidos (cada tramo repite su mismo lote)",
    openapi_extra=audited("backfill.slices_retried"),
)
def retry_failed_slices(
    pipeline_id: uuid.UUID,
    actor: Runner,
    session: SessionDep,
    toolkit: ToolkitDep,
    info: RequestInfoDep,
) -> BackfillResponse:
    return BackfillResponse.of(
        BackfillService(session, toolkit).retry_failed(pipeline_id, actor, info)
    )


@router.post(
    "/cancel",
    response_model=BackfillResponse,
    summary="Cancelar: los tramos cargados se quedan; el delta sigue retenido hasta reinicializar",
    openapi_extra=audited("backfill.cancelled"),
)
def cancel_backfill(
    pipeline_id: uuid.UUID,
    body: BackfillCancelRequest,
    actor: DeltaResetter,
    session: SessionDep,
    toolkit: ToolkitDep,
    info: RequestInfoDep,
) -> BackfillResponse:
    view = BackfillService(session, toolkit).cancel(pipeline_id, body.reason, actor, info)
    return BackfillResponse.of(view)

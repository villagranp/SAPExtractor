"""Carga inicial por tramos (ADR 0008): alta, vista y acciones del usuario.

El avance (encolar tramos, cerrar la carga) lo hace el scheduler con ``BackfillDriver``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from sapextract.audit.domain.model import AuditEntry, RequestInfo
from sapextract.core.exceptions import BusinessRuleError, ConflictError, FieldIssue, NotFoundError
from sapextract.core.pagination import PageParams
from sapextract.dataflow.domain.batch import LoadMode, RunMode
from sapextract.destinations.domain.model import DestinationType
from sapextract.destinations.infrastructure.models import Destination
from sapextract.identity.domain.model import Principal
from sapextract.orchestration.application.backfill_driver import sync
from sapextract.orchestration.application.lifecycle import enqueue_run, live_run
from sapextract.orchestration.application.pipeline_service import PipelineService
from sapextract.orchestration.application.toolkit import OrchestrationToolkit
from sapextract.orchestration.domain.backfill import (
    DEFAULT_PARALLEL,
    LIVE_SLICE_STATUSES,
    OPEN_STATUSES,
    BackfillStatus,
    DimensionKind,
    LoadStrategy,
    SliceDef,
    SliceStatus,
    check_parallel,
    parse_spec,
)
from sapextract.orchestration.domain.model import (
    MANUAL_PRIORITY,
    ExtractionMode,
    PipelineStatus,
    RunStatus,
    RunTrigger,
)
from sapextract.orchestration.infrastructure.models import Backfill, BackfillSlice, Pipeline, Run
from sapextract.orchestration.infrastructure.queue import notify_queued
from sapextract.sources.domain.filters import FilterCondition
from sapextract.sources.domain.model import DeltaSemantics
from sapextract.sources.infrastructure.models import Source

SUPPORTED_DESTINATIONS = frozenset(
    {DestinationType.SNOWFLAKE.value, DestinationType.SQLSERVER.value}
)


@dataclass(frozen=True, kw_only=True)
class BackfillRequest:
    spec: dict[str, Any]
    parallel: int = DEFAULT_PARALLEL
    load_strategy: LoadStrategy = LoadStrategy.UPSERT
    values_complete: bool = False  # una lista de valores no tiene tramo de cierre


@dataclass(frozen=True)
class BackfillView:
    backfill: Backfill
    slices_pending: int
    slices_live: int
    rows_per_second: float | None


def _not_supported(message: str, fieldname: str = "pipeline") -> BusinessRuleError:
    code = "SX-BACKFILL-NOT-SUPPORTED"
    return BusinessRuleError(message, code=code, errors=[FieldIssue(fieldname, message, code)])


class BackfillService:
    def __init__(self, session: Session, toolkit: OrchestrationToolkit) -> None:
        self.session = session
        self.tk = toolkit
        self.pipelines = PipelineService(session, toolkit)

    # -------------------------------------------------------------- tramos
    def preview(self, pipeline_id: uuid.UUID, raw_spec: dict[str, Any]) -> list[SliceDef]:
        """Tramos que generaría la especificación, validados contra el esquema del origen."""
        pipeline = self.pipelines.get(pipeline_id)
        spec = parse_spec(raw_spec)
        slices = spec.slices()
        self._check_fields(pipeline, slices)
        return slices

    def _check_fields(self, pipeline: Pipeline, slices: list[SliceDef]) -> None:
        # Basta un tramo por forma de condición: misma columna y mismo tipo de literal.
        seen: set[tuple[str, str]] = set()
        sample: list[FilterCondition] = []
        for piece in slices:
            for cond in piece.conditions:
                key = (cond.field, cond.op.value)
                if key not in seen:
                    seen.add(key)
                    sample.append(cond)
        if not sample:  # pragma: no cover - siempre hay al menos un tramo
            return
        self.pipelines.check_slice_filters(pipeline, sample)

    # -------------------------------------------------------------- alta
    def start(
        self,
        pipeline_id: uuid.UUID,
        request_body: BackfillRequest,
        actor: Principal,
        request: RequestInfo,
    ) -> BackfillView:
        pipeline = self.pipelines.get(pipeline_id)
        self._check_pipeline(pipeline)
        spec = parse_spec(request_body.spec)
        parallel = check_parallel(request_body.parallel)
        if (
            any(d.kind is DimensionKind.VALUES for d in spec.dimensions)
            and not request_body.values_complete
        ):
            msg = (
                "Una lista de valores no tiene tramo de cierre: confirme que la lista incluye "
                "todos los valores posibles, o use un rango."
            )
            raise BusinessRuleError(msg, code="SX-BACKFILL-INCOMPLETE-COVER")
        slices = spec.slices()
        self._check_fields(pipeline, slices)
        if live_run(self.session, pipeline.id) is not None:
            msg = "El pipeline tiene una ejecución en cola o en curso: espere a que termine."
            raise ConflictError(msg, code="SX-RUN-ALREADY-LIVE")
        if self._open(pipeline.id) is not None:
            msg = "El pipeline ya tiene una carga por tramos abierta."
            raise ConflictError(msg, code="SX-BACKFILL-ACTIVE")
        if self.tk.hooks is not None:  # suscripción sin inicializar y sin cierre pendiente
            self.tk.hooks.check_run(self.session, pipeline, RunMode.DELTA_INIT_NO_DATA)
        now = self.tk.clock()
        backfill = Backfill(
            pipeline_id=pipeline.id,
            status=BackfillStatus.OPENING.value,
            partition_spec=spec.to_dict(),
            parallel=parallel,
            load_strategy=request_body.load_strategy.value,
            slices_total=len(slices),
            created_by=actor.username,
            created_at=now,
            updated_at=now,
        )
        self.session.add(backfill)
        self.session.flush()
        self.session.add_all(
            BackfillSlice(
                backfill_id=backfill.id,
                seq=piece.seq,
                label=piece.label[:200],
                filters=piece.filters(),
                status=SliceStatus.PENDING.value,
            )
            for piece in slices
        )
        anchor = enqueue_run(
            self.session,
            pipeline,
            mode=RunMode.DELTA_INIT_NO_DATA,
            trigger=RunTrigger.BACKFILL,
            triggered_by=actor.username,
            priority=min(pipeline.priority, MANUAL_PRIORITY),
            now=now,
            reason="Carga inicial por tramos: suscripción sin datos",
        )
        if anchor is None:  # pragma: no cover - comprobado arriba, carrera con otra petición
            msg = "El pipeline tiene una ejecución en cola o en curso: espere a que termine."
            raise ConflictError(msg, code="SX-RUN-ALREADY-LIVE")
        backfill.anchor_run_id = anchor.id
        self._audit(
            "backfill.started",
            pipeline,
            backfill,
            actor,
            request,
            details={
                "slices": len(slices),
                "parallel": parallel,
                "load_strategy": backfill.load_strategy,
                "fields": list(spec.fields),
            },
        )
        self.session.commit()
        return self.view(pipeline.id)

    def _check_pipeline(self, pipeline: Pipeline) -> None:
        if pipeline.status != PipelineStatus.ACTIVE.value:
            msg = "Solo se cargan por tramos pipelines activos."
            raise ConflictError(msg, code="SX-PIPE-NOT-ACTIVE")
        if pipeline.extraction_mode != ExtractionMode.DELTA.value:
            raise _not_supported("La carga por tramos es para pipelines delta.", "extraction_mode")
        source = self.session.get(Source, pipeline.source_id)
        if source is None or source.delta_semantics != DeltaSemantics.AFTER_IMAGE.value:
            msg = (
                "El delta de este origen no trae imágenes posteriores: los tramos y el delta se "
                "solaparían y sumarían dos veces."
            )
            raise _not_supported(msg, "source_id")
        destination = self.session.get(Destination, pipeline.destination_id)
        if destination is None or destination.type not in SUPPORTED_DESTINATIONS:
            raise _not_supported(
                "La carga por tramos necesita un destino Snowflake o SQL Server.", "destination_id"
            )
        if pipeline.load_options.get("load_mode") != LoadMode.UPSERT.value:
            raise _not_supported(
                "La carga por tramos necesita el modo de carga «upsert».", "load.load_mode"
            )

    # -------------------------------------------------------------- vista
    def _open(self, pipeline_id: uuid.UUID) -> Backfill | None:
        return self.session.scalar(
            select(Backfill).where(
                Backfill.pipeline_id == pipeline_id, Backfill.status.in_(OPEN_STATUSES)
            )
        )

    def latest(self, pipeline_id: uuid.UUID) -> Backfill | None:
        self.pipelines.get(pipeline_id)
        return self.session.scalar(
            select(Backfill)
            .where(Backfill.pipeline_id == pipeline_id)
            .order_by(Backfill.created_at.desc())
            .limit(1)
        )

    def view(self, pipeline_id: uuid.UUID) -> BackfillView:
        backfill = self.latest(pipeline_id)
        if backfill is None:
            msg = "El pipeline no tiene cargas por tramos."
            raise NotFoundError(msg, code="SX-BACKFILL-NOT-FOUND")
        counts = dict(
            self.session.execute(
                select(BackfillSlice.status, func.count())
                .where(BackfillSlice.backfill_id == backfill.id)
                .group_by(BackfillSlice.status)
            ).all()
        )
        live = sum(counts.get(s, 0) for s in LIVE_SLICE_STATUSES)
        speed = None
        if backfill.started_at and backfill.rows_loaded:
            end = backfill.finished_at or self.tk.clock()
            seconds = (end - backfill.started_at).total_seconds()
            speed = round(backfill.rows_loaded / seconds, 1) if seconds > 0 else None
        return BackfillView(
            backfill=backfill,
            slices_pending=counts.get(SliceStatus.PENDING.value, 0),
            slices_live=live,
            rows_per_second=speed,
        )

    def slices(
        self, pipeline_id: uuid.UUID, status: SliceStatus | None, page: PageParams
    ) -> tuple[list[BackfillSlice], int]:
        backfill = self.latest(pipeline_id)
        if backfill is None:
            return [], 0
        conditions = [BackfillSlice.backfill_id == backfill.id]
        if status is not None:
            conditions.append(BackfillSlice.status == status.value)
        total = self.session.scalar(
            select(func.count()).select_from(BackfillSlice).where(*conditions)
        )
        items = self.session.scalars(
            select(BackfillSlice)
            .where(*conditions)
            .order_by(BackfillSlice.seq)
            .offset(page.offset)
            .limit(page.page_size)
        ).all()
        return list(items), int(total or 0)

    # -------------------------------------------------------------- acciones
    def _locked(self, pipeline_id: uuid.UUID) -> tuple[Pipeline, Backfill]:
        pipeline = self.pipelines.get(pipeline_id)
        backfill = self.session.scalar(
            select(Backfill)
            .where(Backfill.pipeline_id == pipeline_id, Backfill.status.in_(OPEN_STATUSES))
            .with_for_update()
        )
        if backfill is None:
            msg = "El pipeline no tiene una carga por tramos abierta."
            raise NotFoundError(msg, code="SX-BACKFILL-NOT-FOUND")
        return pipeline, backfill

    def pause(self, pipeline_id: uuid.UUID, actor: Principal, request: RequestInfo) -> BackfillView:
        pipeline, backfill = self._locked(pipeline_id)
        if backfill.status != BackfillStatus.LOADING.value:
            msg = "Solo se pausa una carga por tramos que está cargando tramos."
            raise ConflictError(msg, code="SX-BACKFILL-STATE")
        backfill.status = BackfillStatus.PAUSED.value
        backfill.updated_at = self.tk.clock()
        self._audit("backfill.paused", pipeline, backfill, actor, request)
        self.session.commit()
        return self.view(pipeline_id)

    def resume(
        self, pipeline_id: uuid.UUID, actor: Principal, request: RequestInfo
    ) -> BackfillView:
        pipeline, backfill = self._locked(pipeline_id)
        if backfill.status != BackfillStatus.PAUSED.value:
            msg = "Solo se reanuda una carga por tramos en pausa."
            raise ConflictError(msg, code="SX-BACKFILL-STATE")
        backfill.status = BackfillStatus.LOADING.value
        backfill.updated_at = self.tk.clock()
        self._audit("backfill.resumed", pipeline, backfill, actor, request)
        self.session.commit()
        return self.view(pipeline_id)

    def retry_failed(
        self, pipeline_id: uuid.UUID, actor: Principal, request: RequestInfo
    ) -> BackfillView:
        """Los tramos fallidos vuelven a pendientes; el mismo tramo es el mismo lote."""
        pipeline, backfill = self._locked(pipeline_id)
        if backfill.status != BackfillStatus.FAILED.value or backfill.generation is None:
            msg = (
                "Solo se reintentan los tramos de una carga que terminó con tramos fallidos. "
                "Si falló al abrir la suscripción, reinicialice el delta y vuelva a empezar."
            )
            raise ConflictError(msg, code="SX-BACKFILL-STATE")
        retried = self.session.execute(  # type: ignore[attr-defined]
            update(BackfillSlice)
            .where(
                BackfillSlice.backfill_id == backfill.id,
                BackfillSlice.status == SliceStatus.FAILED.value,
            )
            .values(status=SliceStatus.PENDING.value, error_code=None, finished_at=None)
        ).rowcount
        now = self.tk.clock()
        backfill.status = BackfillStatus.LOADING.value
        backfill.finished_at = None
        backfill.error_message = None
        backfill.updated_at = now
        sync(self.session, backfill, now)
        self._audit(
            "backfill.slices_retried",
            pipeline,
            backfill,
            actor,
            request,
            details={"slices": retried},
        )
        self.session.commit()
        return self.view(pipeline_id)

    def cancel(
        self, pipeline_id: uuid.UUID, reason: str, actor: Principal, request: RequestInfo
    ) -> BackfillView:
        """Cancela los tramos en cola y pide parar los que están en curso.

        Los tramos cargados se quedan en el destino. La suscripción sigue abierta en SAP: los
        deltas siguen retenidos hasta reinicializar el delta (ADR 0008 §8).
        """
        text = (reason or "").strip()
        if len(text) < 5:
            msg = "Indique el motivo (al menos 5 caracteres): queda en la auditoría."
            raise BusinessRuleError(msg, code="SX-PIPE-REASON-REQUIRED")
        pipeline, backfill = self._locked(pipeline_id)
        now = self.tk.clock()
        run_ids = [
            r
            for r in self.session.scalars(
                select(BackfillSlice.run_id).where(
                    BackfillSlice.backfill_id == backfill.id,
                    BackfillSlice.status.in_(LIVE_SLICE_STATUSES),
                )
            )
            if r is not None
        ]
        if backfill.anchor_run_id:
            run_ids.append(backfill.anchor_run_id)
        if run_ids:
            self.session.execute(
                update(Run)
                .where(Run.id.in_(run_ids), Run.status == RunStatus.QUEUED.value)
                .values(status=RunStatus.CANCELLED.value, finished_at=now)
            )
            self.session.execute(
                update(Run)
                .where(Run.id.in_(run_ids), Run.status == RunStatus.RUNNING.value)
                .values(cancel_requested_at=now, cancel_requested_by=actor.username)
            )
        self.session.execute(
            update(BackfillSlice)
            .where(
                BackfillSlice.backfill_id == backfill.id,
                BackfillSlice.status.in_((SliceStatus.PENDING.value, *LIVE_SLICE_STATUSES)),
            )
            .values(status=SliceStatus.CANCELLED.value, finished_at=now)
        )
        backfill.status = BackfillStatus.CANCELLED.value
        backfill.finished_at = backfill.updated_at = now
        self._audit("backfill.cancelled", pipeline, backfill, actor, request, reason=text)
        notify_queued(self.session)
        self.session.commit()
        return self.view(pipeline_id)

    def _audit(
        self,
        action: str,
        pipeline: Pipeline,
        backfill: Backfill,
        actor: Principal,
        request: RequestInfo,
        *,
        reason: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> None:
        self.tk.audit.record(
            self.session,
            AuditEntry(
                action=action,
                resource_type="pipeline",
                resource_id=str(pipeline.id),
                resource_name=pipeline.code,
                reason=reason,
                details={"backfill_id": str(backfill.id), **(details or {})},
            ),
            actor=actor.actor,
            request=request,
        )

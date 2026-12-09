"""Driver de las cargas por tramos (ADR 0008 §4 y §6), en el ciclo del scheduler.

En cada ciclo y por cada carga abierta:

* ``opening``: espera a la suscripción sin datos. Si termina bien pasa a ``loading``; si falla
  o se cancela, la carga queda ``failed``.
* ``loading``: sincroniza los tramos con sus runs y encola tramos pendientes hasta el
  paralelismo, en orden de ``seq``. No encola dentro de una ventana de exclusión del pipeline.
* ``paused``: solo sincroniza; los tramos en curso terminan.

Cuando no quedan tramos pendientes ni vivos, la carga queda ``completed`` (todos correctos) o
``failed`` (alguno falló: se puede reintentar). Las filas se toman con ``SKIP LOCKED``.
"""

from __future__ import annotations

from datetime import datetime

import structlog
from sqlalchemy import case, func, select
from sqlalchemy.orm import Session

from sapextract.core.db import Database
from sapextract.orchestration.application.lifecycle import enqueue_slice
from sapextract.orchestration.application.schedule_service import spec_of
from sapextract.orchestration.application.toolkit import OrchestrationToolkit
from sapextract.orchestration.domain.backfill import (
    LIVE_SLICE_STATUSES,
    BackfillStatus,
    SliceStatus,
)
from sapextract.orchestration.domain.model import PipelineStatus, RunStatus
from sapextract.orchestration.infrastructure.models import (
    Backfill,
    BackfillSlice,
    Pipeline,
    Run,
    Schedule,
)
from sapextract.orchestration.infrastructure.queue import notify_queued

log = structlog.get_logger(__name__)

ACTIVE = (BackfillStatus.OPENING.value, BackfillStatus.LOADING.value, BackfillStatus.PAUSED.value)
_FROM_RUN = {
    RunStatus.QUEUED.value: SliceStatus.QUEUED,
    RunStatus.RUNNING.value: SliceStatus.RUNNING,
    RunStatus.SUCCEEDED.value: SliceStatus.SUCCEEDED,
    RunStatus.FAILED.value: SliceStatus.FAILED,
    RunStatus.CANCELLED.value: SliceStatus.FAILED,  # cancelar un tramo suelto: reintentable
}


class BackfillDriver:
    def __init__(self, db: Database, toolkit: OrchestrationToolkit) -> None:
        self.db = db
        self.tk = toolkit

    def tick(self) -> int:
        """Avanza las cargas abiertas. Devuelve cuántos tramos encoló."""
        now = self.tk.clock()
        enqueued = 0
        with self.db.session() as session:
            backfills = session.scalars(
                select(Backfill)
                .where(Backfill.status.in_(ACTIVE))
                .order_by(Backfill.created_at)
                .with_for_update(skip_locked=True)
            ).all()
            for backfill in backfills:
                enqueued += self.advance(session, backfill, now)
            if enqueued:
                notify_queued(session)
            session.commit()
        return enqueued

    def advance(self, session: Session, backfill: Backfill, now: datetime) -> int:
        if backfill.status == BackfillStatus.OPENING.value and not self._opened(
            session, backfill, now
        ):
            return 0
        sync(session, backfill, now)
        enqueued = 0
        if backfill.status == BackfillStatus.LOADING.value:
            enqueued = self._fill(session, backfill, now)
        finish_if_done(session, backfill, now)
        return enqueued

    @staticmethod
    def _opened(session: Session, backfill: Backfill, now: datetime) -> bool:
        anchor = session.get(Run, backfill.anchor_run_id) if backfill.anchor_run_id else None
        if anchor is None or anchor.status in (RunStatus.FAILED.value, RunStatus.CANCELLED.value):
            backfill.status = BackfillStatus.FAILED.value
            backfill.error_message = (
                anchor.error_message if anchor and anchor.error_message else None
            ) or "No se pudo abrir la suscripción de delta sin datos."
            backfill.finished_at = backfill.updated_at = now
            log.warning("backfill_opening_failed", backfill_id=str(backfill.id))
            return False
        if anchor.status != RunStatus.SUCCEEDED.value:
            return False
        backfill.generation = backfill.generation or anchor.delta_generation
        backfill.status = BackfillStatus.LOADING.value
        backfill.started_at = backfill.started_at or now
        backfill.updated_at = now
        log.info("backfill_loading", backfill_id=str(backfill.id))
        return True

    def _fill(self, session: Session, backfill: Backfill, now: datetime) -> int:
        pipeline = session.get(Pipeline, backfill.pipeline_id)
        if (
            pipeline is None
            or pipeline.deleted_at is not None
            or pipeline.status != PipelineStatus.ACTIVE.value
        ):
            return 0
        schedule = session.scalar(select(Schedule).where(Schedule.pipeline_id == pipeline.id))
        if schedule is not None and spec_of(schedule).blackout_at(now):
            return 0
        live = session.scalar(
            select(func.count())
            .select_from(BackfillSlice)
            .where(
                BackfillSlice.backfill_id == backfill.id,
                BackfillSlice.status.in_(LIVE_SLICE_STATUSES),
            )
        )
        room = backfill.parallel - (live or 0)
        if room <= 0:
            return 0
        pending = session.scalars(
            select(BackfillSlice)
            .where(
                BackfillSlice.backfill_id == backfill.id,
                BackfillSlice.status == SliceStatus.PENDING.value,
            )
            .order_by(BackfillSlice.seq)
            .limit(room)
        ).all()
        for piece in pending:
            run = enqueue_slice(
                session, pipeline, slice_id=piece.id, triggered_by=backfill.created_by, now=now
            )
            piece.status = SliceStatus.QUEUED.value
            piece.run_id = run.id
            piece.error_code = None
        return len(pending)


def sync(session: Session, backfill: Backfill, now: datetime) -> None:
    """Estado de los tramos vivos según su run, y contadores de la carga."""
    rows = session.execute(
        select(BackfillSlice, Run)
        .join(Run, Run.id == BackfillSlice.run_id)
        .where(
            BackfillSlice.backfill_id == backfill.id,
            BackfillSlice.status.in_(LIVE_SLICE_STATUSES),
        )
    ).all()
    for piece, run in rows:
        status = _FROM_RUN.get(run.status, SliceStatus.QUEUED)
        if status.value == piece.status:
            continue
        piece.status = status.value
        if status is SliceStatus.SUCCEEDED:
            piece.rows_loaded = run.rows_extracted or 0
            piece.finished_at = run.finished_at or now
        elif status is SliceStatus.FAILED:
            piece.error_code = run.error_code or "SX-RUN-CANCELLED"
            piece.finished_at = run.finished_at or now
    session.flush()
    totals = session.execute(
        select(
            func.count().filter(BackfillSlice.status == SliceStatus.SUCCEEDED.value),
            func.count().filter(BackfillSlice.status == SliceStatus.FAILED.value),
            func.coalesce(
                func.sum(
                    case(
                        (
                            BackfillSlice.status == SliceStatus.SUCCEEDED.value,
                            BackfillSlice.rows_loaded,
                        ),
                        else_=0,
                    )
                ),
                0,
            ),
        ).where(BackfillSlice.backfill_id == backfill.id)
    ).one()
    backfill.slices_done, backfill.slices_failed, backfill.rows_loaded = (
        int(totals[0]),
        int(totals[1]),
        int(totals[2]),
    )
    backfill.updated_at = now


def finish_if_done(session: Session, backfill: Backfill, now: datetime) -> None:
    """Sin tramos pendientes ni vivos: ``completed`` o ``failed``."""
    if backfill.status not in (BackfillStatus.LOADING.value, BackfillStatus.PAUSED.value):
        return
    open_count = session.scalar(
        select(func.count())
        .select_from(BackfillSlice)
        .where(
            BackfillSlice.backfill_id == backfill.id,
            BackfillSlice.status.in_((SliceStatus.PENDING.value, *LIVE_SLICE_STATUSES)),
        )
    )
    if open_count:
        return
    backfill.status = (
        BackfillStatus.FAILED.value if backfill.slices_failed else BackfillStatus.COMPLETED.value
    )
    backfill.finished_at = backfill.updated_at = now
    log.info("backfill_finished", backfill_id=str(backfill.id), status=backfill.status)

import { useState } from 'react';
import { useTranslation } from 'react-i18next';
import { Link } from 'react-router';
import { useDeltaState } from '@/features/runs/api/queries';
import { useNumbers } from '@/features/runs/format';
import { describeError } from '@/shared/api/errors';
import { formatDateTime } from '@/shared/format';
import {
  Alert,
  Button,
  Card,
  Checkbox,
  ConfirmDialog,
  DataTable,
  DetailList,
  Metric,
  SegmentedControl,
  SelectField,
  Spinner,
  StatusPill,
  TextAreaField,
  TextField,
  usePageState,
  type Column,
  type StatusTone,
} from '@/shared/ui';
import {
  isLive,
  useBackfill,
  useBackfillAction,
  useBackfillSlices,
  usePreviewBackfill,
  useStartBackfill,
  type Backfill,
  type BackfillAction,
  type BackfillSlice,
  type BackfillStatus,
  type PartitionSpec,
  type SliceStatus,
} from '../api/backfill';
import type { PipelineDetail } from '../api/queries';
import '../pipelines.backfill.css';

const SLICE_STATUSES: SliceStatus[] = [
  'pending',
  'queued',
  'running',
  'succeeded',
  'failed',
  'cancelled',
];

const STATUS_TONE: Record<BackfillStatus | SliceStatus, StatusTone> = {
  planned: 'neutral',
  opening: 'info',
  loading: 'info',
  paused: 'warning',
  completed: 'success',
  failed: 'danger',
  cancelled: 'neutral',
  pending: 'neutral',
  queued: 'neutral',
  running: 'info',
  succeeded: 'success',
};

// ---------------------------------------------------------------------- formulario
interface DimensionForm {
  field: string;
  kind: 'range' | 'values';
  start: string;
  end: string;
  step: string;
  width: string;
  values: string;
}

const emptyDimension = (): DimensionForm => ({
  field: '',
  kind: 'range',
  start: '',
  end: '',
  step: '',
  width: '',
  values: '',
});

function toSpec(dims: DimensionForm[]): PartitionSpec {
  const int = (v: string) => (v.trim() === '' ? null : Number(v));
  return {
    dimensions: dims.map((d) =>
      d.kind === 'range'
        ? {
            field: d.field.trim(),
            kind: 'range',
            start: int(d.start),
            end: int(d.end),
            step: int(d.step),
            width: int(d.width),
          }
        : {
            field: d.field.trim(),
            kind: 'values',
            values: d.values
              .split(/[\n,;]/)
              .map((v) => v.trim())
              .filter(Boolean),
          },
    ),
  };
}

function DimensionFields({
  index,
  value,
  onChange,
}: {
  index: number;
  value: DimensionForm;
  onChange: (next: DimensionForm) => void;
}) {
  const { t } = useTranslation();
  const set = (patch: Partial<DimensionForm>) => {
    onChange({ ...value, ...patch });
  };
  return (
    <div className="sx-stack">
      <div className="sx-backfill__grid">
        <TextField
          label={t('pipelines.backfill.field', { index: index + 1 })}
          hint={t('pipelines.backfill.fieldHint')}
          value={value.field}
          onChange={(e) => {
            set({ field: e.target.value.toUpperCase() });
          }}
        />
        <SegmentedControl
          label={t('pipelines.backfill.kind')}
          value={value.kind}
          options={[
            { value: 'range', label: t('pipelines.backfill.kinds.range') },
            { value: 'values', label: t('pipelines.backfill.kinds.values') },
          ]}
          onChange={(kind) => {
            set({ kind });
          }}
        />
      </div>
      {value.kind === 'range' ? (
        <div className="sx-backfill__grid sx-backfill__grid--four">
          <TextField
            label={t('pipelines.backfill.rangeStart')}
            inputMode="numeric"
            value={value.start}
            onChange={(e) => {
              set({ start: e.target.value });
            }}
          />
          <TextField
            label={t('pipelines.backfill.rangeEnd')}
            inputMode="numeric"
            value={value.end}
            onChange={(e) => {
              set({ end: e.target.value });
            }}
          />
          <TextField
            label={t('pipelines.backfill.step')}
            hint={t('pipelines.backfill.stepHint')}
            inputMode="numeric"
            value={value.step}
            onChange={(e) => {
              set({ step: e.target.value });
            }}
          />
          <TextField
            label={t('pipelines.backfill.width')}
            hint={t('pipelines.backfill.widthHint')}
            inputMode="numeric"
            value={value.width}
            onChange={(e) => {
              set({ width: e.target.value });
            }}
          />
        </div>
      ) : (
        <TextAreaField
          label={t('pipelines.backfill.values')}
          hint={t('pipelines.backfill.valuesHint')}
          rows={3}
          value={value.values}
          onChange={(e) => {
            set({ values: e.target.value });
          }}
        />
      )}
    </div>
  );
}

function StartForm({ pipeline }: { pipeline: PipelineDetail }) {
  const { t } = useTranslation();
  const [dims, setDims] = useState<DimensionForm[]>([emptyDimension()]);
  const [parallel, setParallel] = useState('2');
  const [strategy, setStrategy] = useState<'upsert' | 'append'>('upsert');
  const [complete, setComplete] = useState(false);
  const [confirming, setConfirming] = useState(false);
  const preview = usePreviewBackfill(pipeline.id);
  const start = useStartBackfill(pipeline.id);
  const spec = toSpec(dims);
  const usesValues = dims.some((d) => d.kind === 'values');
  const setDim = (index: number, next: DimensionForm) => {
    setDims(dims.map((d, i) => (i === index ? next : d)));
    preview.reset();
  };
  const error = preview.error ?? (confirming ? null : start.error);

  return (
    <Card title={t('pipelines.backfill.startTitle')}>
      <p className="sx-muted">{t('pipelines.backfill.intro')}</p>
      <div className="sx-stack">
        {dims.map((d, i) => (
          <DimensionFields
            key={i}
            index={i}
            value={d}
            onChange={(next) => {
              setDim(i, next);
            }}
          />
        ))}
        <Checkbox
          label={t('pipelines.backfill.secondField')}
          checked={dims.length === 2}
          onChange={(e) => {
            setDims(
              e.target.checked ? [dims[0] ?? emptyDimension(), emptyDimension()] : dims.slice(0, 1),
            );
            preview.reset();
          }}
        />
        <div className="sx-backfill__grid">
          <TextField
            label={t('pipelines.backfill.parallel')}
            hint={t('pipelines.backfill.parallelHint')}
            inputMode="numeric"
            value={parallel}
            onChange={(e) => {
              setParallel(e.target.value);
            }}
          />
          <SegmentedControl
            label={t('pipelines.backfill.strategy')}
            value={strategy}
            hint={t(`pipelines.backfill.strategyHint.${strategy}`)}
            options={[
              { value: 'upsert', label: t('pipelines.backfill.strategies.upsert') },
              { value: 'append', label: t('pipelines.backfill.strategies.append') },
            ]}
            onChange={setStrategy}
          />
        </div>
        {usesValues && (
          <Checkbox
            label={t('pipelines.backfill.valuesComplete')}
            description={t('pipelines.backfill.valuesCompleteHint')}
            checked={complete}
            onChange={(e) => {
              setComplete(e.target.checked);
            }}
          />
        )}
        {error && <Alert tone="danger">{describeError(error).message}</Alert>}
        {preview.data && (
          <div className="sx-stack">
            <p>{t('pipelines.backfill.previewCount', { count: preview.data.total })}</p>
            <ol className="sx-backfill__preview">
              {preview.data.slices.slice(0, 12).map((s) => (
                <li key={s.seq}>{s.label}</li>
              ))}
            </ol>
            {preview.data.total > 12 && (
              <p className="sx-muted">
                {t('pipelines.backfill.previewMore', { count: preview.data.total - 12 })}
              </p>
            )}
          </div>
        )}
        <div className="sx-row">
          <Button
            variant="secondary"
            disabled={preview.isPending}
            onClick={() => {
              preview.mutate(spec);
            }}
          >
            {t('pipelines.backfill.preview')}
          </Button>
          <Button
            disabled={!preview.data}
            onClick={() => {
              setConfirming(true);
            }}
          >
            {t('pipelines.backfill.start')}
          </Button>
        </div>
      </div>
      <ConfirmDialog
        open={confirming}
        title={t('pipelines.backfill.confirm.title', { code: pipeline.code })}
        message={t('pipelines.backfill.confirm.message', {
          count: preview.data?.total ?? 0,
          parallel,
        })}
        confirmLabel={t('pipelines.backfill.confirm.confirm')}
        cancelLabel={t('common.cancel')}
        busy={start.isPending}
        error={
          start.error ? (
            <Alert tone="danger">{describeError(start.error).message}</Alert>
          ) : undefined
        }
        onConfirm={() => {
          start.mutate(
            {
              spec,
              parallel: Number(parallel) || 2,
              load_strategy: strategy,
              values_complete: complete,
            },
            {
              onSuccess: () => {
                setConfirming(false);
              },
            },
          );
        }}
        onClose={() => {
          start.reset();
          setConfirming(false);
        }}
      />
    </Card>
  );
}

// ---------------------------------------------------------------------- progreso
function remaining(b: Backfill): string | null {
  if (!b.started_at || b.slices_done === 0 || b.finished_at) return null;
  const elapsed = Date.now() - new Date(b.started_at).getTime();
  const left = b.slices_total - b.slices_done - b.slices_failed;
  return new Date(Date.now() + (elapsed / b.slices_done) * left).toISOString();
}

/** Tiempo hasta `iso` en la unidad más legible: una fecha completa no cabe en una métrica. */
function timeLeft(iso: string): { value: number; unit: 'days' | 'hours' | 'minutes' } {
  const minutes = Math.max(1, Math.round((new Date(iso).getTime() - Date.now()) / 60_000));
  if (minutes >= 48 * 60) return { value: Math.round(minutes / (24 * 60)), unit: 'days' };
  if (minutes >= 120) return { value: Math.round(minutes / 60), unit: 'hours' };
  return { value: minutes, unit: 'minutes' };
}

function SlicesTable({ backfill }: { backfill: Backfill }) {
  const { t } = useTranslation();
  const numbers = useNumbers();
  const [status, setStatus] = useState<SliceStatus | ''>('');
  const paging = usePageState(25);
  const slices = useBackfillSlices(
    backfill.pipeline_id,
    status,
    paging.page,
    paging.pageSize,
    isLive(backfill.status),
  );
  const columns: Column<BackfillSlice>[] = [
    { key: 'seq', header: '#', render: (s) => s.seq, width: '4rem', align: 'right' },
    { key: 'label', header: t('pipelines.backfill.columns.slice'), render: (s) => s.label },
    {
      key: 'status',
      header: t('pipelines.backfill.columns.status'),
      render: (s) => (
        <StatusPill tone={STATUS_TONE[s.status]}>
          {t(`pipelines.backfill.slice.${s.status}`)}
        </StatusPill>
      ),
    },
    {
      key: 'rows',
      header: t('pipelines.backfill.columns.rows'),
      align: 'right',
      render: (s) => numbers.rows(s.rows_loaded),
    },
    {
      key: 'run',
      header: t('pipelines.backfill.columns.run'),
      render: (s) =>
        s.run_id ? <Link to={`/runs/${s.run_id}`}>{t('pipelines.backfill.openRun')}</Link> : '',
    },
    {
      key: 'error',
      header: t('pipelines.backfill.columns.error'),
      render: (s) => s.error_code ?? '',
    },
  ];
  return (
    <Card title={t('pipelines.backfill.slicesTitle')}>
      <SelectField
        label={t('pipelines.backfill.columns.status')}
        placeholder={t('pipelines.backfill.allStatuses')}
        value={status}
        options={SLICE_STATUSES.map((s) => ({
          value: s,
          label: t(`pipelines.backfill.slice.${s}`),
        }))}
        onChange={(e) => {
          setStatus(e.target.value as SliceStatus | '');
          paging.setPage(1);
        }}
      />
      <DataTable
        columns={columns}
        rows={slices.data?.items ?? []}
        rowKey={(s) => s.id}
        loading={slices.isPending}
        stacked
        empty={t('pipelines.backfill.noSlices')}
        pagination={{
          page: paging.page,
          pageSize: paging.pageSize,
          total: slices.data?.total ?? 0,
          onPageChange: paging.setPage,
          onPageSizeChange: paging.setPageSize,
        }}
      />
    </Card>
  );
}

function Progress({
  backfill,
  canRun,
  canCancel,
}: {
  backfill: Backfill;
  canRun: boolean;
  canCancel: boolean;
}) {
  const { t } = useTranslation();
  const numbers = useNumbers();
  const action = useBackfillAction(backfill.pipeline_id);
  const [cancelling, setCancelling] = useState(false);
  const run = (kind: BackfillAction, reason?: string) => {
    action.mutate(
      { action: kind, ...(reason ? { reason } : {}) },
      {
        onSuccess: () => {
          setCancelling(false);
        },
      },
    );
  };
  const eta = remaining(backfill);
  const left = eta ? timeLeft(eta) : null;
  const open = !['completed', 'cancelled'].includes(backfill.status);
  return (
    <div className="sx-stack">
      <Card title={t('pipelines.backfill.progressTitle')}>
        <div className="sx-row" style={{ justifyContent: 'space-between' }}>
          <StatusPill tone={STATUS_TONE[backfill.status]}>
            {t(`pipelines.backfill.status.${backfill.status}`)}
          </StatusPill>
          {backfill.status === 'opening' && (
            <span className="sx-muted">{t('pipelines.backfill.opening')}</span>
          )}
        </div>
        {backfill.status === 'failed' && (
          <Alert tone="danger" title={t('pipelines.backfill.failedTitle')}>
            {backfill.slices_failed > 0
              ? t('pipelines.backfill.failedSlices', { count: backfill.slices_failed })
              : (backfill.error_message ?? '')}
          </Alert>
        )}
        {backfill.status === 'paused' && (
          <Alert tone="warning">{t('pipelines.backfill.pausedNote')}</Alert>
        )}
        {backfill.status === 'cancelled' && (
          <Alert tone="info">{t('pipelines.backfill.cancelledNote')}</Alert>
        )}
        {backfill.status === 'completed' && (
          <Alert tone="success">{t('pipelines.backfill.completedNote')}</Alert>
        )}
        <div className="sx-backfill__metrics">
          <Metric
            label={t('pipelines.backfill.metrics.slices')}
            value={`${numbers.rows(backfill.slices_done)} / ${numbers.rows(backfill.slices_total)}`}
          />
          <Metric
            label={t('pipelines.backfill.metrics.rows')}
            value={numbers.rows(backfill.rows_loaded)}
          />
          <Metric
            label={t('pipelines.backfill.metrics.speed')}
            value={numbers.rows(
              backfill.rows_per_second === null ? null : Math.round(backfill.rows_per_second),
            )}
            unit={backfill.rows_per_second === null ? undefined : t('pipelines.backfill.perSecond')}
          />
          {left ? (
            <Metric
              label={t('pipelines.backfill.metrics.eta')}
              value={numbers.rows(left.value)}
              unit={t(`pipelines.backfill.metrics.etaUnits.${left.unit}`, { count: left.value })}
              hint={t('pipelines.backfill.metrics.etaHint', { date: formatDateTime(eta) })}
            />
          ) : (
            <Metric label={t('pipelines.backfill.metrics.eta')} value="—" />
          )}
        </div>
        <DetailList
          items={[
            {
              label: t('pipelines.backfill.metrics.live'),
              value: numbers.rows(backfill.slices_live),
            },
            { label: t('pipelines.backfill.parallel'), value: String(backfill.parallel) },
            {
              label: t('pipelines.backfill.strategy'),
              value: t(`pipelines.backfill.strategies.${backfill.load_strategy}`),
            },
            { label: t('pipelines.backfill.startedBy'), value: backfill.created_by ?? '' },
            {
              label: t('pipelines.backfill.startedAt'),
              value: formatDateTime(backfill.started_at),
            },
            {
              label: t('pipelines.backfill.finishedAt'),
              value: formatDateTime(backfill.finished_at),
            },
          ]}
        />
        {action.error && <Alert tone="danger">{describeError(action.error).message}</Alert>}
        {open && (canRun || canCancel) && (
          <div className="sx-row" style={{ marginTop: 'var(--sx-space-4)' }}>
            {canRun && backfill.status === 'loading' && (
              <Button
                variant="secondary"
                disabled={action.isPending}
                onClick={() => {
                  run('pause');
                }}
              >
                {t('pipelines.backfill.actions.pause')}
              </Button>
            )}
            {canRun && backfill.status === 'paused' && (
              <Button
                disabled={action.isPending}
                onClick={() => {
                  run('resume');
                }}
              >
                {t('pipelines.backfill.actions.resume')}
              </Button>
            )}
            {canRun && backfill.status === 'failed' && backfill.slices_failed > 0 && (
              <Button
                disabled={action.isPending}
                onClick={() => {
                  run('retry');
                }}
              >
                {t('pipelines.backfill.actions.retry')}
              </Button>
            )}
            {canCancel && (
              <Button
                variant="danger"
                onClick={() => {
                  setCancelling(true);
                }}
              >
                {t('pipelines.backfill.actions.cancel')}
              </Button>
            )}
          </div>
        )}
      </Card>
      <SlicesTable backfill={backfill} />
      <ConfirmDialog
        open={cancelling}
        title={t('pipelines.backfill.cancel.title')}
        message={t('pipelines.backfill.cancel.message')}
        confirmLabel={t('pipelines.backfill.cancel.confirm')}
        cancelLabel={t('common.cancel')}
        danger
        busy={action.isPending}
        reasonLabel={t('pipelines.confirm.reason')}
        reasonRequired
        onConfirm={(reason) => {
          run('cancel', reason);
        }}
        onClose={() => {
          action.reset();
          setCancelling(false);
        }}
      />
    </div>
  );
}

/**
 * Carga inicial por tramos (ADR 0008): abre la suscripción sin datos, carga los tramos en
 * paralelo y retiene los deltas hasta terminar.
 */
export function BackfillTab({
  pipeline,
  canRun,
  canCancel,
}: {
  pipeline: PipelineDetail;
  canRun: boolean;
  canCancel: boolean;
}) {
  const { t } = useTranslation();
  const backfill = useBackfill(pipeline.id);
  const delta = useDeltaState(pipeline.id);
  if (backfill.error) return <Alert tone="danger">{describeError(backfill.error).message}</Alert>;
  if (backfill.isPending || delta.isPending) return <Spinner label={t('common.loading')} />;
  const current = backfill.data;
  const openBackfill = current && !['completed', 'cancelled'].includes(current.status);
  const deltaFree = delta.data?.status === 'NOT_INITIALIZED' && !delta.data.sap_close_pending;
  return (
    <div className="sx-stack">
      {current && <Progress backfill={current} canRun={canRun} canCancel={canCancel} />}
      {!openBackfill && !deltaFree && !current && (
        <Alert tone="info" title={t('pipelines.backfill.unavailableTitle')}>
          {t('pipelines.backfill.deltaInitialized')}
        </Alert>
      )}
      {!openBackfill && deltaFree && pipeline.status !== 'active' && (
        <Alert tone="info">{t('pipelines.backfill.inactive')}</Alert>
      )}
      {!openBackfill && deltaFree && pipeline.status === 'active' && canRun && (
        <StartForm pipeline={pipeline} />
      )}
    </div>
  );
}

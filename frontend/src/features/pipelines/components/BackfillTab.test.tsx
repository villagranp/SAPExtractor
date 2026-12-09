import { screen } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { http, HttpResponse } from 'msw';
import { describe, expect, it } from 'vitest';
import type { components } from '@/shared/api/schema';
import { initializedDelta } from '@/test/handlers';
import { renderWithProviders } from '@/test/render';
import { server } from '@/test/setup';
import { activePipeline } from '../test/fixtures';
import { BackfillTab } from './BackfillTab';

type S = components['schemas'];

const freeDelta: S['DeltaStateResponse'] = {
  ...initializedDelta,
  status: 'NOT_INITIALIZED',
  current_token: null,
  initialized_at: null,
  last_delta_at: null,
  history: [],
};

const failedBackfill: S['BackfillResponse'] = {
  id: '00000000-0000-7000-8000-0000000000b1',
  pipeline_id: activePipeline.id,
  status: 'failed',
  generation: 1,
  parallel: 4,
  load_strategy: 'append',
  partition_spec: { version: 1, dimensions: [] },
  anchor_run_id: null,
  slices_total: 11,
  slices_done: 10,
  slices_failed: 1,
  slices_pending: 0,
  slices_live: 0,
  rows_loaded: 2_500_000,
  rows_per_second: 1_100,
  error_message: null,
  created_by: 'admin',
  created_at: '2026-12-08T10:00:00Z',
  started_at: '2026-12-08T10:00:05Z',
  finished_at: '2026-12-08T10:40:00Z',
};

const failedSlice: S['BackfillSliceResponse'] = {
  id: '00000000-0000-7000-8000-0000000000c1',
  seq: 3,
  label: 'GJAHR 2026',
  filters: [{ field: 'GJAHR', op: 'eq', value: '2026' }],
  status: 'failed',
  run_id: '00000000-0000-7000-8000-0000000000d1',
  rows_loaded: null,
  error_code: 'SX-SAP-BAD-REQUEST',
  finished_at: '2026-12-08T10:30:00Z',
};

function renderTab() {
  return renderWithProviders(<BackfillTab pipeline={activePipeline} canRun canCancel />);
}

describe('BackfillTab', () => {
  it('genera los tramos y arranca la carga con la especificación elegida', async () => {
    let started: Record<string, unknown> = {};
    server.use(
      http.get('*/api/v1/pipelines/:id/backfill', () =>
        'spec' in started
          ? HttpResponse.json({ ...failedBackfill, status: 'opening', slices_done: 0 })
          : HttpResponse.json({ code: 'SX-BACKFILL-NOT-FOUND' }, { status: 404 }),
      ),
      http.get('*/api/v1/pipelines/:id/backfill/slices', () =>
        HttpResponse.json({ items: [], total: 0, page: 1, page_size: 25 }),
      ),
      http.get('*/api/v1/pipelines/:id/delta', () => HttpResponse.json(freeDelta)),
      http.post('*/api/v1/pipelines/:id/backfill/preview', () =>
        HttpResponse.json({
          total: 5,
          slices: [
            { seq: 1, label: 'GJAHR 2024', filters: [] },
            { seq: 2, label: 'GJAHR 2025', filters: [] },
            { seq: 3, label: 'GJAHR 2026', filters: [] },
            { seq: 4, label: 'GJAHR < 2024', filters: [] },
            { seq: 5, label: 'GJAHR > 2026', filters: [] },
          ],
        }),
      ),
      http.post('*/api/v1/pipelines/:id/backfill', async ({ request }) => {
        started = (await request.json()) as Record<string, unknown>;
        return HttpResponse.json({ ...failedBackfill, status: 'opening' }, { status: 201 });
      }),
    );
    const user = userEvent.setup();
    renderTab();
    await user.type(await screen.findByLabelText('Campo 1'), 'gjahr');
    await user.type(screen.getByLabelText('Desde'), '2024');
    await user.type(screen.getByLabelText('Hasta'), '2026');
    expect(screen.getByRole('button', { name: 'Iniciar carga por tramos' })).toBeDisabled();
    await user.click(screen.getByRole('button', { name: 'Ver tramos' }));
    expect(
      await screen.findByText('Se cargará en 5 tramos, incluidos los de cierre:'),
    ).toBeInTheDocument();
    expect(screen.getByText('GJAHR < 2024')).toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Iniciar carga por tramos' }));
    await user.click(await screen.findByRole('button', { name: 'Iniciar la carga' }));
    expect(await screen.findByText('Abriendo la suscripción')).toBeInTheDocument();
    expect(started).toEqual({
      spec: {
        dimensions: [
          { field: 'GJAHR', kind: 'range', start: 2024, end: 2026, step: null, width: null },
        ],
      },
      parallel: 2,
      load_strategy: 'upsert',
      values_complete: false,
    });
  });

  it('enseña los tramos fallidos y los reintenta', async () => {
    let retried = false;
    server.use(
      http.get('*/api/v1/pipelines/:id/backfill', () =>
        HttpResponse.json(retried ? { ...failedBackfill, status: 'loading' } : failedBackfill),
      ),
      http.get('*/api/v1/pipelines/:id/delta', () => HttpResponse.json(initializedDelta)),
      http.get('*/api/v1/pipelines/:id/backfill/slices', () =>
        HttpResponse.json({ items: [failedSlice], total: 1, page: 1, page_size: 25 }),
      ),
      http.post('*/api/v1/pipelines/:id/backfill/retry-failed', () => {
        retried = true;
        return HttpResponse.json({ ...failedBackfill, status: 'loading' });
      }),
    );
    const user = userEvent.setup();
    renderTab();
    expect(
      await screen.findByText(
        '1 tramo falló. Revise su ejecución y reinténtelo: el resto ya está cargado.',
      ),
    ).toBeInTheDocument();
    expect(screen.getByText('10 / 11')).toBeInTheDocument();
    expect(screen.getByText('2.500.000')).toBeInTheDocument();
    expect(await screen.findByText('GJAHR 2026')).toBeInTheDocument();
    expect(screen.getByRole('link', { name: 'Ver ejecución' })).toHaveAttribute(
      'href',
      `/runs/${failedSlice.run_id ?? ''}`,
    );
    // Sin carga abierta ni delta libre no se ofrece empezar otra.
    expect(screen.queryByRole('button', { name: 'Ver tramos' })).not.toBeInTheDocument();
    await user.click(screen.getByRole('button', { name: 'Reintentar tramos fallidos' }));
    expect(await screen.findByText('Cargando tramos')).toBeInTheDocument();
  });
});

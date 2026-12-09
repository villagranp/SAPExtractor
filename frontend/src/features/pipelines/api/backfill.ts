import { keepPreviousData, useMutation, useQuery, useQueryClient } from '@tanstack/react-query';
import { api, ApiError, unwrap } from '@/shared/api/client';
import type { components } from '@/shared/api/schema';

type S = components['schemas'];
export type Backfill = S['BackfillResponse'];
export type BackfillStatus = S['BackfillStatus'];
export type BackfillSlice = S['BackfillSliceResponse'];
export type SliceStatus = S['SliceStatus'];
export type BackfillStart = S['BackfillStartRequest'];
export type PartitionSpec = S['PartitionSpecBody'];
export type BackfillPreview = S['BackfillPreviewResponse'];

const LIVE: BackfillStatus[] = ['planned', 'opening', 'loading', 'paused'];
/** El scheduler avanza la carga cada pocos segundos: la pantalla la sigue mientras está viva. */
const LIVE_MS = 3_000;

export const backfillKeys = {
  all: (pipelineId: string) => ['backfill', pipelineId] as const,
  slices: (pipelineId: string, status: SliceStatus | '', page: number) =>
    ['backfill', pipelineId, 'slices', status, page] as const,
};

export function isLive(status: BackfillStatus | undefined): boolean {
  return status !== undefined && LIVE.includes(status);
}

/** Última carga por tramos del pipeline; `null` si nunca tuvo una. */
export function useBackfill(pipelineId: string) {
  return useQuery({
    queryKey: backfillKeys.all(pipelineId),
    queryFn: async (): Promise<Backfill | null> => {
      try {
        return unwrap(
          await api.GET('/api/v1/pipelines/{pipeline_id}/backfill', {
            params: { path: { pipeline_id: pipelineId } },
          }),
        );
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return null;
        throw error;
      }
    },
    enabled: Boolean(pipelineId),
    staleTime: 0,
    refetchInterval: (query) => (isLive(query.state.data?.status) ? LIVE_MS : false),
  });
}

export function useBackfillSlices(
  pipelineId: string,
  status: SliceStatus | '',
  page: number,
  pageSize: number,
  live: boolean,
) {
  return useQuery({
    queryKey: [...backfillKeys.slices(pipelineId, status, page), pageSize],
    queryFn: async () =>
      unwrap(
        await api.GET('/api/v1/pipelines/{pipeline_id}/backfill/slices', {
          params: {
            path: { pipeline_id: pipelineId },
            query: { page, page_size: pageSize, ...(status ? { status } : {}) },
          },
        }),
      ),
    placeholderData: keepPreviousData,
    refetchInterval: live ? LIVE_MS : false,
  });
}

export function usePreviewBackfill(pipelineId: string) {
  return useMutation({
    mutationFn: async (spec: PartitionSpec) =>
      unwrap(
        await api.POST('/api/v1/pipelines/{pipeline_id}/backfill/preview', {
          params: { path: { pipeline_id: pipelineId } },
          body: { spec },
        }),
      ),
  });
}

function useInvalidate(pipelineId: string) {
  const client = useQueryClient();
  return () => client.invalidateQueries({ queryKey: backfillKeys.all(pipelineId) });
}

export function useStartBackfill(pipelineId: string) {
  const invalidate = useInvalidate(pipelineId);
  return useMutation({
    mutationFn: async (body: BackfillStart) =>
      unwrap(
        await api.POST('/api/v1/pipelines/{pipeline_id}/backfill', {
          params: { path: { pipeline_id: pipelineId } },
          body,
        }),
      ),
    onSuccess: invalidate,
  });
}

export type BackfillAction = 'pause' | 'resume' | 'retry' | 'cancel';

export function useBackfillAction(pipelineId: string) {
  const invalidate = useInvalidate(pipelineId);
  return useMutation({
    mutationFn: async ({ action, reason }: { action: BackfillAction; reason?: string }) => {
      const params = { path: { pipeline_id: pipelineId } };
      switch (action) {
        case 'pause':
          return unwrap(
            await api.POST('/api/v1/pipelines/{pipeline_id}/backfill/pause', { params }),
          );
        case 'resume':
          return unwrap(
            await api.POST('/api/v1/pipelines/{pipeline_id}/backfill/resume', { params }),
          );
        case 'retry':
          return unwrap(
            await api.POST('/api/v1/pipelines/{pipeline_id}/backfill/retry-failed', { params }),
          );
        case 'cancel':
          return unwrap(
            await api.POST('/api/v1/pipelines/{pipeline_id}/backfill/cancel', {
              params,
              body: { reason: reason ?? '' },
            }),
          );
      }
    },
    onSuccess: invalidate,
  });
}

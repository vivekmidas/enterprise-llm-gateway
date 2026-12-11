---
name: frontend-data-fetching
description: >-
  TanStack Query v5 queryOptions, mutations, cache invalidation, and polling
  patterns for frontend/ and client/. Core invariants auto-load via
  frontend/AGENTS.md; load this skill when adding or refactoring API methods in
  frontend/lib/api.ts or query factories in frontend/lib/queries/.
---

# Frontend Data Fetching Runbook

Core invariants auto-load in [frontend/AGENTS.md](../../../frontend/AGENTS.md). Load [tanstack-query-patterns.md](./references/tanstack-query-patterns.md) only when implementing optimistic updates, infinite queries, or complex migrations.

## 1. Canonical `queryOptions` Factory (`frontend/lib/queries/<domain>.ts`)
```ts
import { queryOptions, skipToken } from '@tanstack/react-query';
import { api } from '@/lib/api';

export const userQueries = {
  all: () => ['users'] as const,
  list: (customerId?: string | null) =>
    queryOptions({
      queryKey: [...userQueries.all(), 'list', { customerId: customerId ?? 'all' }] as const,
      queryFn: ({ signal }) => api.getUsers(customerId ?? undefined, signal),
      staleTime: 60_000,
    }),
  detail: (userId?: string | null) =>
    queryOptions({
      queryKey: [...userQueries.all(), 'detail', userId] as const,
      queryFn: userId ? ({ signal }) => api.getUser(userId, signal) : skipToken,
    }),
};
```

## 2. Canonical Terminal Polling (`refetchInterval`)
```ts
useQuery({
  ...traceQueries.detail(traceId),
  refetchInterval: (q) => (q.state.data?.status === 'running' ? 1500 : false),
  refetchIntervalInBackground: false,
});
```

## Completion Gate
- [ ] `frontend/lib/api.ts` method uses `BACKEND_URL`, `handleResponse(res)`, and forwards `signal?: AbortSignal`.
- [ ] `queryKey` scopes tenant (`customerId`) + filters; missing IDs use `skipToken`; paginated tables use `keepPreviousData`.
- [ ] Writes use `useMutation` + `invalidateQueries`; auth logout/401 calls `queryClient.clear()`.
- [ ] Typecheck green: `pnpm --dir frontend exec tsc --noEmit`.

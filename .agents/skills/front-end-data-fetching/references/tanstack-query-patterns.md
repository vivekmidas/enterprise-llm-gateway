# TanStack Query v5 Patterns Reference (`frontend/`)

## 1. Error Class & Fetch Transport (`frontend/lib/api.ts`)

Always attach HTTP `status` onto thrown errors so `QueryClient` retry logic can skip retries on `4xx` responses:

```ts
export class ApiError extends Error {
  status: number;
  url: string;

  constructor(message: string, status: number, url = '') {
    super(message);
    this.name = 'ApiError';
    this.status = status;
    this.url = url;
  }
}
```

Retry rule in `frontend/app/components/Providers.tsx`:

```ts
retry: (failureCount, error) => {
  if (error instanceof ApiError && [400, 401, 403, 404, 422].includes(error.status)) {
    return false;
  }
  return failureCount < 1;
},
```

## 2. Shared `queryOptions` Factory Pattern (`frontend/lib/queries/`)

```ts
import { queryOptions, skipToken } from '@tanstack/react-query';
import { api } from '@/lib/api';

export const traceQueries = {
  all: () => ['traces'] as const,
  detail: (traceId?: string | null) =>
    queryOptions({
      queryKey: [...traceQueries.all(), 'detail', traceId ?? 'none'] as const,
      queryFn: traceId ? ({ signal }) => api.getTraceById(traceId, signal) : skipToken,
      staleTime: 0,
    }),
};
```

## 3. Deduplicating `/auth/me` Across Components

```ts
import { queryOptions, skipToken } from '@tanstack/react-query';
import { api, hasAuthSessionHint } from '@/lib/api';

export const authQueries = {
  all: () => ['auth'] as const,
  me: (enabled = true) =>
    queryOptions({
      queryKey: [...authQueries.all(), 'me'] as const,
      queryFn: enabled ? ({ signal }) => api.getCurrentUser(signal) : skipToken,
      staleTime: 5 * 60 * 1000,
      retry: false,
    }),
};
```

- On login success: `queryClient.setQueryData(authQueries.me().queryKey, loginResponse)` or `queryClient.invalidateQueries({ queryKey: authQueries.all() })`.
- On logout: `await api.logout(); queryClient.clear();`.

## 4. Mutation + Invalidation Pattern

```ts
const queryClient = useQueryClient();

const createUserMutation = useMutation({
  mutationFn: (payload: CreateUserPayload) => api.createUser(payload),
  onSuccess: () => {
    queryClient.invalidateQueries({ queryKey: userQueries.all() });
  },
});
```

## 5. Polling with Terminal Auto-Stop

```ts
const traceQuery = useQuery({
  ...traceQueries.detail(initialTrace.trace_id),
  initialData: initialTrace,
  refetchInterval: (query) => (query.state.data?.status === 'running' ? 1500 : false),
  refetchIntervalInBackground: false,
});
```

## 6. Migration Priority Roadmap for `frontend/`

1. **Phase 1 (Core & Highest ROI):**
   - Root `Providers.tsx` tuning + remove duplicate `app/metrics/providers.tsx`.
   - `ApiError` + `handleResponse` + `signal` support in `frontend/lib/api.ts`.
   - `frontend/lib/queries/` factories (`auth`, `users`, `roles`, `customers`, `workflows`, `traces`).
   - Migrate `/auth/me` callers (`Header`, `admin/layout`, `AdminSidebar`) + `admin/users/page.tsx` + `RunVisualizerModal.tsx` polling.
2. **Phase 2 (Admin CRUD tabs):**
   - `admin/knowledge/page.tsx` (also replace `setInterval` polling), `admin/customers/page.tsx`, `admin/nodes/page.tsx`, `admin/roles/page.tsx`, `admin/api-keys/page.tsx`.
3. **Phase 3 (Workflow Builder & Observability):**
   - `workflow-builder/page.tsx`, `AgentSidebar.tsx`, `PropertiesPanel.tsx`, `admin/triggers/x.tsx` polling, `app/page.tsx` polling.

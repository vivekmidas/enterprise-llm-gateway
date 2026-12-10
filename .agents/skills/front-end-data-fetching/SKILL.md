---
name: frontend-data-fetching
description: >-
  Frontend data fetching, caching, and state optimization standards for Next.js 16,
  React 19, and TanStack Query v5 under frontend/ and client/. Use when adding,
  migrating, or reviewing API calls, queryOptions factories, useQuery, useMutation,
  useInfiniteQuery, cache invalidation, polling (refetchInterval), optimistic updates,
  abort cancellation, or QueryClientProvider configuration. Do not use for backend
  FastAPI/SQLAlchemy endpoints (use backend-api-development) or product scoping alone
  (use product-manager).
---

# Frontend Data Fetching & TanStack Query v5 Standards

Single entry point for server-state management, query caching, mutations, polling, and transport rules in `frontend/` (and standalone Next.js plants under `client/`). Read [TanStack Query Patterns](./references/tanstack-query-patterns.md) for reusable templates and migration examples.

## 1. Core Architecture & Provider Rules

- **Single root `QueryClientProvider`:** Configure `QueryClient` once in [Providers.tsx](../../../frontend/app/components/Providers.tsx) (mounted in [layout.tsx](../../../frontend/app/layout.tsx)). Never mount nested `QueryClientProvider`s under sub-routes (they split the cache and break cross-page invalidation).
- **Default query options:**
  - `staleTime: 60 * 1000` (override per domain in `queryOptions` — e.g. `5 * 60 * 1000` for `/auth/me`, `roles`, `categories`, `nodes`; `0` for real-time trace polling).
  - `gcTime: 10 * 60 * 1000`.
  - `refetchOnWindowFocus: false` by default (enable explicitly only on live monitoring views).
  - Smart `retry`: never retry client/auth errors (`400`, `401`, `403`, `404`, `422`); retry transient network/5xx errors at most `1–2` times.
- **Transport layer (`frontend/lib/api.ts`):**
  - Always use `BACKEND_URL` from `frontend/lib/api.ts` — never hardcode `http://localhost:8000` in components.
  - Every `api.*` method consumed by TanStack Query **must** route through `handleResponse(res)` (throwing `ApiError` with `.status` on non-2xx) so failed requests transition to `isError` instead of being cached as valid `data`.
  - Accept optional `signal?: AbortSignal` on read methods and forward `{ signal }` to `fetch(...)` so TanStack Query automatically cancels stale requests on unmount or filter change.
  - Do not add `axios` or handwritten `useEffect` + `useState` fetch loops for server data.

## 2. Query Keys & `queryOptions` Factories (`frontend/lib/queries/`)

- **Centralized key & options factories:** Define domain query factories under `frontend/lib/queries/` (e.g., `auth.ts`, `users.ts`, `roles.ts`, `customers.ts`, `workflows.ts`, `traces.ts`) using TanStack Query v5's `queryOptions(...)`.
- **Always scope keys by tenant & filter parameters:** Include `customerId`, search/filter params, and pagination inside the query key object so switching tenants or filters never shows another tenant's cached rows:
  ```ts
  export const userQueries = {
    all: () => ['users'] as const,
    list: (customerId?: string | null) =>
      queryOptions({
        queryKey: [...userQueries.all(), 'list', { customerId: customerId ?? 'all' }] as const,
        queryFn: ({ signal }) => api.getUsers(customerId ?? undefined, signal),
        staleTime: 60 * 1000,
      }),
  };
  ```
- **Conditional queries with `skipToken`:** When a required parameter is missing (e.g., `customerId`, `traceId`, `workflowId`, or unauthenticated user), pass `queryFn: id ? ({ signal }) => ... : skipToken` instead of coercing missing IDs to `''` or relying only on `enabled`.
- **No explicit `<T>` generics on `useQuery`:** Let `queryOptions(...)` infer the exact data and error types automatically.
- **Smooth pagination & filter transitions:** Use `placeholderData: keepPreviousData` on filtered/paginated tables to avoid layout flicker while fetching the next slice.

## 3. Authentication & Cache Isolation (Security Boundary)

- **Single deduplicated `/auth/me` query:** All components needing the current user (`Header`, `AdminLayout`, `AdminSidebar`, pages) consume `useQuery(authQueries.me())` so simultaneous mounts collapse into **one** HTTP call.
- **Mandatory cache wipe on logout or 401:** Call `queryClient.clear()` whenever the user logs out, switches accounts, or receives a terminal `401` session expiration so private tenant data never persists across sessions in memory.
- **No `useEffect` pathname polling for auth:** Do not re-fetch `/auth/me` on every `pathname` change; rely on `authQueries.me()` cache freshness and invalidate explicitly on login/profile/role updates.

## 4. Mutations & Cache Invalidation

- Wrap every write (`POST`, `PUT`, `PATCH`, `DELETE`) in `useMutation`.
- Invalidate affected query prefixes inside `onSuccess` (using `queryClient.invalidateQueries({ queryKey: ... })`) rather than manually calling `fetchUsers()` or duplicating server state in `useState`.
- Use `mutation.isPending` to disable submit buttons and prevent duplicate writes.
- For optimistic UI updates: `await queryClient.cancelQueries(...)`, snapshot previous data in `onMutate`, roll back only the mutated slice in `onError`, and `invalidateQueries` in `onSettled`.

## 5. Polling & Live Execution Status (`refetchInterval`)

- **Never use `setInterval` inside `useEffect`** to poll backend endpoints (traces, ingestion jobs, trigger status).
- Use `useQuery` with a dynamic `refetchInterval` callback that stops automatically on terminal states and pauses when the tab is hidden:
  ```ts
  useQuery({
    ...traceQueries.detail(traceId),
    refetchInterval: (query) =>
      query.state.data?.status === 'running' ? 1500 : false,
    refetchIntervalInBackground: false,
  });
  ```

## 6. Verification Checklist (Run Before Completing Frontend Data Changes)

- [ ] No new `useEffect` + `fetch`/`api.*` boilerplate for server reads (uses `queryOptions` + `useQuery`).
- [ ] No `setInterval` polling for API data (uses `refetchInterval` with terminal stop condition).
- [ ] Every `api.*` read throws on non-2xx via `handleResponse` and forwards `signal`.
- [ ] Query keys include tenant/filter scope (`customerId`, params); logout calls `queryClient.clear()`.
- [ ] Every mutation uses `useMutation` and invalidates affected query keys in `onSuccess`.
- [ ] Type-check & build pass (`cd frontend && npx tsc --noEmit`).

import type { APIRequestContext, BrowserContext, Page } from '@playwright/test';
import { API_URL, BASE_URL, USER_PROFILES, type UserProfileConfig } from './profiles';

interface LoginResult {
  token: string;
  userId: string;
  customerId: string | null;
  defaultRoute: string;
}

/**
 * Authenticates a profile against the backend API.
 * If the workflow_designer account is not yet seeded in the DB, automatically
 * provisions it once using system_admin so designer journeys run cleanly out of the box.
 */
export async function loginViaApi(
  apiRequest: APIRequestContext,
  profile: UserProfileConfig,
): Promise<LoginResult> {
  const attempt = async () =>
    apiRequest.post(`${API_URL}/auth/login`, {
      data: { email: profile.email, password: profile.password },
    });

  let res = await attempt();

  // Auto-provision optional workflow_designer profile on first run if absent
  if (res.status() === 401 && profile.key === 'workflow_designer') {
    await ensureWorkflowDesignerAccount(apiRequest, profile);
    res = await attempt();
  }

  if (!res.ok()) {
    throw new Error(
      `API login failed for "${profile.key}" (${profile.email}): HTTP ${res.status()} ${await res.text()}`,
    );
  }

  const body = await res.json();
  return {
    token: body.token,
    userId: String(body.user_id),
    customerId: body.customer_id ?? null,
    defaultRoute: body.default_route || profile.defaultLandingPrefix,
  };
}

/**
 * Ensures the workflow_designer E2E user exists under the default customer tenant.
 */
async function ensureWorkflowDesignerAccount(
  apiRequest: APIRequestContext,
  designer: UserProfileConfig,
): Promise<void> {
  const adminLogin = await loginViaApi(apiRequest, USER_PROFILES.system_admin);
  const authHeaders = { Authorization: `Bearer ${adminLogin.token}` };

  // Find default customer tenant to attach the designer account
  const custRes = await apiRequest.get(`${API_URL}/admin/customers`, { headers: authHeaders });
  const customers = custRes.ok() ? await custRes.json() : [];
  const defaultCustomerId = Array.isArray(customers) && customers[0]?.id ? String(customers[0].id) : undefined;

  const createRes = await apiRequest.post(`${API_URL}/admin/users`, {
    headers: authHeaders,
    data: {
      name: designer.displayName,
      email: designer.email,
      password: designer.password,
      role: designer.role,
      customer_id: defaultCustomerId,
    },
  });

  // 201 created or 400 already exists are both fine
  if (!createRes.ok() && createRes.status() !== 400) {
    throw new Error(
      `Failed to provision workflow_designer E2E user: HTTP ${createRes.status()} ${await createRes.text()}`,
    );
  }
}

/**
 * Injects an authenticated browser session (cookie + sessionStorage) into a fresh
 * Playwright context so non-auth journeys skip repetitive login UI typing.
 */
export async function signInBrowserContext(
  context: BrowserContext,
  page: Page,
  apiRequest: APIRequestContext,
  profile: UserProfileConfig,
): Promise<LoginResult> {
  const session = await loginViaApi(apiRequest, profile);
  const frontendUrl = new URL(BASE_URL);

  await context.addCookies([
    {
      name: 'token',
      value: session.token,
      domain: frontendUrl.hostname,
      path: '/',
      sameSite: 'Lax',
    },
  ]);

  // Pre-seed sessionStorage before any app script executes
  await context.addInitScript((token: string) => {
    window.sessionStorage.setItem('token', token);
  }, session.token);

  await page.goto(session.defaultRoute);
  return session;
}

/**
 * Deletes a user by email via system_admin API for clean post-scenario teardown.
 */
export async function deleteUserByEmail(
  apiRequest: APIRequestContext,
  email: string,
): Promise<void> {
  const adminSession = await loginViaApi(apiRequest, USER_PROFILES.system_admin);
  const headers = { Authorization: `Bearer ${adminSession.token}` };

  const listRes = await apiRequest.get(`${API_URL}/admin/users`, { headers });
  if (!listRes.ok()) return;

  const users = await listRes.json();
  if (!Array.isArray(users)) return;

  const target = users.find(
    (u: { email_id?: string; username?: string }) =>
      u.email_id === email || u.username === email,
  );
  if (target?.id) {
    await apiRequest.delete(`${API_URL}/admin/users/${target.id}`, { headers });
  }
}

/**
 * Creates a customer tenant via system_admin API for fast, isolated test setup.
 */
export async function createCustomerViaApi(
  apiRequest: APIRequestContext,
  payload: { name: string; domain?: string; is_protected?: boolean },
): Promise<{ id: string; name: string; is_protected: boolean }> {
  const adminSession = await loginViaApi(apiRequest, USER_PROFILES.system_admin);
  const headers = { Authorization: `Bearer ${adminSession.token}` };

  const res = await apiRequest.post(`${API_URL}/admin/customers`, {
    headers,
    data: payload,
  });
  if (!res.ok()) {
    throw new Error(
      `Failed to create customer "${payload.name}": HTTP ${res.status()} ${await res.text()}`,
    );
  }
  return res.json();
}

/**
 * Unlocks (if protected) and deletes a customer tenant by ID via system_admin API for teardown.
 */
export async function cleanupCustomerById(
  apiRequest: APIRequestContext,
  customerId: string,
): Promise<void> {
  const adminSession = await loginViaApi(apiRequest, USER_PROFILES.system_admin);
  const headers = { Authorization: `Bearer ${adminSession.token}` };

  // Ensure tenant is unlocked before deletion (ignore 404 if already deleted by the test)
  await apiRequest.put(`${API_URL}/admin/customers/${customerId}`, {
    headers,
    data: { is_protected: false },
  });
  await apiRequest.delete(`${API_URL}/admin/customers/${customerId}`, { headers });
}

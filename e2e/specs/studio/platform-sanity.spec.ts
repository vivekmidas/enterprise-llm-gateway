import { test, expect, type APIRequestContext, type Page } from '@playwright/test';
import { HeaderBar } from '../../pages/HeaderBar';
import { LoginPage } from '../../pages/LoginPage';
import { StudioAgentBuilderPage } from '../../pages/StudioAgentBuilderPage';
import { StudioPage } from '../../pages/StudioPage';
import { StudioToolsPage } from '../../pages/StudioToolsPage';
import { signInBrowserContext } from '../../support/api-helpers';
import { API_URL, USER_PROFILES } from '../../support/profiles';

/**
 * Modular Platform Sanity E2E Suite (@feature:studio @sanity)
 *
 * Uses shared Page Objects in e2e/pages/ so steps are reusable across both
 * Playwright Test and Cucumber BDD.
 *
 * Override login with E2E_SANITY_EMAIL / E2E_SANITY_PASSWORD if needed.
 * Note: tenant_admin@gateway.com / test is seeded locally; tenant@gateway.com
 * currently returns HTTP 401 on the local backend.
 */
const SANITY_EMAIL = process.env.E2E_SANITY_EMAIL || USER_PROFILES.tenant_admin.email;
const SANITY_PASSWORD = process.env.E2E_SANITY_PASSWORD || USER_PROFILES.tenant_admin.password;

interface CreatedResources {
  authToken: string | null;
  nodeConfigId: string | null;
  toolId: string | null;
  agentId: string | null;
}

function trackCreatedResources(page: Page): CreatedResources {
  const created: CreatedResources = {
    authToken: null,
    nodeConfigId: null,
    toolId: null,
    agentId: null,
  };

  page.on('response', async (res) => {
    if (res.request().method() !== 'POST' || !res.ok()) return;
    const { pathname } = new URL(res.url());
    try {
      if (pathname === '/auth/login') {
        const body = await res.json();
        if (body?.token) created.authToken = String(body.token);
      } else if (pathname === '/api/studio/node-configs') {
        const body = await res.json();
        if (body?.id) created.nodeConfigId = String(body.id);
      } else if (pathname === '/api/studio/v2/tools') {
        const body = await res.json();
        if (body?.id) created.toolId = String(body.id);
      } else if (pathname === '/api/studio/agents') {
        const body = await res.json();
        if (body?.id) created.agentId = String(body.id);
      }
    } catch {
      // Ignore non-JSON responses
    }
  });

  return created;
}

async function cleanupResources(
  request: APIRequestContext,
  created: CreatedResources,
): Promise<void> {
  if (!created.authToken) return;
  const headers = { Authorization: `Bearer ${created.authToken}` };

  if (created.agentId) {
    await request.delete(`${API_URL}/workflows/${created.agentId}`, { headers });
  }
  if (created.toolId) {
    await request.delete(`${API_URL}/api/studio/v2/tools/${created.toolId}`, { headers });
  }
  if (created.nodeConfigId) {
    await request.delete(`${API_URL}/api/studio/node-configs/${created.nodeConfigId}`, { headers });
  }
}

test.describe('@feature:studio @sanity Platform Sanity Suite', () => {
  test('Auth sanity: invalid login blocked, valid login lands on Studio, logout blocks back-nav', async ({
    browser,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();

    try {
      const loginPage = new LoginPage(page);
      const studioPage = new StudioPage(page);
      const header = new HeaderBar(page);

      // Invalid login
      await loginPage.goto();
      await loginPage.signIn('invalid-user@gateway.com', 'wrong-password-123');
      await expect(loginPage.errorAlert).toBeVisible();
      await expect(page).toHaveURL(/\/login/);

      // Valid login
      await loginPage.signIn(SANITY_EMAIL, SANITY_PASSWORD);
      await studioPage.expectOverviewReady();

      // Logout & protected route guard
      await header.logout();
      await page.goto('/studio');
      await expect(page).toHaveURL(/\/login/);
    } finally {
      await context.close();
    }
  });

  test('Full ticket journey: Node Config -> Tool v1/v2 -> Agent -> execute (ok & 500) -> reload persistence -> Runs view', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    const created = trackCreatedResources(page);

    const suffix = Date.now().toString(36);
    const nodeConfigName = `Sanity Tickets DB ${suffix}`;
    const toolName = `Sanity Check Tickets ${suffix}`;
    const toolSlug = toolName.toLowerCase().replace(/[^a-z0-9]+/g, '_');
    const agentName = `Sanity Ticket Agent ${suffix}`;

    try {
      const loginPage = new LoginPage(page);
      const studioPage = new StudioPage(page);
      const toolsPage = new StudioToolsPage(page);
      const agentPage = new StudioAgentBuilderPage(page);

      // Login via UI
      await loginPage.goto();
      await loginPage.signIn(SANITY_EMAIL, SANITY_PASSWORD);
      await studioPage.expectOverviewReady();

      // 1. Create Node Config + verify persistence after reload
      await toolsPage.gotoNodeConfigs();
      await toolsPage.createNodeConfig({
        baseNodeValue: 'sqlite_query_executor',
        name: nodeConfigName,
        description: 'Sanity check ticket database configuration',
      });
      await page.reload();
      await expect(page.getByText(nodeConfigName)).toBeVisible();

      // 2. Create Tool v1 exposing :customer_id + verify persistence after reload
      await toolsPage.createTool({
        parentNodeConfigName: nodeConfigName,
        name: toolName,
        description: 'Fetch open customer support tickets by customer ID.',
        tableName: 'tickets',
        columnsJson: '["id", "subject", "status"]',
        condition: 'customer_id = :customer_id',
        expectedExposedParams: 1,
      });
      await page.reload();
      await expect(page.getByText(toolName)).toBeVisible();

      // 3. Create Agent, attach Tool, save + verify persistence after reload
      await agentPage.gotoNew();
      await agentPage.fillDetails({
        name: agentName,
        description: 'Sanity agent for checking customer tickets',
        instructions: 'Check open customer support tickets using the attached tool and summarize.',
      });
      await agentPage.attachTier2Tool(toolName);
      await agentPage.save();

      await page.reload();
      await expect(page.getByRole('heading', { name: agentName })).toBeVisible();
      await expect(page.getByText(toolName)).toBeVisible();

      // 4. Execute Agent (mock external LLM via page.route for stability)
      await page.route('**/api/studio/agents/*/test*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            agent_id: created.agentId || 'sanity-agent',
            session_id: `sess-${suffix}`,
            trace_id: `tr-${suffix}`,
            status: 'COMPLETED',
            final_answer:
              'Found 2 open tickets for customer cust-42: TKT-101 (Billing delay, High) and TKT-108 (Login issue, Medium).',
            active_tool_count: 1,
            available_tools: [toolSlug],
            tools_used: [toolSlug],
            llm_mode: 'llm',
            llm_model: 'gpt-4o',
            total_latency_ms: 145,
            llm_latency_ms: 100,
            tool_latency_ms: 45,
            trace_mode: 'test',
            steps: [],
            trace: [
              {
                seq: 1,
                iteration: 1,
                kind: 'tool_call',
                name: toolSlug,
                status: 'COMPLETED',
                latency_ms: 45,
                input: { customer_id: 'cust-42' },
                output: {
                  tickets: [
                    { id: 'TKT-101', status: 'OPEN', priority: 'HIGH', subject: 'Billing delay' },
                    { id: 'TKT-108', status: 'OPEN', priority: 'MEDIUM', subject: 'Login issue' },
                  ],
                },
              },
            ],
          }),
        }),
      );

      await agentPage.runPrompt('Check open customer tickets for cust-42');
      await expect(page.getByText(/Found 2 open tickets for customer cust-42/i)).toBeVisible();
      await agentPage.expectToolTrace(toolSlug, '45ms');

      // 5. Negative execution path: graceful error when agent test API returns 500
      await page.unroute('**/api/studio/agents/*/test*');
      await page.route('**/api/studio/agents/*/test*', (route) =>
        route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'LLM provider unavailable during sanity check' }),
        }),
      );
      await agentPage.runPrompt('Trigger error handling check');
      await expect(
        page.getByText(/LLM provider unavailable during sanity check/i).first(),
      ).toBeVisible();

      // 6. Tool versioning: publish v2 and confirm updated description
      await toolsPage.publishNewToolVersion(
        toolName,
        'Fetch open customer support tickets (v2 with priority summary).',
        'Added priority summary guidance',
      );
      await expect(page.getByRole('button', { name: /Edit \/ v3/i }).last()).toBeVisible();

      // 7. Runs & Profiling navigation sanity
      await page.goto('/studio/runs');
      await expect(page.getByRole('heading', { name: /Runs & Profiling/i })).toBeVisible();
    } finally {
      await cleanupResources(request, created);
      await context.close();
    }
  });

  test('Negative validation: required fields block saving Node Config, Tool, and Agent', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();

    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      const toolsPage = new StudioToolsPage(page);
      const agentPage = new StudioAgentBuilderPage(page);

      // Node Config empty name keeps Create Config disabled
      await toolsPage.gotoNodeConfigs();
      const resourceDialog = await toolsPage.openNewNodeConfigDrawer();
      await expect(resourceDialog.getByRole('button', { name: 'Create Config' })).toBeDisabled();
      await resourceDialog.getByRole('button', { name: 'Cancel' }).click();

      // Tool empty name keeps Publish v1 disabled
      await toolsPage.gotoTools();
      const toolDialog = await toolsPage.openCreateToolDrawer();
      await expect(toolDialog.getByRole('button', { name: 'Publish v1' })).toBeDisabled();
      await toolDialog.getByRole('button', { name: 'Cancel' }).click();

      // Agent empty name keeps Save Agent disabled
      await agentPage.gotoNew();
      await expect(agentPage.saveButton).toBeDisabled();
    } finally {
      await context.close();
    }
  });

  test('RBAC guard: tenant_user cannot see Studio create controls', async ({ browser, request }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();

    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_user);
      await page.goto('/studio/tools?subtab=resources');

      // Standard user is either redirected away from /studio or denied create buttons
      await expect(page.getByRole('button', { name: /New Node Config/i })).toBeHidden();
      await expect(page.getByRole('button', { name: /^Create Tool$/i })).toBeHidden();
    } finally {
      await context.close();
    }
  });
});

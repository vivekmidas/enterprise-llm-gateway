import { When, Then } from '@cucumber/cucumber';
import { expect } from '@playwright/test';
import { StudioAgentBuilderPage } from '../pages/StudioAgentBuilderPage';
import { StudioToolsPage } from '../pages/StudioToolsPage';
import { loginViaApi } from '../support/api-helpers';
import { API_URL, USER_PROFILES } from '../support/profiles';
import { GatewayWorld } from '../support/world';

interface SanityState {
  suffix: string;
  nodeConfigName: string;
  toolName: string;
  toolSlug: string;
  agentName: string;
  authToken?: string;
}

/**
 * Retrieves or initializes scenario-scoped sanity state directly on GatewayWorld
 * (strict isolation — zero module-level mutable globals).
 */
function getSanityState(world: GatewayWorld): SanityState {
  const keyed = world as GatewayWorld & { sanityState?: SanityState };
  if (!keyed.sanityState) {
    const suffix = Date.now().toString(36);
    const toolName = `Sanity Check Tickets ${suffix}`;
    keyed.sanityState = {
      suffix,
      nodeConfigName: `Sanity Tickets DB ${suffix}`,
      toolName,
      toolSlug: toolName.toLowerCase().replace(/[^a-z0-9]+/g, '_'),
      agentName: `Sanity Ticket Agent ${suffix}`,
    };
  }
  return keyed.sanityState;
}

async function ensureAuthHeader(world: GatewayWorld, state: SanityState) {
  if (!state.authToken) {
    const session = await loginViaApi(world.apiRequest, USER_PROFILES.tenant_admin);
    state.authToken = session.token;
  }
  return { Authorization: `Bearer ${state.authToken}` };
}

When(
  'I create a ticket Node Config using base node {string}',
  async function (this: GatewayWorld, baseNodeValue: string) {
    const state = getSanityState(this);
    const toolsPage = new StudioToolsPage(this.page);

    await toolsPage.gotoNodeConfigs();

    const createResPromise = this.page.waitForResponse(
      (res) =>
        res.request().method() === 'POST' &&
        new URL(res.url()).pathname === '/api/studio/node-configs' &&
        res.ok(),
    );

    await toolsPage.createNodeConfig({
      baseNodeValue,
      name: state.nodeConfigName,
      description: 'Sanity check ticket database configuration',
    });

    const body = await (await createResPromise).json();
    if (body?.id) {
      const id = String(body.id);
      this.registerCleanup(async () => {
        const headers = await ensureAuthHeader(this, state);
        await this.apiRequest.delete(`${API_URL}/api/studio/node-configs/${id}`, { headers });
      });
    }
  },
);

Then('the created Node Config should persist after reload', async function (this: GatewayWorld) {
  const state = getSanityState(this);
  await this.page.reload();
  await expect(this.page.getByText(state.nodeConfigName)).toBeVisible();
});

When(
  'I create a customer ticket Tool bound to that Node Config',
  async function (this: GatewayWorld) {
    const state = getSanityState(this);
    const toolsPage = new StudioToolsPage(this.page);

    const createResPromise = this.page.waitForResponse(
      (res) =>
        res.request().method() === 'POST' &&
        new URL(res.url()).pathname === '/api/studio/v2/tools' &&
        res.ok(),
    );

    await toolsPage.createTool({
      parentNodeConfigName: state.nodeConfigName,
      name: state.toolName,
      description: 'Fetch open customer support tickets by customer ID.',
      tableName: 'tickets',
      columnsJson: '["id", "subject", "status"]',
      condition: 'customer_id = :customer_id',
      expectedExposedParams: 1,
    });

    const body = await (await createResPromise).json();
    if (body?.id) {
      const id = String(body.id);
      this.registerCleanup(async () => {
        const headers = await ensureAuthHeader(this, state);
        await this.apiRequest.delete(`${API_URL}/api/studio/v2/tools/${id}`, { headers });
      });
    }
  },
);

Then('the created Tool should persist after reload', async function (this: GatewayWorld) {
  const state = getSanityState(this);
  await this.page.reload();
  await expect(this.page.getByText(state.toolName)).toBeVisible();
});

When('I create a ticket Agent and attach that Tool', async function (this: GatewayWorld) {
  const state = getSanityState(this);
  const agentPage = new StudioAgentBuilderPage(this.page);

  await agentPage.gotoNew();
  await agentPage.fillDetails({
    name: state.agentName,
    description: 'Sanity agent for checking customer tickets',
    instructions: 'Check open customer support tickets using the attached tool and summarize.',
  });
  await agentPage.attachTier2Tool(state.toolName);

  const createResPromise = this.page.waitForResponse(
    (res) =>
      res.request().method() === 'POST' &&
      new URL(res.url()).pathname === '/api/studio/agents' &&
      res.ok(),
  );

  await agentPage.save();

  const body = await (await createResPromise).json();
  if (body?.id) {
    const id = String(body.id);
    this.registerCleanup(async () => {
      const headers = await ensureAuthHeader(this, state);
      await this.apiRequest.delete(`${API_URL}/workflows/${id}`, { headers });
    });
  }
});

Then(
  'the created Agent and Tool binding should persist after reload',
  async function (this: GatewayWorld) {
    const state = getSanityState(this);
    await this.page.reload();
    await expect(this.page.getByRole('heading', { name: state.agentName })).toBeVisible();
    await expect(this.page.getByText(state.toolName)).toBeVisible();
  },
);

When(
  'I execute the Agent with prompt {string}',
  async function (this: GatewayWorld, prompt: string) {
    const state = getSanityState(this);
    const agentPage = new StudioAgentBuilderPage(this.page);

    await this.page.route('**/api/studio/agents/*/test*', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          agent_id: 'sanity-agent',
          session_id: `sess-${state.suffix}`,
          trace_id: `tr-${state.suffix}`,
          status: 'COMPLETED',
          final_answer:
            'Found 2 open tickets for customer cust-42: TKT-101 (Billing delay, High) and TKT-108 (Login issue, Medium).',
          active_tool_count: 1,
          available_tools: [state.toolSlug],
          tools_used: [state.toolSlug],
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
              name: state.toolSlug,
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

    await agentPage.runPrompt(prompt);
  },
);

Then(
  'the Agent should display a ticket summary and tool trace',
  async function (this: GatewayWorld) {
    const state = getSanityState(this);
    const agentPage = new StudioAgentBuilderPage(this.page);
    await expect(this.page.getByText(/Found 2 open tickets for customer cust-42/i)).toBeVisible();
    await agentPage.expectToolTrace(state.toolSlug, '45ms');
  },
);

When('the Agent execution endpoint fails with status 500', async function (this: GatewayWorld) {
  const agentPage = new StudioAgentBuilderPage(this.page);
  await this.page.unroute('**/api/studio/agents/*/test*');
  await this.page.route('**/api/studio/agents/*/test*', (route) =>
    route.fulfill({
      status: 500,
      contentType: 'application/json',
      body: JSON.stringify({ detail: 'LLM provider unavailable during sanity check' }),
    }),
  );
  await agentPage.runPrompt('Trigger error handling check');
});

Then('the Agent should surface an error message gracefully', async function (this: GatewayWorld) {
  await expect(
    this.page.getByText(/LLM provider unavailable during sanity check/i).first(),
  ).toBeVisible();
});

When('I publish a new version of the created Tool', async function (this: GatewayWorld) {
  const state = getSanityState(this);
  const toolsPage = new StudioToolsPage(this.page);
  await toolsPage.publishNewToolVersion(
    state.toolName,
    'Fetch open customer support tickets (v2 with priority summary).',
    'Added priority summary guidance',
  );
});

Then('the Tool should show version 2 ready for next update', async function (this: GatewayWorld) {
  await expect(this.page.getByRole('button', { name: /Edit \/ v3/i }).last()).toBeVisible();
});

Then('saving a Node Config without a name should be disabled', async function (this: GatewayWorld) {
  const toolsPage = new StudioToolsPage(this.page);
  await toolsPage.gotoNodeConfigs();
  const dialog = await toolsPage.openNewNodeConfigDrawer();
  await expect(dialog.getByRole('button', { name: 'Create Config' })).toBeDisabled();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
});

Then('saving a Tool without a name should be disabled', async function (this: GatewayWorld) {
  const toolsPage = new StudioToolsPage(this.page);
  await toolsPage.gotoTools();
  const dialog = await toolsPage.openCreateToolDrawer();
  await expect(dialog.getByRole('button', { name: 'Publish v1' })).toBeDisabled();
  await dialog.getByRole('button', { name: 'Cancel' }).click();
});

Then('saving an Agent without a name should be disabled', async function (this: GatewayWorld) {
  const agentPage = new StudioAgentBuilderPage(this.page);
  await agentPage.gotoNew();
  await expect(agentPage.saveButton).toBeDisabled();
});

Then('Studio creation buttons should be hidden', async function (this: GatewayWorld) {
  await expect(this.page.getByRole('button', { name: /New Node Config/i })).toBeHidden();
  await expect(this.page.getByRole('button', { name: /^Create Tool$/i })).toBeHidden();
});

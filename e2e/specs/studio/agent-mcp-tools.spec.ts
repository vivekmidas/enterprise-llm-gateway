import { test, expect } from '@playwright/test';
import { signInBrowserContext } from '../../support/api-helpers';
import { USER_PROFILES } from '../../support/profiles';
import { StudioAgentBuilderPage } from '../../pages/StudioAgentBuilderPage';

function mockCommonStudioLookups(page: import('@playwright/test').Page) {
  return Promise.all([
    page.route('**/api/studio/v2/tools*', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ items: [], total: 0 }),
      }),
    ),
    page.route('**/api/studio/resources*', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ items: [], total: 0 }),
      }),
    ),
    page.route('**/api/studio/context-resources*', (route) =>
      route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({ items: [], total: 0 }),
      }),
    ),
  ]);
}

test.describe('@feature:studio Agent External MCP Tool Bindings (STORY-MCP-004)', () => {
  test('External MCP picker attaches tool, saves MCP_TOOL binding, and hides Edit button for admins', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await mockCommonStudioLookups(page);

      let savedPayload: Record<string, any> | null = null;
      const agentState: Record<string, any> = {
        id: 'ag-mcp-1',
        customer_id: 'cust-a',
        name: 'MCP Ops Agent',
        description: 'Handles Jira and Slack via MCP',
        category: 'default',
        tags: [],
        version: 1,
        is_enabled: true,
        model_profile_id: null,
        instructions: 'Use MCP tools carefully.',
        reasoning_strategy: 'function_calling',
        max_iterations: 5,
        memory_enabled: true,
        memory_window_turns: 10,
        tool_bindings: [],
        resource_bindings: [],
        llm_tool_specs: [],
      };

      await page.route('**/api/studio/mcp-tools/available*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            total: 2,
            items: [
              {
                id: 'mcp-tool-1',
                server_id: 'srv-jira',
                server_name: 'Jira Server',
                server_slug: 'jira',
                server_scope: 'tenant',
                server_health_status: 'healthy',
                name: 'get_issue',
                llm_tool_name: 'mcp_t_jira__get_issue',
                description: 'Fetch Jira issue by key',
                input_schema: { type: 'object', properties: { issue_key: { type: 'string' } } },
                exposed_param_names: ['issue_key'],
                schema_hash: 'h1',
              },
              {
                id: 'mcp-tool-2',
                server_id: 'srv-slack',
                server_name: 'Slack Global',
                server_slug: 'slack',
                server_scope: 'generic',
                server_health_status: 'healthy',
                name: 'post_msg',
                llm_tool_name: 'mcp_g_slack__post_msg',
                description: 'Post message to Slack channel',
                input_schema: {
                  type: 'object',
                  properties: { channel: { type: 'string' }, text: { type: 'string' } },
                },
                exposed_param_names: ['channel', 'text'],
                schema_hash: 'h2',
              },
            ],
          }),
        }),
      );

      await page.route('**/api/studio/agents/ag-mcp-1*', (route) => {
        if (route.request().method() === 'PUT') {
          savedPayload = route.request().postDataJSON();
          const updated = {
            ...agentState,
            instructions: savedPayload?.instructions ?? agentState.instructions,
            tool_bindings: [
              {
                id: 'bind-mcp-1',
                target_type: 'MCP_TOOL',
                target_id: 'mcp-tool-1',
                target_name: 'get_issue',
                target_slug: 'mcp_t_jira__get_issue',
                target_description: 'Fetch Jira issue by key',
                category_label: 'MCP · Jira Server',
                author_name: 'Tenant MCP',
                pinned_version_number: null,
                latest_version_number: null,
                has_newer_version: false,
                pin_strategy: 'EXACT_VERSION',
                risk_level: 'READ_ONLY',
                tool_hitl_policy: 'OPTIONAL',
                require_hitl: false,
                effective_hitl_required: false,
                sla_seconds_override: null,
                effective_sla_seconds: null,
                agent_locked_inputs: {},
                exposed_param_names: ['issue_key'],
                llm_visible_param_names: ['issue_key'],
                is_enabled: true,
                is_available: true,
              },
            ],
          };
          return route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(updated),
          });
        }
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(agentState),
        });
      });

      const agentPage = new StudioAgentBuilderPage(page);
      await agentPage.goto('ag-mcp-1');
      await expect(page.getByRole('heading', { name: 'MCP Ops Agent' })).toBeVisible();

      // Open tool picker and switch to External MCP tab
      await agentPage.openToolPicker();
      const mcpTab = await agentPage.selectExternalMcpTab();
      await expect(mcpTab).toHaveAttribute('aria-selected', 'true');

      // Both MCP tools visible with collision-free LLM names
      await expect(page.getByText('mcp_t_jira__get_issue')).toBeVisible();
      await expect(page.getByText('mcp_g_slack__post_msg')).toBeVisible();

      // Attach get_issue
      await agentPage.attachCardByText('mcp_t_jira__get_issue');

      // Close picker drawer and verify bound card badges + Edit button guard
      await page.getByRole('tab', { name: /External MCP \(1\)/i }).waitFor({ state: 'visible' });
      await agentPage.closeToolPicker();

      await expect(page.getByText('MCP · Jira Server')).toBeVisible();
      await expect(page.getByText('Unavailable')).toBeHidden();
      await expect(page.getByRole('button', { name: 'Edit get_issue' })).toBeHidden();

      // Save Agent and assert MCP_TOOL binding payload
      await agentPage.save();
      await expect(page.getByText('Agent saved')).toBeVisible();
      expect(savedPayload).not.toBeNull();
      expect(savedPayload!.tool_bindings).toHaveLength(1);
      expect(savedPayload!.tool_bindings[0].target_type).toBe('MCP_TOOL');
      expect(savedPayload!.tool_bindings[0].target_id).toBe('mcp-tool-1');
    } finally {
      await context.close();
    }
  });

  test('Shows Unavailable badge and hides Edit button for MCP_TOOL in bound list and AgentTracePanel', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await mockCommonStudioLookups(page);

      const agentState = {
        id: 'ag-mcp-2',
        customer_id: 'cust-a',
        name: 'Mixed Tools Agent',
        description: 'Tests unavailable badge and Edit button guard',
        category: 'default',
        tags: [],
        version: 1,
        is_enabled: true,
        model_profile_id: null,
        instructions: 'Original instructions.',
        reasoning_strategy: 'function_calling',
        max_iterations: 5,
        memory_enabled: true,
        memory_window_turns: 10,
        tool_bindings: [
          {
            id: 'bind-v2-1',
            target_type: 'TENANT_TOOL',
            target_id: 'tool-v2-1',
            target_name: 'read_ticket',
            target_slug: 'read_ticket',
            target_description: 'Reads support ticket',
            category_label: 'Support',
            author_name: 'Admin',
            pinned_version_number: 1,
            latest_version_number: 1,
            has_newer_version: false,
            pin_strategy: 'EXACT_VERSION',
            risk_level: 'READ_ONLY',
            tool_hitl_policy: 'OPTIONAL',
            require_hitl: false,
            effective_hitl_required: false,
            sla_seconds_override: null,
            effective_sla_seconds: null,
            agent_locked_inputs: {},
            exposed_param_names: ['ticket_code'],
            llm_visible_param_names: ['ticket_code'],
            is_enabled: true,
            is_available: true,
          },
          {
            id: 'bind-mcp-2',
            target_type: 'MCP_TOOL',
            target_id: 'mcp-tool-99',
            target_name: 'restart_service',
            target_slug: 'mcp_g_ops__restart_service',
            target_description: 'Restart backend service',
            category_label: 'MCP · Ops Global',
            author_name: 'Generic MCP',
            pinned_version_number: null,
            latest_version_number: null,
            has_newer_version: false,
            pin_strategy: 'EXACT_VERSION',
            risk_level: 'READ_ONLY',
            tool_hitl_policy: 'OPTIONAL',
            require_hitl: false,
            effective_hitl_required: false,
            sla_seconds_override: null,
            effective_sla_seconds: null,
            agent_locked_inputs: {},
            exposed_param_names: ['service_name'],
            llm_visible_param_names: ['service_name'],
            is_enabled: true,
            is_available: false,
          },
        ],
        resource_bindings: [],
        llm_tool_specs: [],
      };

      await page.route('**/api/studio/mcp-tools/available*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ items: [], total: 0 }),
        }),
      );

      await page.route('**/api/studio/agents/ag-mcp-2/test*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            agent_id: 'ag-mcp-2',
            session_id: 'sess-e2e-1',
            trace_id: 'tr-e2e-1',
            status: 'COMPLETED',
            final_answer: 'Checked ticket and attempted service action.',
            active_tool_count: 1,
            available_tools: ['read_ticket'],
            tools_used: ['read_ticket', 'mcp_g_ops__restart_service'],
            llm_mode: 'llm',
            llm_model: 'gpt-4o',
            total_latency_ms: 120,
            llm_latency_ms: 80,
            tool_latency_ms: 40,
            trace_mode: 'test',
            steps: [],
            trace: [
              {
                seq: 1,
                iteration: 1,
                kind: 'tool_call',
                name: 'read_ticket',
                status: 'COMPLETED',
                latency_ms: 18,
                input: { ticket_code: 'TKT-1001' },
                output: { status: 'OPEN' },
              },
              {
                seq: 2,
                iteration: 2,
                kind: 'tool_call',
                name: 'mcp_g_ops__restart_service',
                status: 'COMPLETED',
                latency_ms: 22,
                input: { service_name: 'checkout-api' },
                output: { content: [{ type: 'text', text: 'Restarted' }] },
              },
            ],
          }),
        }),
      );

      await page.route('**/api/studio/agents/ag-mcp-2*', (route) => {
        if (route.request().method() === 'PUT') {
          return route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify(agentState),
          });
        }
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify(agentState),
        });
      });

      const agentPage = new StudioAgentBuilderPage(page);
      await agentPage.goto('ag-mcp-2');
      await expect(page.getByRole('heading', { name: 'Mixed Tools Agent' })).toBeVisible();

      // Bound list: MCP_TOOL shows Unavailable badge & NO Edit button; TENANT_TOOL keeps Edit button
      await expect(page.getByText('Unavailable')).toBeVisible();
      await expect(page.getByRole('button', { name: 'Edit restart_service' })).toBeHidden();
      await expect(page.getByRole('button', { name: 'Edit read_ticket' })).toBeVisible();

      // Run test turn and expand trace panel
      await agentPage.sendTestPrompt('Check TKT-1001');
      await expect(page.getByText('Checked ticket and attempted service action.')).toBeVisible();

      await agentPage.openTracePanel(2);

      // AgentTracePanel: Edit button shown for TENANT_TOOL, hidden for MCP_TOOL
      const v2TraceRow = agentPage.traceRow('read_ticket', '18ms');
      const mcpTraceRow = agentPage.traceRow('mcp_g_ops__restart_service', '22ms');
      await expect(v2TraceRow.getByRole('button', { name: 'Edit' })).toBeVisible();
      await expect(mcpTraceRow.getByRole('button', { name: 'Edit' })).toBeHidden();

      // Saving agent while retaining unavailable MCP_TOOL succeeds
      await agentPage.save();
      await expect(page.getByText('Agent saved')).toBeVisible();
    } finally {
      await context.close();
    }
  });

  test('External MCP picker tab shows empty state linking to /studio/mcp and surfaces API error', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await mockCommonStudioLookups(page);

      // 1. Empty state
      await page.route('**/api/studio/mcp-tools/available*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ items: [], total: 0 }),
        }),
      );

      await page.goto('/studio/agents/new');
      await page.getByRole('button', { name: 'Attach Tool' }).click();
      await page.getByRole('tab', { name: /External MCP \(0\)/i }).click();
      await expect(page.getByText('No enabled External MCP tools available for this tenant.')).toBeVisible();
      await expect(page.getByRole('link', { name: /Studio → MCP Server/i })).toHaveAttribute(
        'href',
        '/studio/mcp',
      );
    } finally {
      await context.close();
    }
  });

  test('External MCP picker tab renders error state when available API fails', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await mockCommonStudioLookups(page);

      await page.route('**/api/studio/mcp-tools/available*', (route) =>
        route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'MCP registry temporarily unavailable' }),
        }),
      );

      await page.goto('/studio/agents/new');
      await page.getByRole('button', { name: 'Attach Tool' }).click();
      await page.getByRole('tab', { name: /External MCP/i }).click();
      await expect(page.getByText('MCP registry temporarily unavailable', { exact: true })).toBeVisible();
    } finally {
      await context.close();
    }
  });

  test('AgentTracePanel surfaces MCP auth/scope failure cleanly without leaking Edit button', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await mockCommonStudioLookups(page);

      await page.route('**/api/studio/mcp-tools/available*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ items: [], total: 0 }),
        }),
      );

      await page.route('**/api/studio/agents/ag-mcp-err/test*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            agent_id: 'ag-mcp-err',
            session_id: 'sess-e2e-err',
            trace_id: 'tr-e2e-err',
            status: 'COMPLETED',
            final_answer: 'Unable to publish event: missing required scope events/publish.',
            active_tool_count: 1,
            available_tools: ['mcp_t_events__publish_event'],
            tools_used: ['mcp_t_events__publish_event'],
            llm_mode: 'llm',
            llm_model: 'gpt-4o',
            total_latency_ms: 90,
            llm_latency_ms: 60,
            tool_latency_ms: 30,
            trace_mode: 'test',
            steps: [],
            trace: [
              {
                seq: 1,
                iteration: 1,
                kind: 'tool_call',
                name: 'mcp_t_events__publish_event',
                status: 'FAILED',
                latency_ms: 25,
                input: { topic: 'order.created' },
                output: { error: 'insufficient_scope', missing_scopes: ['events/publish'] },
              },
            ],
          }),
        }),
      );

      await page.route('**/api/studio/agents/ag-mcp-err*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            id: 'ag-mcp-err',
            customer_id: 'cust-a',
            name: 'Events Ops Agent',
            description: 'Tests MCP auth/scope error surfacing',
            category: 'default',
            tags: [],
            version: 1,
            is_enabled: true,
            model_profile_id: null,
            instructions: 'Publish events.',
            reasoning_strategy: 'function_calling',
            max_iterations: 5,
            memory_enabled: true,
            memory_window_turns: 10,
            tool_bindings: [
              {
                id: 'bind-mcp-err',
                target_type: 'MCP_TOOL',
                target_id: 'mcp-tool-evt',
                target_name: 'publish_event',
                target_slug: 'mcp_t_events__publish_event',
                target_description: 'Publish domain event',
                category_label: 'MCP · Events Hub',
                author_name: 'Tenant MCP',
                pinned_version_number: null,
                latest_version_number: null,
                has_newer_version: false,
                pin_strategy: 'EXACT_VERSION',
                risk_level: 'READ_ONLY',
                tool_hitl_policy: 'OPTIONAL',
                require_hitl: false,
                effective_hitl_required: false,
                sla_seconds_override: null,
                effective_sla_seconds: null,
                agent_locked_inputs: {},
                exposed_param_names: ['topic'],
                llm_visible_param_names: ['topic'],
                is_enabled: true,
                is_available: true,
              },
            ],
            resource_bindings: [],
            llm_tool_specs: [],
          }),
        }),
      );

      const agentPage = new StudioAgentBuilderPage(page);
      await agentPage.goto('ag-mcp-err');
      await expect(page.getByRole('heading', { name: 'Events Ops Agent' })).toBeVisible();
      await agentPage.sendTestPrompt('Publish order.created');
      await expect(page.getByText(/missing required scope events\/publish/i)).toBeVisible();

      await agentPage.openTracePanel(1);
      const errRow = agentPage.traceRow('mcp_t_events__publish_event', '25ms');
      await expect(errRow).toBeVisible();
      await expect(errRow.getByRole('button', { name: 'Edit' })).toBeHidden();
    } finally {
      await context.close();
    }
  });
});

import { test, expect } from '@playwright/test';
import { StudioPage } from '../../pages/StudioPage';
import { signInBrowserContext } from '../../support/api-helpers';
import { USER_PROFILES } from '../../support/profiles';

test.describe('@feature:studio Studio Control Panel Interactions', () => {
  test('Create menu navigates to new Agent builder and Studio back button returns', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      const studio = new StudioPage(page);
      await studio.expectOverviewReady();

      await studio.openCreateMenuItem('New Agent');
      await expect(page).toHaveURL(/\/workflow-builder\?mode=new&type=agent/);

      const backToStudio = page.getByRole('button', { name: /Studio/i });
      await expect(backToStudio).toBeVisible();
      await backToStudio.click();
      await expect(page).toHaveURL(/\/studio\/agents/);
    } finally {
      await context.close();
    }
  });

  test('Tools catalog defaults to List view for Base Tools, toggles Grid view, and switches sub-tabs', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await page.goto('/studio/tools');

      await expect(page.getByRole('heading', { name: 'Tools & MCP Catalog' })).toBeVisible();
      await expect(page.getByRole('tab', { name: /Base Tools & MCP Servers/i })).toHaveAttribute(
        'aria-selected',
        'true',
      );

      // List view is selected by default and renders the Tool / Node table
      const listViewBtn = page.getByRole('button', { name: 'List view' });
      const gridViewBtn = page.getByRole('button', { name: 'Grid view' });
      await expect(listViewBtn).toHaveAttribute('aria-pressed', 'true');
      await expect(page.getByRole('columnheader', { name: /Tool \/ Node/i })).toBeVisible();

      // Toggle to Grid view -> table disappears and cards render
      await gridViewBtn.click();
      await expect(gridViewBtn).toHaveAttribute('aria-pressed', 'true');
      await expect(page.getByRole('columnheader', { name: /Tool \/ Node/i })).toBeHidden();

      // Switch to Configured Single-Purpose Tools sub-tab
      await page.getByRole('tab', { name: /Configured Single-Purpose Tools/i }).click();
      await expect(page).toHaveURL(/subtab=configured/);
      await expect(page.getByText(/Coming in STORY-AGENT-002/i)).toBeVisible();

      // Switch back via CTA button
      await page.getByRole('button', { name: /Browse Entitled Base Tools/i }).click();
      await expect(page).toHaveURL(/subtab=base-mcp/);
    } finally {
      await context.close();
    }
  });

  test('Workflows & Agents list view matches card information, icons, status badges, and controls, and opens wide JSON Runner', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1280, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await page.route('**/api/studio/assets*', (route) => {
        const url = new URL(route.request().url());
        const requestedType = url.searchParams.get('asset_type') || 'workflow';
        if (requestedType === 'agent') {
          return route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
              items: [
                {
                  id: 'ag-sample-1',
                  name: 'supportTriageAgent',
                  description: 'Autonomous triage agent',
                  asset_type: 'agent',
                  version: 2,
                  is_enabled: true,
                  is_runnable: true,
                  tags: [],
                  bound_model: 'gpt-4o',
                  bound_profile_id: 'prof-2',
                  attached_tools: ['get_tickets', 'post_slack'],
                  attached_tools_count: 2,
                  is_pinned: true,
                  last_run_status: 'completed',
                  avg_latency_ms_24h: 140,
                  runs_24h: 5,
                },
              ],
              total: 1,
              limit: 24,
              offset: 0,
              available_models: [{ id: 'prof-2', name: 'GPT-4o' }],
            }),
          });
        }
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            items: [
              {
                id: 'wf-sample-1',
                name: 'generateSimpleResponse',
                description: '',
                asset_type: 'workflow',
                version: 1,
                is_enabled: true,
                is_runnable: true,
                tags: [],
                bound_model: 'gpt-4o-mini',
                bound_profile_id: 'prof-1',
                attached_tools: ['api_webhook', 'http_request', 'json_transform', 'audit_log'],
                attached_tools_count: 4,
                is_pinned: false,
                last_run_status: 'failed',
                avg_latency_ms_24h: 236,
                runs_24h: 3,
              },
              {
                id: 'wf-sample-2',
                name: 'unentitledDraftFlow',
                description: 'Sample deterministic workflow',
                asset_type: 'workflow',
                version: 3,
                is_enabled: false,
                is_runnable: false,
                tags: [],
                bound_model: null,
                bound_profile_id: null,
                attached_tools: [],
                attached_tools_count: 0,
                is_pinned: false,
                last_run_status: null,
                avg_latency_ms_24h: null,
                runs_24h: 0,
              },
            ],
            total: 2,
            limit: 24,
            offset: 0,
            available_models: [{ id: 'prof-1', name: 'GPT-4o Mini' }],
          }),
        });
      });
      await page.route('**/workflows/wf-sample-1/invocation-spec*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            sample_payload: { request: { query_params: {}, url: 'https://example.com' } },
          }),
        }),
      );

      await page.goto('/studio/workflows');
      await expect(page.getByRole('link', { name: 'generateSimpleResponse' })).toBeVisible();
      await expect(page.getByText(/gpt-4o-mini/)).toBeVisible();

      // Switch to Table view and verify full card-parity columns, icons, badges, and controls
      const tableViewBtn = page.getByRole('button', { name: 'Table view' });
      await tableViewBtn.click();
      await expect(tableViewBtn).toHaveAttribute('aria-pressed', 'true');

      for (const col of ['Name', 'Status', 'Tools', 'Last Run', 'Actions']) {
        await expect(page.getByRole('columnheader', { name: col })).toBeVisible();
      }
      await expect(page.getByRole('columnheader', { name: 'Model' })).toHaveCount(0);
      await expect(page.getByRole('columnheader', { name: 'Description' })).toHaveCount(0);

      const rows = page.locator('tbody tr');
      await expect(rows).toHaveCount(2);

      // Row 1: Workflow icon, Name + inline v1, bound model & "No description provided." under Name, failed · 236ms, 4 Tools popover, Pin + Switch, Overflow menu
      const firstRow = rows.nth(0);
      const firstNameCell = firstRow.getByRole('cell').first();
      await expect(firstNameCell.getByTestId('asset-icon-workflow')).toBeVisible();
      await expect(firstNameCell.getByRole('link', { name: 'generateSimpleResponse' })).toBeVisible();
      await expect(firstNameCell.getByText('v1', { exact: true })).toBeVisible();
      await expect(firstNameCell.getByText('Model: gpt-4o-mini')).toBeVisible();
      await expect(firstNameCell.getByText('No description provided.')).toBeVisible();

      // Verify version sits next to Name (same horizontal line) and Description sits below Name
      const nameBox = await firstNameCell.getByRole('link', { name: 'generateSimpleResponse' }).boundingBox();
      const verBox = await firstNameCell.getByText('v1', { exact: true }).boundingBox();
      const descBox = await firstNameCell.getByText('No description provided.').boundingBox();
      expect(nameBox).not.toBeNull();
      expect(verBox).not.toBeNull();
      expect(descBox).not.toBeNull();
      expect(verBox!.x).toBeGreaterThan(nameBox!.x);
      expect(Math.abs(verBox!.y - nameBox!.y)).toBeLessThan(12);
      expect(descBox!.y).toBeGreaterThan(nameBox!.y + 10);

      await expect(firstRow.getByText('failed · 236ms')).toBeVisible();
      await expect(firstRow.getByRole('button', { name: 'Pin generateSimpleResponse' })).toBeVisible();
      await expect(
        firstRow.getByRole('switch', { name: 'Toggle generateSimpleResponse active status' }),
      ).toHaveAttribute('aria-checked', 'true');

      // Expand attached tools pill in table row and dismiss via Escape
      await firstRow.getByRole('button', { name: '4 Tools' }).click();
      await expect(firstRow.getByText('api_webhook')).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(firstRow.getByText('api_webhook')).toBeHidden();

      // Open "..." overflow menu in table row and verify parity actions
      await firstRow.getByRole('button', { name: 'More actions for generateSimpleResponse' }).click();
      const overflowMenu = firstRow.getByRole('menu');
      await expect(overflowMenu.getByRole('menuitem', { name: 'Duplicate / Clone' })).toBeVisible();
      await expect(overflowMenu.getByRole('menuitem', { name: 'API & Webhook Details' })).toBeVisible();
      await expect(overflowMenu.getByRole('menuitem', { name: 'Export JSON' })).toBeVisible();
      await expect(overflowMenu.getByRole('menuitem', { name: 'Disable' })).toBeVisible();
      await expect(overflowMenu.getByRole('menuitem', { name: 'Delete' })).toBeVisible();
      await page.keyboard.press('Escape');
      await expect(overflowMenu).toBeHidden();

      // Row 2 (negative state): Missing node warning, Disabled switch, "No recent runs", and disabled Run button
      const secondRow = rows.nth(1);
      await expect(secondRow).toContainText('v3');
      await expect(secondRow).toContainText('Missing node');
      await expect(secondRow.getByText('Sample deterministic workflow')).toBeVisible();
      await expect(secondRow.getByText('No recent runs')).toBeVisible();
      await expect(
        secondRow.getByRole('switch', { name: 'Toggle unentitledDraftFlow active status' }),
      ).toHaveAttribute('aria-checked', 'false');
      await expect(secondRow.getByRole('button', { name: 'Run' })).toBeDisabled();

      // Open Run drawer from Row 1: Chat Mode must be hidden, drawer wide (~760px), and Run Execution bottom-aligned
      await firstRow.getByRole('button', { name: 'Run' }).click();
      const dialog = page.getByRole('dialog', { name: 'Run generateSimpleResponse' });
      await expect(dialog).toBeVisible();
      await expect(dialog.getByRole('button', { name: /Chat Mode/i })).toHaveCount(0);

      const jsonEditor = dialog.getByLabel('Input Payload (JSON)');
      const runExecBtn = dialog.getByRole('button', { name: 'Run Execution' });
      await expect(jsonEditor).toBeVisible();
      await expect(runExecBtn).toBeVisible();

      const editorBox = await jsonEditor.boundingBox();
      const btnBox = await runExecBtn.boundingBox();
      expect(editorBox).not.toBeNull();
      expect(btnBox).not.toBeNull();
      // Wide desktop drawer gives the JSON editor >= 650px width and places Run Execution near the bottom of the 900px viewport
      expect(editorBox!.width).toBeGreaterThanOrEqual(650);
      expect(btnBox!.y).toBeGreaterThan(750);

      // Navigate to /studio/agents and verify Agent icon + completed · 140ms badge in Table view
      await page.goto('/studio/agents');
      await page.getByRole('button', { name: 'Table view' }).click();
      const agentRow = page.locator('tbody tr').first();
      await expect(agentRow.getByTestId('asset-icon-agent')).toBeVisible();
      await expect(agentRow.getByText('Autonomous triage agent')).toBeVisible();
      await expect(agentRow.getByText('completed · 140ms')).toBeVisible();
      await expect(agentRow.getByRole('button', { name: 'Unpin supportTriageAgent' })).toHaveAttribute(
        'aria-pressed',
        'true',
      );
    } finally {
      await context.close();
    }
  });

  test('@negative Runs page shows Run ID under Asset with copy icon, reverse chronological order, and disables Replay with tooltip on other users runs', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    await context.grantPermissions(['clipboard-read', 'clipboard-write']);
    const page = await context.newPage();
    try {
      const session = await signInBrowserContext(context, page, request, USER_PROFILES.workflow_designer);
      const myUserId = session.userId;

      await page.route('**/api/studio/runs*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            items: [
              {
                trace_id: 'trace-newest-other-user-999',
                workflow_id: 'wf-1',
                workflow_name: 'Admin Billing Flow',
                asset_type: 'workflow',
                status: 'completed',
                source: 'api',
                latency_ms: 140,
                nodes_executed: 3,
                user_id: 'other-user-id-000',
                timestamp: Date.now() / 1000 - 30,
                timestamp_iso: new Date(Date.now() - 30_000).toISOString(),
              },
              {
                trace_id: 'trace-older-own-user-111',
                workflow_id: 'wf-2',
                workflow_name: 'Designer Triage Flow',
                asset_type: 'workflow',
                status: 'completed',
                source: 'studio_runner',
                latency_ms: 210,
                nodes_executed: 2,
                user_id: myUserId,
                timestamp: Date.now() / 1000 - 300,
                timestamp_iso: new Date(Date.now() - 300_000).toISOString(),
              },
            ],
            total: 2,
            limit: 25,
            offset: 0,
            summary: {
              total_runs: 2,
              success_count: 2,
              failure_count: 0,
              running_count: 0,
              success_rate_pct: 100,
              avg_latency_ms: 175,
              p95_latency_ms: 210,
              total_tokens: 0,
              avg_tokens_per_run: 0,
              avg_iterations: 1,
              window_minutes: 1440,
            },
            assets_filter_options: [],
            traces_degraded: false,
          }),
        }),
      );

      await page.goto('/studio/runs');
      await expect(page.getByRole('heading', { name: 'Runs & Profiling' })).toBeVisible();

      // Separate Trace ID column is removed; Ran At column is shown
      await expect(page.getByRole('columnheader', { name: 'Trace ID' })).toHaveCount(0);
      await expect(page.getByRole('columnheader', { name: 'Ran At' })).toBeVisible();

      // Verify reverse chronological row order (newest row first, older row second)
      const rows = page.locator('tbody tr');
      await expect(rows).toHaveCount(2);
      await expect(rows.nth(0)).toContainText('Admin Billing Flow');
      await expect(rows.nth(0)).toContainText('trace-newest-other-user-999');
      await expect(rows.nth(1)).toContainText('Designer Triage Flow');
      await expect(rows.nth(1)).toContainText('trace-older-own-user-111');

      // Clicking copy icon copies Run ID to clipboard and shows feedback toast
      await rows
        .nth(0)
        .getByRole('button', { name: 'Copy run ID trace-newest-other-user-999' })
        .click();
      await expect(page.getByText('Run ID copied to clipboard.')).toBeVisible();
      const copiedText = await page.evaluate(() => navigator.clipboard.readText());
      expect(copiedText).toBe('trace-newest-other-user-999');

      // Other user's run has Replay disabled with explanatory tooltip; designer's own run has Replay enabled
      const otherUserReplay = rows.nth(0).getByRole('button', { name: /Replay/i });
      await expect(otherUserReplay).toBeDisabled();
      await expect(otherUserReplay).toHaveAttribute(
        'title',
        "Not allowed to replay another user's workflow",
      );

      const ownRunReplay = rows.nth(1).getByRole('button', { name: /Replay/i });
      await expect(ownRunReplay).toBeEnabled();
      await expect(ownRunReplay).toHaveAttribute('title', 'Replay execution');
    } finally {
      await context.close();
    }
  });

  test('Global search displays grouped results popover and clears on Escape', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      const studio = new StudioPage(page);
      await studio.expectOverviewReady();

      await studio.globalSearchInput.fill('a');
      const resultsRegion = page.getByRole('region', { name: 'Global search results' });
      await expect(resultsRegion).toBeVisible();

      await page.keyboard.press('Escape');
      await expect(resultsRegion).toBeHidden();
    } finally {
      await context.close();
    }
  });

  test('Responsive mobile viewport renders sticky bottom navigation', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 375, height: 812 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      const studio = new StudioPage(page);
      await studio.expectOverviewReady();
      await expect(studio.mobileBottomNav).toBeVisible();
      await expect(studio.sidebarNav).toBeHidden();

      // Verify compact mobile inline margin (12px) and zero horizontal overflow
      const mainContent = page.getByRole('main');
      await expect(mainContent).toHaveCSS('margin-inline-start', '12px');
      await expect(mainContent).toHaveCSS('margin-inline-end', '12px');
      const hasOverflow = await page.evaluate(
        () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
      );
      expect(hasOverflow).toBe(false);
    } finally {
      await context.close();
    }
  });

  test('Wide desktop viewport keeps Studio main-content inline margins compact at 24px without horizontal overflow', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1680, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      const studio = new StudioPage(page);
      await studio.expectOverviewReady();

      const mainContent = page.getByRole('main');
      await expect(mainContent).toHaveCSS('margin-inline-start', '24px');
      await expect(mainContent).toHaveCSS('margin-inline-end', '24px');
      const hasOverflow = await page.evaluate(
        () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
      );
      expect(hasOverflow).toBe(false);
    } finally {
      await context.close();
    }
  });

  test('@negative Studio overview shows retry banner when overview API fails', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await page.route('**/api/studio/overview*', (route) =>
        route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'Simulated Studio failure' }),
        }),
      );
      await page.goto('/studio');
      await expect(page.getByText(/Unable to load Studio overview metrics/i)).toBeVisible({
        timeout: 15_000,
      });
      await expect(page.getByRole('button', { name: 'Retry' })).toBeVisible();
    } finally {
      await context.close();
    }
  });

  test('Client rebranding via globals.css --primary and --secondary dynamically updates Studio and Landing UI', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      const studio = new StudioPage(page);
      await studio.expectOverviewReady();

      // Override globals.css client theme tokens at runtime to simulate client rebranding
      await page.evaluate(() => {
        document.documentElement.style.setProperty('--primary', '#0c4a6e');
        document.documentElement.style.setProperty('--secondary', '#f0f9ff');
      });

      const createBtn = page.getByRole('button', { name: /^Create$/i });
      await expect(createBtn).toHaveCSS('background-color', 'rgb(12, 74, 110)');
      await expect(createBtn).toHaveCSS('color', 'rgb(240, 249, 255)');
      await expect(studio.globalSearchInput).toHaveCSS('background-color', 'rgb(240, 249, 255)');

      // Verify Landing page primary CTA also honors globals.css client theme variables
      await page.goto('/');
      await page.evaluate(() => {
        document.documentElement.style.setProperty('--primary', '#0c4a6e');
        document.documentElement.style.setProperty('--secondary', '#f0f9ff');
      });
      const startFreeLink = page.getByRole('link', { name: /Start Free/i });
      await expect(startFreeLink).toHaveCSS('background-color', 'rgb(12, 74, 110)');
      await expect(startFreeLink).toHaveCSS('color', 'rgb(240, 249, 255)');
    } finally {
      await context.close();
    }
  });
});

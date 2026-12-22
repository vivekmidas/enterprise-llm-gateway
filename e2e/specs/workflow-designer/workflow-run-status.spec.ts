import { test, expect } from '@playwright/test';
import { WorkflowBuilderPage } from '../../pages/WorkflowBuilderPage';
import { signInBrowserContext } from '../../support/api-helpers';
import { USER_PROFILES } from '../../support/profiles';

/**
 * STORY-OBS-CLEAR-001: Verifies Workflow Builder nodes load in an idle/Ready state
 * (even when legacy executionStatus='success' was persisted), transition to Done/Err
 * only after running, and reset via Clear controls in both the Run Log dialog and
 * right-aligned toolbar.
 */
test.describe('@feature:workflow-builder Workflow Builder Run Status & Clear Controls', () => {
  test('Nodes load idle without Done badges, transition on Run, and clear from both Toolbar and Run Log dialog', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);

      // Mock workflow definition containing legacy persisted executionStatus='success' and output
      await page.route('**/workflows/wf-clear-status-e2e*', (route) => {
        const url = new URL(route.request().url());
        if (url.pathname.endsWith('/invocation-spec')) {
          return route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
              workflow_id: 'wf-clear-status-e2e',
              endpoint_path: '/run/workflows/tenant-1/wf-clear-status-e2e',
              headers: {},
              input_contract: { rules: [] },
              sample_payload: {},
            }),
          });
        }
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            id: 'wf-clear-status-e2e',
            name: 'Order Triage Pipeline',
            version: 1,
            category: 'default',
            is_enabled: false,
            asset_type: 'workflow',
            nodes_structure: [
              {
                id: 'trigger-node-1',
                type: 'custom',
                position: { x: 100, y: 180 },
                data: {
                  name: 'webhook_trigger',
                  label: 'Webhook Entry',
                  node_type: 'TRIGGER',
                  category: 'Trigger',
                  executionStatus: 'success',
                  output: { message: 'Legacy stale output that must not appear on load' },
                  user_properties: {},
                },
              },
              {
                id: 'llm-node-2',
                type: 'custom',
                position: { x: 420, y: 180 },
                data: {
                  name: 'response_llm',
                  label: 'Draft Reply LLM',
                  node_type: 'TOOL',
                  category: 'LLM',
                  executionStatus: 'success',
                  output: { message: 'Legacy stale LLM output' },
                  user_properties: {},
                },
              },
            ],
            edges: [
              {
                id: 'e-1-2',
                source: 'trigger-node-1',
                target: 'llm-node-2',
                sourceHandle: 'source-right',
                targetHandle: 'target-left',
              },
            ],
          }),
        });
      });

      const builder = new WorkflowBuilderPage(page);
      await page.goto('/workflow-builder?workflowId=wf-clear-status-e2e');
      await builder.expectReady();

      const triggerCard = builder.canvas.locator('.react-flow__node').filter({ hasText: 'Webhook Entry' });
      const llmCard = builder.canvas.locator('.react-flow__node').filter({ hasText: 'Draft Reply LLM' });

      // 1. On initial load: both nodes show Ready, zero Done/Err badges, no stale output, no Clear Run button or Run Log
      await expect(triggerCard).toBeVisible();
      await expect(llmCard).toBeVisible();
      await expect(triggerCard.getByText('Ready')).toBeVisible();
      await expect(llmCard.getByText('Ready')).toBeVisible();
      await expect(triggerCard.getByText('Done')).toBeHidden();
      await expect(llmCard.getByText('Done')).toBeHidden();
      await expect(page.getByText('Legacy stale output that must not appear on load')).toBeHidden();
      await expect(builder.clearRunToolbarButton).toBeHidden();
      await expect(builder.runLogDialog).toBeHidden();

      // 2. Execute workflow: nodes transition to Done, Run Log opens, and Clear Run appears rightmost on toolbar
      await builder.runButton.click();
      await expect(triggerCard.getByText('Done')).toBeVisible({ timeout: 10_000 });
      await expect(llmCard.getByText('Done')).toBeVisible({ timeout: 10_000 });
      await expect(builder.runLogDialog).toBeVisible();
      await expect(builder.runLogDialog.getByText('2 steps')).toBeVisible();
      // Run Log shows user-set labels instead of internal node names, and node icons instead of category text pills
      await expect(builder.runLogDialog.getByText('Webhook Entry', { exact: true })).toBeVisible();
      await expect(builder.runLogDialog.getByText('Draft Reply LLM', { exact: true })).toBeVisible();
      await expect(builder.runLogDialog.getByText('webhook_trigger')).toBeHidden();
      await expect(builder.runLogDialog.getByText('response_llm')).toBeHidden();
      await expect(builder.runLogDialog.locator('[aria-label="Trigger"] svg')).toBeVisible();
      await expect(builder.runLogDialog.locator('[aria-label="LLM"] svg')).toBeVisible();
      await expect(builder.runLogClearButton).toBeVisible();
      await expect(builder.clearRunToolbarButton).toBeVisible();

      // Verify Clear Run is right-aligned (positioned to the right of Run button on toolbar)
      const runBox = await builder.runButton.boundingBox();
      const clearBox = await builder.clearRunToolbarButton.boundingBox();
      expect(runBox).not.toBeNull();
      expect(clearBox).not.toBeNull();
      expect(clearBox!.x).toBeGreaterThan(runBox!.x);

      // 3. Clicking 'X' (Hide run log) hides only the Run Log dialog while keeping Done badges and toolbar Clear Run
      await builder.runLogHideButton.click();
      await expect(builder.runLogDialog).toBeHidden();
      await expect(triggerCard.getByText('Done')).toBeVisible();
      await expect(llmCard.getByText('Done')).toBeVisible();
      await expect(builder.clearRunToolbarButton).toBeVisible();

      // 4. Clicking toolbar Clear Run resets all node badges/outputs back to Ready and hides Clear Run
      await builder.clearRunToolbarButton.click();
      await expect(triggerCard.getByText('Done')).toBeHidden();
      await expect(llmCard.getByText('Done')).toBeHidden();
      await expect(triggerCard.getByText('Ready')).toBeVisible();
      await expect(llmCard.getByText('Ready')).toBeVisible();
      await expect(builder.clearRunToolbarButton).toBeHidden();

      // 5. Run a second time and clear directly from the Run Log dialog's Clear button
      await builder.runButton.click();
      await expect(builder.runLogDialog).toBeVisible();
      await expect(builder.runLogDialog.getByText('2 steps')).toBeVisible({ timeout: 10_000 });
      await expect(llmCard.getByText('Done')).toBeVisible({ timeout: 10_000 });

      await builder.runLogClearButton.click();
      await expect(builder.runLogDialog).toBeHidden();
      await expect(triggerCard.getByText('Done')).toBeHidden();
      await expect(llmCard.getByText('Done')).toBeHidden();
      await expect(triggerCard.getByText('Ready')).toBeVisible();
      await expect(llmCard.getByText('Ready')).toBeVisible();
      await expect(builder.clearRunToolbarButton).toBeHidden();
    } finally {
      await context.close();
    }
  });

  test('Negative & persistence check: failed node displays Err badge and Save strips transient execution fields', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);

      let capturedSavePayload: any = null;

      await page.route('**/workflows/wf-fail-save-e2e*', (route) => {
        const url = new URL(route.request().url());
        if (url.pathname.endsWith('/invocation-spec')) {
          return route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({ workflow_id: 'wf-fail-save-e2e', headers: {} }),
          });
        }
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            id: 'wf-fail-save-e2e',
            name: 'Failure Guard Pipeline',
            version: 1,
            category: 'default',
            is_enabled: false,
            asset_type: 'workflow',
            nodes_structure: [
              {
                id: 'trigger-1',
                type: 'custom',
                position: { x: 100, y: 180 },
                data: {
                  name: 'webhook_trigger',
                  label: 'Start Trigger',
                  node_type: 'TRIGGER',
                  category: 'Trigger',
                  user_properties: {},
                },
              },
              {
                id: 'end-fail-2',
                type: 'custom',
                position: { x: 420, y: 180 },
                data: {
                  name: 'failure_end',
                  label: 'Reject Outcome',
                  node_type: 'TOOL',
                  category: 'End',
                  outcome: 'failure',
                  user_properties: {},
                },
              },
            ],
            edges: [
              {
                id: 'e-1-2',
                source: 'trigger-1',
                target: 'end-fail-2',
                sourceHandle: 'source-right',
                targetHandle: 'target-left',
              },
            ],
          }),
        });
      });

      await page.route('**/workflows', async (route) => {
        if (route.request().method() === 'POST') {
          capturedSavePayload = JSON.parse(route.request().postData() || '{}');
          return route.fulfill({
            status: 201,
            contentType: 'application/json',
            body: JSON.stringify({
              id: 'wf-fail-save-e2e',
              name: 'Failure Guard Pipeline',
              version: 2,
            }),
          });
        }
        return route.continue();
      });

      const builder = new WorkflowBuilderPage(page);
      await page.goto('/workflow-builder?workflowId=wf-fail-save-e2e');
      await builder.expectReady();

      const triggerCard = builder.canvas.locator('.react-flow__node').filter({ hasText: 'Start Trigger' });
      const failEndCard = builder.canvas.locator('.react-flow__node').filter({ hasText: 'Reject Outcome' });

      // Run workflow -> trigger succeeds (Done), failure End node marks Err
      await builder.runButton.click();
      await expect(triggerCard.getByText('Done', { exact: true })).toBeVisible({ timeout: 10_000 });
      await expect(failEndCard.getByText('Err', { exact: true })).toBeVisible({ timeout: 10_000 });
      await expect(builder.runLogDialog).toBeVisible();

      // Save workflow while Done/Err badges are active on canvas -> payload must strip transient fields
      await builder.saveButton.click();
      await expect
        .poll(() => capturedSavePayload !== null, { timeout: 5_000 })
        .toBe(true);

      for (const savedNode of capturedSavePayload.nodes) {
        expect(savedNode.data.executionStatus).toBeUndefined();
        expect(savedNode.data.output).toBeUndefined();
        expect(savedNode.data.error).toBeUndefined();
      }
    } finally {
      await context.close();
    }
  });
});

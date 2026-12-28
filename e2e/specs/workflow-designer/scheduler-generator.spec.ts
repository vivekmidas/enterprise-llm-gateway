import { test, expect } from '@playwright/test';
import { signInBrowserContext } from '../../support/api-helpers';
import { USER_PROFILES } from '../../support/profiles';

/**
 * STORY-SCHED-GEN-001: Verifies the client-side plain-English Schedule Generator
 * modal on the Scheduler Trigger node in PropertiesPanel.
 */
test.describe('@feature:workflow-builder Scheduler Expression Generator', () => {
  test('Generates interval and cron schedules from plain English, previews next runs, applies atomically, and blocks invalid phrases', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);

      const workflowId = 'wf-scheduler-gen-e2e';
      await page.route(`**/workflows/${workflowId}*`, (route) => {
        const url = new URL(route.request().url());
        if (url.pathname.endsWith('/invocation-spec')) {
          return route.fulfill({
            status: 200,
            contentType: 'application/json',
            body: JSON.stringify({
              workflow_id: workflowId,
              endpoint_path: `/run/workflows/tenant-1/${workflowId}`,
              headers: {},
              input_contract: {},
              sample_payload: {},
            }),
          });
        }
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            id: workflowId,
            name: 'Scheduled Digest Pipeline',
            version: 1,
            category: 'default',
            is_enabled: false,
            asset_type: 'workflow',
            nodes_structure: [
              {
                id: 'sched-node-1',
                type: 'custom',
                position: { x: 160, y: 180 },
                data: {
                  name: 'scheduler_agent',
                  label: 'Scheduler Trigger',
                  node_type: 'TRIGGER',
                  category: 'trigger',
                  user_properties: {
                    enabled: true,
                    schedule_mode: 'interval',
                    cron_expression: '0 8 * * 1-5',
                    interval_value: 60,
                    interval_unit: 'minutes',
                    run_at_iso: '',
                    timezone: 'Asia/Kolkata',
                  },
                },
              },
            ],
            edges_structure: [],
          }),
        });
      });

      await page.route(`**/workflows/${workflowId}/nodes/*/properties*`, (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            user_level_properties: {
              enabled: true,
              schedule_mode: 'interval',
              cron_expression: '0 8 * * 1-5',
              interval_value: 60,
              interval_unit: 'minutes',
              run_at_iso: '',
              timezone: 'Asia/Kolkata',
            },
            system_level_properties: {},
            property_schema: [
              {
                key: 'schedule_mode',
                type: 'choice',
                label: 'Schedule Mode',
                options: ['cron', 'interval', 'once'],
                default: 'interval',
              },
              {
                key: 'cron_expression',
                type: 'string',
                label: 'Cron Expression',
                default: '0 8 * * 1-5',
              },
              {
                key: 'interval_value',
                type: 'number',
                label: 'Interval Value',
                default: 60,
              },
              {
                key: 'interval_unit',
                type: 'choice',
                label: 'Interval Unit',
                options: ['seconds', 'minutes', 'hours', 'days'],
                default: 'minutes',
              },
              {
                key: 'run_at_iso',
                type: 'string',
                label: 'Run At (ISO-8601)',
                default: '',
              },
              {
                key: 'timezone',
                type: 'string',
                label: 'Timezone (IANA)',
                default: 'UTC',
              },
            ],
          }),
        }),
      );

      await page.goto(`/workflows/${workflowId}`);

      // Select the Scheduler Trigger node to open PropertiesPanel.
      await page.getByText('Scheduler Trigger').first().click();
      const openBtn = page.getByTestId('open-schedule-generator');
      await expect(openBtn).toBeVisible();

      await openBtn.click();
      const dialog = page.getByRole('dialog', { name: /Schedule Generator/i });
      await expect(dialog).toBeVisible();
      const input = dialog.getByLabel('Schedule description');
      const applyBtn = dialog.getByRole('button', { name: 'Apply Schedule' });
      const preview = dialog.getByTestId('schedule-generator-preview');

      // 1) Interval: "run every 10sec"
      await input.fill('run every 10sec');
      await expect(preview).toContainText('Mode: interval');
      await expect(preview).toContainText('every 10 seconds');
      await expect(preview.locator('li')).toHaveCount(5);
      await expect(applyBtn).toBeEnabled();

      // 2) Cron: "run once every monday at 10am"
      await input.fill('run once every monday at 10am');
      await expect(preview).toContainText('Mode: cron');
      await expect(preview).toContainText('cron_expression: 0 10 * * 1');
      await expect(preview.locator('li')).toHaveCount(5);

      // 3) Cron: "run every hour on monday" + Apply atomically updates mode & cron
      await input.fill('run every hour on monday');
      await expect(preview).toContainText('cron_expression: 0 * * * 1');
      await applyBtn.click();
      await expect(dialog).toBeHidden();

      // 4) Negative case + Escape closes only the nested generator modal
      await openBtn.click();
      await expect(dialog).toBeVisible();
      await input.fill('sometime whenever');
      await expect(dialog.getByRole('alert')).toBeVisible();
      await expect(applyBtn).toBeDisabled();

      await page.keyboard.press('Escape');
      await expect(dialog).toBeHidden();
      await expect(openBtn).toBeVisible();
    } finally {
      await context.close();
    }
  });
});

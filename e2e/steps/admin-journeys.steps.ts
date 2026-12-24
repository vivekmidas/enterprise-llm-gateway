import crypto from 'node:crypto';
import { When, Then } from '@cucumber/cucumber';
import { expect } from '@playwright/test';
import { AdminCustomersPage } from '../pages/AdminCustomersPage';
import { WorkflowBuilderPage } from '../pages/WorkflowBuilderPage';
import { cleanupCustomerById, loginViaApi } from '../support/api-helpers';
import { API_URL, USER_PROFILES } from '../support/profiles';
import { GatewayWorld } from '../support/world';

interface AdminJourneyState {
  tenantName?: string;
  tenantId?: string;
  apiKeyName?: string;
  apiKeyId?: string;
}

function getJourneyState(world: GatewayWorld): AdminJourneyState {
  const keyed = world as GatewayWorld & { adminJourneyState?: AdminJourneyState };
  if (!keyed.adminJourneyState) {
    keyed.adminJourneyState = {};
  }
  return keyed.adminJourneyState;
}

When('I reload the page', async function (this: GatewayWorld) {
  await this.page.reload({ waitUntil: 'domcontentloaded' });
});

When('I create a test tenant named {string}', async function (this: GatewayWorld, baseName: string) {
  const state = getJourneyState(this);
  const suffix = crypto.randomUUID().slice(0, 6);
  const tenantName = `${baseName} ${suffix}`;
  state.tenantName = tenantName;

  const customersPage = new AdminCustomersPage(this.page);
  await expect(customersPage.heading).toBeVisible({ timeout: 15_000 });
  await this.page.getByRole('button', { name: /Add Customer/i }).click();

  const modalHeading = this.page.getByRole('heading', { name: 'Add Customer Tenant' });
  await expect(modalHeading).toBeVisible({ timeout: 10_000 });

  await this.page.getByPlaceholder('e.g. Acme Corp').fill(tenantName);

  const createResPromise = this.page.waitForResponse(
    (res) =>
      res.request().method() === 'POST' &&
      new URL(res.url()).pathname === '/admin/customers' &&
      res.ok(),
  );

  await this.page.getByRole('button', { name: 'Create Customer' }).click();
  const createRes = await createResPromise;
  const created = await createRes.json();
  if (created?.id) {
    const id = String(created.id);
    state.tenantId = id;
    this.registerCleanup(async () => {
      await cleanupCustomerById(this.apiRequest, id);
    });
  }

  await expect(customersPage.tenantRow(tenantName)).toBeVisible({ timeout: 10_000 });
});

Then('the created test tenant should persist after reload', async function (this: GatewayWorld) {
  const state = getJourneyState(this);
  if (!state.tenantName) {
    throw new Error('No test tenant was created earlier in this scenario.');
  }
  await this.page.reload({ waitUntil: 'domcontentloaded' });
  const customersPage = new AdminCustomersPage(this.page);
  await expect(customersPage.heading).toBeVisible({ timeout: 15_000 });
  await expect(customersPage.tenantRow(state.tenantName)).toBeVisible({ timeout: 15_000 });
});

When('I open node allotment for the created test tenant', async function (this: GatewayWorld) {
  const state = getJourneyState(this);
  if (!state.tenantName) {
    throw new Error('No test tenant was created earlier in this scenario.');
  }
  const customersPage = new AdminCustomersPage(this.page);
  await customersPage.manageNodesIconButton(state.tenantName).click();
});

Then('the tenant node management view should be visible', async function (this: GatewayWorld) {
  const main = this.page.locator('#main-content');
  await expect(main).toBeVisible({ timeout: 10_000 });
  await expect(
    this.page.getByRole('button', { name: /^Back$/i }).or(this.page.getByRole('heading', { name: /Nodes/i })),
  ).toBeVisible({ timeout: 15_000 });
});

When('I generate an API key named {string}', async function (this: GatewayWorld, baseName: string) {
  const state = getJourneyState(this);
  const suffix = crypto.randomUUID().slice(0, 6);
  const keyName = `${baseName} ${suffix}`;
  state.apiKeyName = keyName;

  await this.page.getByRole('button', { name: /Generate API Key/i }).click();
  await expect(this.page.getByRole('heading', { name: 'Generate New API Key' })).toBeVisible({
    timeout: 10_000,
  });

  await this.page.getByPlaceholder('e.g. CRM Sync Bot, Legal Client Plant').fill(keyName);

  const createResPromise = this.page.waitForResponse(
    (res) =>
      res.request().method() === 'POST' &&
      new URL(res.url()).pathname.includes('/api-keys') &&
      res.ok(),
  );

  await this.page.getByRole('button', { name: 'Generate Key', exact: true }).click();
  const createRes = await createResPromise;
  const created = await createRes.json();
  if (created?.id) {
    const keyId = String(created.id);
    state.apiKeyId = keyId;
    this.registerCleanup(async () => {
      const admin = await loginViaApi(this.apiRequest, USER_PROFILES.system_admin);
      await this.apiRequest.delete(`${API_URL}/admin/api-keys/${keyId}`, {
        headers: { Authorization: `Bearer ${admin.token}` },
      });
    });
  }

  await expect(
    this.page.getByRole('heading', { name: 'API Key Successfully Generated' }),
  ).toBeVisible({ timeout: 10_000 });
  await this.page.getByRole('button', { name: 'I have saved this key' }).click();
});

Then('the generated API key should persist after reload', async function (this: GatewayWorld) {
  const state = getJourneyState(this);
  if (!state.apiKeyName) {
    throw new Error('No API key was generated earlier in this scenario.');
  }
  await this.page.reload({ waitUntil: 'domcontentloaded' });
  await expect(this.page.getByRole('heading', { name: 'API Keys' })).toBeVisible({
    timeout: 15_000,
  });
  await expect(this.page.locator('tbody tr').filter({ hasText: state.apiKeyName })).toBeVisible({
    timeout: 15_000,
  });
});

When('I revoke the generated API key', async function (this: GatewayWorld) {
  const state = getJourneyState(this);
  if (!state.apiKeyName) {
    throw new Error('No API key was generated earlier in this scenario.');
  }
  const row = this.page.locator('tbody tr').filter({ hasText: state.apiKeyName });
  await expect(row).toBeVisible({ timeout: 10_000 });

  this.page.once('dialog', (dialog) => {
    void dialog.accept();
  });

  await row.locator('button[title="Revoke key"]').click();
});

Then('the generated API key should be marked revoked or removed', async function (this: GatewayWorld) {
  const state = getJourneyState(this);
  if (!state.apiKeyName) {
    throw new Error('No API key was generated earlier in this scenario.');
  }
  const row = this.page.locator('tbody tr').filter({ hasText: state.apiKeyName });
  const rowCount = await row.count();
  if (rowCount > 0) {
    await expect(row.first()).toContainText(/revoked|inactive/i, { timeout: 10_000 });
  }
});

Then('I should see the workflow builder toolbar actions', async function (this: GatewayWorld) {
  const builderPage = new WorkflowBuilderPage(this.page);
  await expect(builderPage.saveButton).toBeVisible({ timeout: 15_000 });
  await expect(builderPage.runButton).toBeVisible({ timeout: 15_000 });
});

Then('the resources catalog should load without errors', async function (this: GatewayWorld) {
  await expect(this.page.getByText(/failed to load/i)).toHaveCount(0);
  expect(this.pageErrors, `Uncaught page errors: ${this.pageErrors.join('; ')}`).toEqual([]);
});

When('I search resources for {string}', async function (this: GatewayWorld, query: string) {
  const input = this.page.getByPlaceholder('Search resources or URIs...');
  await expect(input).toBeVisible({ timeout: 10_000 });
  await input.fill(query);
});

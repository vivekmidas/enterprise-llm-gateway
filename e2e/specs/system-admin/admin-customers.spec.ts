import crypto from 'node:crypto';
import { test, expect } from '@playwright/test';
import { AdminCustomersPage } from '../../pages/AdminCustomersPage';
import {
  cleanupCustomerById,
  createCustomerViaApi,
  signInBrowserContext,
} from '../../support/api-helpers';
import { USER_PROFILES } from '../../support/profiles';

test.describe('Admin Customers Protection, Icons & Bulk Delete @feature:admin-customers', () => {
  test('renders icon actions, locks/unlocks tenant in Details & Info, and guards deletion', async ({
    context,
    page,
    request,
  }) => {
    const suffix = crypto.randomUUID().slice(0, 8);
    const tenantName = `PW Protect Tenant ${suffix}`;
    const created = await createCustomerViaApi(request, {
      name: tenantName,
      domain: `pw-protect-${suffix}.test`,
    });

    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.system_admin);
      const customersPage = new AdminCustomersPage(page);
      await customersPage.goto();

      // 1. Row displays icon buttons for Add User, Manage Nodes, and enabled Delete bin
      const row = customersPage.tenantRow(tenantName);
      await expect(row).toBeVisible();
      await expect(customersPage.addUserIconButton(tenantName)).toBeVisible();
      await expect(customersPage.manageNodesIconButton(tenantName)).toBeVisible();
      await expect(customersPage.deleteIconButton(tenantName, false)).toBeEnabled();
      await expect(customersPage.rowLockBadge(tenantName)).toBeHidden();

      // 2. Open tenant -> Details & Info tab -> Lock Tenant
      await customersPage.openTenantDetails(tenantName);
      await expect(page.getByText('Unprotected (Unlocked)')).toBeVisible();
      await page.getByRole('button', { name: 'Lock Tenant' }).click();
      await expect(page.getByText('Protected (Locked)')).toBeVisible();
      await expect(
        page.getByRole('button', { name: `Delete ${tenantName} (protected)` }),
      ).toBeDisabled();

      // 3. Return to table -> verify Lock badge + disabled Delete bin icon
      await customersPage.clickBackToList();
      await expect(customersPage.rowLockBadge(tenantName)).toBeVisible();
      const protectedDeleteBtn = customersPage.deleteIconButton(tenantName, true);
      await expect(protectedDeleteBtn).toBeDisabled();
      await expect(protectedDeleteBtn).toHaveAttribute('title', 'Tenant is protected');

      // 4. Reload verifies persisted protection state from backend
      await page.reload();
      await expect(customersPage.rowLockBadge(tenantName)).toBeVisible();
      await expect(customersPage.deleteIconButton(tenantName, true)).toBeDisabled();

      // 5. Unlock inside Details & Info -> return -> delete via Delete bin icon
      await customersPage.openTenantDetails(tenantName);
      await page.getByRole('button', { name: 'Unlock Tenant' }).click();
      await expect(page.getByText('Unprotected (Unlocked)')).toBeVisible();

      await customersPage.clickBackToList();
      await expect(customersPage.rowLockBadge(tenantName)).toBeHidden();
      const enabledDeleteBtn = customersPage.deleteIconButton(tenantName, false);
      await expect(enabledDeleteBtn).toBeEnabled();

      page.once('dialog', (dialog) => dialog.accept());
      await enabledDeleteBtn.click();
      await expect(customersPage.tenantRow(tenantName)).toBeHidden();
    } finally {
      await cleanupCustomerById(request, created.id);
    }
  });

  test('Select All exempts protected tenants and bulk deletes selected unprotected tenants in dev', async ({
    context,
    page,
    request,
  }) => {
    const suffix = crypto.randomUUID().slice(0, 8);
    const freeOne = await createCustomerViaApi(request, {
      name: `PW Bulk Free A ${suffix}`,
      is_protected: false,
    });
    const freeTwo = await createCustomerViaApi(request, {
      name: `PW Bulk Free B ${suffix}`,
      is_protected: false,
    });
    const lockedOne = await createCustomerViaApi(request, {
      name: `PW Bulk Locked ${suffix}`,
      is_protected: true,
    });

    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.system_admin);
      const customersPage = new AdminCustomersPage(page);
      await customersPage.goto();

      // 1. Select All checkbox is visible in dev; protected tenant checkbox is disabled
      await expect(customersPage.selectAllCheckbox).toBeVisible();
      await expect(customersPage.rowCheckbox(lockedOne.name)).toBeDisabled();
      await expect(customersPage.rowCheckbox(freeOne.name)).toBeEnabled();
      await expect(customersPage.rowCheckbox(freeTwo.name)).toBeEnabled();

      // 2. Clicking Select All checks unprotected tenants and NEVER checks protected tenants
      await customersPage.selectAllCheckbox.check();
      await expect(customersPage.rowCheckbox(freeOne.name)).toBeChecked();
      await expect(customersPage.rowCheckbox(freeTwo.name)).toBeChecked();
      await expect(customersPage.rowCheckbox(lockedOne.name)).not.toBeChecked();

      // 3. Uncheck Select All, then select only our 2 isolated test tenants to bulk delete safely
      await customersPage.selectAllCheckbox.uncheck();
      await expect(customersPage.rowCheckbox(freeOne.name)).not.toBeChecked();

      await customersPage.rowCheckbox(freeOne.name).check();
      await customersPage.rowCheckbox(freeTwo.name).check();
      const bulkDeleteBtn = customersPage.deleteSelectedButton(2);
      await expect(bulkDeleteBtn).toBeVisible();

      page.once('dialog', (dialog) => dialog.accept());
      await bulkDeleteBtn.click();

      // 4. Both selected unprotected tenants are removed; protected tenant remains intact
      await expect(customersPage.tenantRow(freeOne.name)).toBeHidden();
      await expect(customersPage.tenantRow(freeTwo.name)).toBeHidden();
      await expect(customersPage.tenantRow(lockedOne.name)).toBeVisible();
      await expect(customersPage.rowLockBadge(lockedOne.name)).toBeVisible();
    } finally {
      await cleanupCustomerById(request, freeOne.id);
      await cleanupCustomerById(request, freeTwo.id);
      await cleanupCustomerById(request, lockedOne.id);
    }
  });

  test('hides Select All bulk delete controls when disabled by system config (non-dev)', async ({
    context,
    page,
    request,
  }) => {
    await signInBrowserContext(context, page, request, USER_PROFILES.system_admin);

    // Mock system-settings endpoint to simulate production/disabled bulk delete
    await page.route('**/admin/customers/system-settings', async (route) => {
      await route.fulfill({
        status: 200,
        contentType: 'application/json',
        body: JSON.stringify({
          environment: 'production',
          allow_bulk_tenant_delete: false,
        }),
      });
    });

    const customersPage = new AdminCustomersPage(page);
    await customersPage.goto();

    await expect(customersPage.selectAllCheckbox).toBeHidden();
  });
});

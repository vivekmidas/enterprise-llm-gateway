import type { Locator, Page } from '@playwright/test';

/**
 * Page Object for /admin/customers (System Admin tenant management).
 * Encapsulates user-facing locators for icon actions, Details & Info protection lock/unlock,
 * and dev-only Select All bulk tenant deletion.
 */
export class AdminCustomersPage {
  readonly page: Page;
  readonly heading: Locator;
  readonly selectAllCheckbox: Locator;

  constructor(page: Page) {
    this.page = page;
    this.heading = page.getByRole('heading', { name: 'Customer Management' });
    this.selectAllCheckbox = page.getByRole('checkbox', { name: 'Select all deletable tenants' });
  }

  async goto(): Promise<void> {
    await this.page.goto('/admin/customers');
    await this.heading.waitFor({ state: 'visible' });
  }

  tenantRow(tenantName: string): Locator {
    return this.page.locator('tbody tr').filter({ hasText: tenantName });
  }

  rowCheckbox(tenantName: string): Locator {
    return this.page.getByRole('checkbox', { name: `Select ${tenantName}` });
  }

  rowLockBadge(tenantName: string): Locator {
    return this.tenantRow(tenantName).getByTestId('tenant-protected-lock');
  }

  addUserIconButton(tenantName: string): Locator {
    return this.page.getByRole('button', { name: `Add User to ${tenantName}` });
  }

  manageNodesIconButton(tenantName: string): Locator {
    return this.page.getByRole('button', { name: `Manage Nodes for ${tenantName}` });
  }

  deleteIconButton(tenantName: string, protectedState = false): Locator {
    const label = protectedState ? `Delete ${tenantName} (protected)` : `Delete ${tenantName}`;
    return this.page.getByRole('button', { name: label, exact: true });
  }

  deleteSelectedButton(count: number): Locator {
    return this.page.getByRole('button', { name: `Delete Selected (${count})` });
  }

  async openTenantDetails(tenantName: string): Promise<void> {
    await this.tenantRow(tenantName).getByText(tenantName, { exact: true }).click();
    await this.page.getByTestId('tenant-protection-panel').waitFor({ state: 'visible' });
  }

  async clickBackToList(): Promise<void> {
    await this.page.getByRole('button', { name: 'Back', exact: true }).click();
    await this.heading.waitFor({ state: 'visible' });
  }
}

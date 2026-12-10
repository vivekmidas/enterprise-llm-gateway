import { expect, type Page } from '@playwright/test';

/**
 * Page Object for /admin/users (User Management tab).
 */
export class AdminUsersPage {
  constructor(private readonly page: Page) {}

  get heading() {
    return this.page.getByRole('heading', { name: 'User Management' });
  }

  get searchInput() {
    return this.page.getByPlaceholder('Search users by name, username, or email...');
  }

  get openAddUserModalButton() {
    return this.page.getByRole('button', { name: 'Add User' }).first();
  }

  get addUserModal() {
    return this.page.locator('form').filter({ has: this.page.getByPlaceholder('e.g. Jane Smith') });
  }

  async goto(): Promise<void> {
    await this.page.goto('/admin/users');
    await expect(this.heading).toBeVisible();
  }

  async search(query: string): Promise<void> {
    await this.searchInput.fill(query);
  }

  async createUser(params: { name: string; email: string; password: string }): Promise<void> {
    await this.openAddUserModalButton.click();
    await expect(this.addUserModal).toBeVisible();

    await this.addUserModal.getByPlaceholder('e.g. Jane Smith').fill(params.name);
    await this.addUserModal.getByPlaceholder('e.g. jane@acme.com').fill(params.email);
    await this.addUserModal.getByPlaceholder('••••••••').fill(params.password);

    const [response] = await Promise.all([
      this.page.waitForResponse(
        (r) => r.url().includes('/admin/users') && r.request().method() === 'POST',
      ),
      this.addUserModal.getByRole('button', { name: 'Add User' }).click(),
    ]);

    expect(response.status()).toBe(201);
    await expect(this.addUserModal).toBeHidden();
  }

  userRow(emailOrName: string) {
    return this.page.getByRole('row', { name: new RegExp(emailOrName, 'i') });
  }
}

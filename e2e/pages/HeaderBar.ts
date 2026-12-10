import { expect, type Page } from '@playwright/test';

/**
 * Page Object for the persistent top navigation Header.
 */
export class HeaderBar {
  constructor(private readonly page: Page) {}

  get logoutButton() {
    return this.page.getByRole('button', { name: /Logout/i });
  }

  get loginLink() {
    return this.page.getByRole('link', { name: /Log in/i });
  }

  roleSwitchButton(targetLabel: 'Studio' | 'Designer' | 'Admin' | 'Admin Console') {
    return this.page.getByRole('button', { name: new RegExp(targetLabel, 'i') });
  }

  async logout(): Promise<void> {
    await expect(this.logoutButton).toBeVisible();
    await this.logoutButton.click();
    await expect(this.page).toHaveURL(/\/login/);
  }
}

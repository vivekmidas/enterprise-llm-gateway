import { expect, type Page } from '@playwright/test';

/**
 * Page Object for /login.
 * Shared by both Cucumber step definitions and Playwright Test specs.
 */
export class LoginPage {
  constructor(private readonly page: Page) {}

  get heading() {
    return this.page.getByRole('heading', { name: 'Welcome Back' });
  }

  get emailInput() {
    return this.page.getByPlaceholder('name@company.com');
  }

  get passwordInput() {
    return this.page.getByPlaceholder('••••••••');
  }

  get submitButton() {
    return this.page.getByRole('button', { name: /Log in to Console/i });
  }

  get errorAlert() {
    // Filter out Next.js's empty __next-route-announcer__ element (which also has role="alert")
    return this.page.getByRole('alert').filter({ hasText: /\S/ });
  }

  async goto(): Promise<void> {
    await this.page.goto('/login');
    await expect(this.heading).toBeVisible();
  }

  async signIn(email: string, password: string): Promise<void> {
    await this.emailInput.fill(email);
    await this.passwordInput.fill(password);
    await this.submitButton.click();
  }
}

import { test, expect } from '@playwright/test';
import { LoginPage } from '../../pages/LoginPage';
import { HeaderBar } from '../../pages/HeaderBar';
import { USER_PROFILES } from '../../support/profiles';

test.describe('Authentication UI — Positive & Negative Cases @feature:auth', () => {
  test('signs in as system_admin and signs out cleanly', async ({ page }) => {
    const loginPage = new LoginPage(page);
    const header = new HeaderBar(page);

    await loginPage.goto();
    await loginPage.signIn(USER_PROFILES.system_admin.email, USER_PROFILES.system_admin.password);

    await expect(page).toHaveURL(/\/admin/);
    await header.logout();
    await expect(page).toHaveURL(/\/login/);
  });

  test('shows error alert when credentials are invalid', async ({ page }) => {
    const loginPage = new LoginPage(page);

    await loginPage.goto();
    await loginPage.signIn('admin@gateway.com', 'definitely-wrong-password');

    await expect(loginPage.errorAlert).toBeVisible();
    await expect(loginPage.errorAlert).toContainText('Invalid credential or password does not match');
    await expect(page).toHaveURL(/\/login/);
  });

  test('redirects unauthenticated visitor from /admin/users to /login', async ({ page }) => {
    await page.goto('/admin/users');
    await expect(page).toHaveURL(/\/login/);
  });
});

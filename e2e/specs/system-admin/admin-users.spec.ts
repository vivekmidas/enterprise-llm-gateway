import crypto from 'node:crypto';
import { test, expect } from '@playwright/test';
import { AdminUsersPage } from '../../pages/AdminUsersPage';
import { deleteUserByEmail, signInBrowserContext } from '../../support/api-helpers';
import { USER_PROFILES } from '../../support/profiles';

test.describe('Admin Users UI — System Admin @feature:admin-users', () => {
  test('creates, filters, and persists a new user (with API teardown)', async ({
    context,
    page,
    request,
  }) => {
    const suffix = crypto.randomUUID().slice(0, 8);
    const testEmail = `pw-user-${suffix}@gateway.test`;

    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.system_admin);
      const usersPage = new AdminUsersPage(page);

      await usersPage.goto();
      await usersPage.createUser({
        name: 'Playwright QA User',
        email: testEmail,
        password: 'PwTestPassword123!',
      });

      await usersPage.search(testEmail);
      await expect(usersPage.userRow(testEmail)).toBeVisible();

      // Reload confirms persisted server state (not just client memory)
      await page.reload();
      await usersPage.search(testEmail);
      await expect(usersPage.userRow(testEmail)).toBeVisible();
    } finally {
      await deleteUserByEmail(request, testEmail);
    }
  });
});

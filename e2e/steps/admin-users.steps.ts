import crypto from 'node:crypto';
import { When, Then } from '@cucumber/cucumber';
import { expect } from '@playwright/test';
import { AdminUsersPage } from '../pages/AdminUsersPage';
import { deleteUserByEmail } from '../support/api-helpers';
import { GatewayWorld } from '../support/world';

When('I create a test user named {string}', async function (this: GatewayWorld, fullName: string) {
  const usersPage = new AdminUsersPage(this.page);
  const suffix = crypto.randomUUID().slice(0, 8);
  const email = `e2e-${suffix}@gateway.test`;

  this.createdUserEmail = email;
  // Guarantee cleanup even if a later assertion fails
  this.registerCleanup(async () => {
    await deleteUserByEmail(this.apiRequest, email);
  });

  await usersPage.createUser({
    name: fullName,
    email,
    password: 'E2eTestPassword123!',
  });
});

When('I search users for {string}', async function (this: GatewayWorld, query: string) {
  const usersPage = new AdminUsersPage(this.page);
  await usersPage.search(query);
});

Then('the created test user should appear in the user list', async function (this: GatewayWorld) {
  if (!this.createdUserEmail) {
    throw new Error('No test user was created earlier in this scenario.');
  }
  const usersPage = new AdminUsersPage(this.page);
  await usersPage.search(this.createdUserEmail);
  await expect(usersPage.userRow(this.createdUserEmail)).toBeVisible({ timeout: 10_000 });
});

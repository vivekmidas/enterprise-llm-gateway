import { Given, When, Then } from '@cucumber/cucumber';
import { expect } from '@playwright/test';
import { LoginPage } from '../pages/LoginPage';
import { HeaderBar } from '../pages/HeaderBar';
import { signInBrowserContext } from '../support/api-helpers';
import { resolveProfile } from '../support/profiles';
import { GatewayWorld } from '../support/world';

Given('I am on the login page', async function (this: GatewayWorld) {
  const loginPage = new LoginPage(this.page);
  await loginPage.goto();
});

Given('I am signed in as a {string}', async function (this: GatewayWorld, profileName: string) {
  const profile = resolveProfile(profileName);
  this.currentProfile = profile;
  await signInBrowserContext(this.context, this.page, this.apiRequest, profile);
});

When(
  'I sign in as a {string} using the login form',
  async function (this: GatewayWorld, profileName: string) {
    const profile = resolveProfile(profileName);
    this.currentProfile = profile;
    const loginPage = new LoginPage(this.page);
    await loginPage.signIn(profile.email, profile.password);
  },
);

When(
  'I sign in with email {string} and password {string}',
  async function (this: GatewayWorld, email: string, password: string) {
    const loginPage = new LoginPage(this.page);
    await loginPage.signIn(email, password);
  },
);

When('I log out', async function (this: GatewayWorld) {
  const header = new HeaderBar(this.page);
  await header.logout();
});

Then('I should see the login error {string}', async function (this: GatewayWorld, expected: string) {
  const loginPage = new LoginPage(this.page);
  await expect(loginPage.errorAlert).toBeVisible();
  await expect(loginPage.errorAlert).toContainText(expected);
});

import { When, Then } from '@cucumber/cucumber';
import { expect } from '@playwright/test';
import { GatewayWorld } from '../support/world';
import { StudioOAuthPage } from '../pages/StudioOAuthPage';
import { StudioMcpPage } from '../pages/StudioMcpPage';

When('I navigate to {string}', async function (this: GatewayWorld, path: string) {
  await this.page.goto(path);
});

When('I open the New OAuth App drawer', async function (this: GatewayWorld) {
  await new StudioOAuthPage(this.page).openNewAppDrawer();
});

Then(
  'the OAuth Test Connection button should be disabled until required fields are filled',
  async function (this: GatewayWorld) {
    await expect(new StudioOAuthPage(this.page).testConnectionButton).toBeDisabled();
  },
);

When('I select OAuth preset {string}', async function (this: GatewayWorld, preset: string) {
  await new StudioOAuthPage(this.page).selectPreset(preset);
});

Then('I should see the Microsoft Entra tenant ID helper note', async function (this: GatewayWorld) {
  await expect(new StudioOAuthPage(this.page).microsoftTenantHelperNote).toBeVisible();
});

Then('the Gateway-Hosted MCP Servers section should be visible', async function (this: GatewayWorld) {
  await expect(new StudioMcpPage(this.page).hostedSectionHeading).toBeVisible();
});

Then('the {string} button should be visible', async function (this: GatewayWorld, label: string) {
  await expect(this.page.getByRole('button', { name: label }).first()).toBeVisible();
});

Then('the {string} button should not be visible', async function (this: GatewayWorld, label: string) {
  await expect(this.page.getByRole('button', { name: label })).toBeHidden();
});

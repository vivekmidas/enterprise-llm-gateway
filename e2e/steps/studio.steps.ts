import { When, Then } from '@cucumber/cucumber';
import { expect } from '@playwright/test';
import { StudioPage } from '../pages/StudioPage';
import { GatewayWorld } from '../support/world';

Then('the Studio overview KPIs should be visible', async function (this: GatewayWorld) {
  const studio = new StudioPage(this.page);
  await studio.expectOverviewReady();
});

When('I navigate to Studio tab {string}', async function (this: GatewayWorld, tabLabel: string) {
  const studio = new StudioPage(this.page);
  const link = studio.navLink(
    tabLabel as 'Overview' | 'Agents' | 'Workflows' | 'Tools & MCP' | 'Runs & Profiling',
  );
  await expect(link).toBeVisible();
  await link.click();
});

Then('the Studio workspace governance section should be visible', async function (this: GatewayWorld) {
  const studio = new StudioPage(this.page);
  await expect(studio.governanceNav).toBeVisible();
  await expect(studio.governanceNav.getByRole('link', { name: 'Model Profiles' })).toBeVisible();
  await expect(studio.governanceNav.getByRole('link', { name: 'API Keys' })).toBeVisible();
});

Then('the Studio workspace governance section should not be visible', async function (this: GatewayWorld) {
  const studio = new StudioPage(this.page);
  await expect(studio.governanceNav).toBeHidden();
});

Then('the Studio tenant scope selector should be visible', async function (this: GatewayWorld) {
  const studio = new StudioPage(this.page);
  await expect(studio.tenantSelector).toBeVisible();
});

import { When, Then } from '@cucumber/cucumber';
import { expect } from '@playwright/test';
import { HeaderBar } from '../pages/HeaderBar';
import { WorkflowBuilderPage } from '../pages/WorkflowBuilderPage';
import { GatewayWorld } from '../support/world';

When('I open the {string} page', async function (this: GatewayWorld, routePath: string) {
  await this.page.goto(routePath);
});

When('I switch role to {string}', async function (this: GatewayWorld, targetLabel: string) {
  const allowed = ['Studio', 'Designer', 'Admin', 'Admin Console'] as const;
  if (!allowed.includes(targetLabel as (typeof allowed)[number])) {
    throw new Error(`Role switch target must be one of ${allowed.join(', ')}, got "${targetLabel}"`);
  }
  const header = new HeaderBar(this.page);
  const switchBtn = header.roleSwitchButton(targetLabel as (typeof allowed)[number]);
  await expect(switchBtn).toBeVisible();
  await switchBtn.click();
});

Then(
  'I should be on a page matching {string}',
  async function (this: GatewayWorld, urlFragment: string) {
    const escaped = urlFragment.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    await expect(this.page).toHaveURL(new RegExp(escaped), { timeout: 15_000 });
  },
);

Then(
  'I should be redirected away from {string}',
  async function (this: GatewayWorld, forbiddenPrefix: string) {
    const escaped = forbiddenPrefix.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    await expect(this.page).not.toHaveURL(new RegExp(escaped), { timeout: 15_000 });
  },
);

Then('I should see the heading {string}', async function (this: GatewayWorld, headingText: string) {
  const heading = this.page.getByRole('heading', { name: headingText });
  await expect(heading).toBeVisible({ timeout: 15_000 });
});

Then('the workflow builder canvas should be visible', async function (this: GatewayWorld) {
  const builderPage = new WorkflowBuilderPage(this.page);
  await builderPage.expectReady();
});

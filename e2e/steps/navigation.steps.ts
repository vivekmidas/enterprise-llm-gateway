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

Then('the landing page should be loaded cleanly', async function (this: GatewayWorld) {
  await expect(this.page.locator('#main-content')).toBeVisible({ timeout: 15_000 });
  await expect(
    this.page.getByRole('heading', { level: 1, name: /Agents Everything/i }),
  ).toBeVisible({ timeout: 15_000 });
  expect(this.pageErrors, `Uncaught page errors: ${this.pageErrors.join('; ')}`).toEqual([]);
});

Then(
  'the link {string} should point to {string}',
  async function (this: GatewayWorld, linkName: string, expectedHref: string) {
    const link = this.page.getByRole('link', { name: linkName });
    await expect(link).toBeVisible({ timeout: 10_000 });
    await expect(link).toHaveAttribute('href', expectedHref);
  },
);

When('I follow the link {string}', async function (this: GatewayWorld, linkName: string) {
  const link = this.page.getByRole('link', { name: linkName });
  await expect(link).toBeVisible({ timeout: 10_000 });
  await link.click();
});

When('I navigate back in browser history', async function (this: GatewayWorld) {
  await this.page.goBack();
});

Then('the admin modules navigation should be visible', async function (this: GatewayWorld) {
  const nav = this.page.getByRole('navigation', { name: 'Admin sections' });
  await expect(nav).toBeVisible({ timeout: 15_000 });
  const count = await nav.locator('button[data-tab-id]').count();
  expect(count).toBeGreaterThanOrEqual(4);
});

When('I click the admin section tab {string}', async function (this: GatewayWorld, tabId: string) {
  const nav = this.page.getByRole('navigation', { name: 'Admin sections' });
  await expect(nav).toBeVisible({ timeout: 15_000 });

  const tabButton = nav.locator(`button[data-tab-id="${tabId}"]`);
  await expect(tabButton).toBeAttached({ timeout: 10_000 });

  // Open overflow menu when narrow viewports move the tab out of the scrollable bar
  const isClipped = await tabButton.evaluate((el) => {
    const container = el.parentElement;
    if (!container) return false;
    const cRect = container.getBoundingClientRect();
    const eRect = el.getBoundingClientRect();
    return eRect.right > cRect.right - 2 || eRect.left < cRect.left + 2;
  });

  if (isClipped) {
    const label = (await tabButton.textContent())?.trim() || tabId;
    const moreBtn = nav.getByRole('button', { name: /\+\d+ More/i });
    if (await moreBtn.isVisible()) {
      await moreBtn.click();
      await this.page.getByRole('menuitem', { name: label, exact: true }).click();
      return;
    }
    await tabButton.scrollIntoViewIfNeeded();
  }

  await tabButton.click();
});

Then('the critical data table should be visible', async function (this: GatewayWorld) {
  const main = this.page.locator('#main-content');
  await expect(main.locator('table').first()).toBeVisible({ timeout: 15_000 });
});

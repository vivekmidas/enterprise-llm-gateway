import { test, expect } from '@playwright/test';
import { StudioPage } from '../../pages/StudioPage';
import { signInBrowserContext } from '../../support/api-helpers';
import { USER_PROFILES } from '../../support/profiles';

test.describe('@feature:studio Studio Control Panel Interactions', () => {
  test('Create menu navigates to new Agent builder and Studio back button returns', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      const studio = new StudioPage(page);
      await studio.expectOverviewReady();

      await studio.openCreateMenuItem('New Agent');
      await expect(page).toHaveURL(/\/workflow-builder\?mode=new&type=agent/);

      const backToStudio = page.getByRole('button', { name: /Studio/i });
      await expect(backToStudio).toBeVisible();
      await backToStudio.click();
      await expect(page).toHaveURL(/\/studio\/agents/);
    } finally {
      await context.close();
    }
  });

  test('Tools catalog switches sub-tabs and displays entitled base tools', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await page.goto('/studio/tools');

      await expect(page.getByRole('heading', { name: 'Tools & MCP Catalog' })).toBeVisible();
      await expect(page.getByRole('tab', { name: /Base Tools & MCP Servers/i })).toHaveAttribute(
        'aria-selected',
        'true',
      );

      // Switch to Configured Single-Purpose Tools sub-tab
      await page.getByRole('tab', { name: /Configured Single-Purpose Tools/i }).click();
      await expect(page).toHaveURL(/subtab=configured/);
      await expect(page.getByText(/Coming in STORY-AGENT-002/i)).toBeVisible();

      // Switch back via CTA button
      await page.getByRole('button', { name: /Browse Entitled Base Tools/i }).click();
      await expect(page).toHaveURL(/subtab=base-mcp/);
    } finally {
      await context.close();
    }
  });

  test('Global search displays grouped results popover and clears on Escape', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      const studio = new StudioPage(page);
      await studio.expectOverviewReady();

      await studio.globalSearchInput.fill('a');
      const resultsRegion = page.getByRole('region', { name: 'Global search results' });
      await expect(resultsRegion).toBeVisible();

      await page.keyboard.press('Escape');
      await expect(resultsRegion).toBeHidden();
    } finally {
      await context.close();
    }
  });

  test('Responsive mobile viewport renders sticky bottom navigation', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 375, height: 812 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      const studio = new StudioPage(page);
      await studio.expectOverviewReady();
      await expect(studio.mobileBottomNav).toBeVisible();
      await expect(studio.sidebarNav).toBeHidden();
    } finally {
      await context.close();
    }
  });

  test('@negative Studio overview shows retry banner when overview API fails', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await page.route('**/api/studio/overview*', (route) =>
        route.fulfill({
          status: 500,
          contentType: 'application/json',
          body: JSON.stringify({ detail: 'Simulated Studio failure' }),
        }),
      );
      await page.goto('/studio');
      await expect(page.getByText(/Unable to load Studio overview metrics/i)).toBeVisible({
        timeout: 15_000,
      });
      await expect(page.getByRole('button', { name: 'Retry' })).toBeVisible();
    } finally {
      await context.close();
    }
  });
});

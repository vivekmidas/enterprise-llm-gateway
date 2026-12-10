import { expect, type Page } from '@playwright/test';

/**
 * Page Object Model for the Unified Studio Control Panel (STORY-AGENT-001).
 * Uses strictly user-facing locators (getByRole, getByLabel, getByText).
 */
export class StudioPage {
  constructor(private readonly page: Page) {}

  get heading() {
    return this.page.getByRole('heading', { name: 'Studio Control Panel' });
  }

  get sidebarNav() {
    return this.page.getByRole('complementary', { name: 'Studio navigation' });
  }

  get governanceNav() {
    return this.page.getByRole('navigation', { name: 'Workspace governance' });
  }

  get mobileBottomNav() {
    return this.page.getByRole('navigation', { name: 'Mobile Studio navigation' });
  }

  get globalSearchInput() {
    return this.page.getByRole('searchbox', { name: /Search agents, workflows, and tools/i });
  }

  get createButton() {
    return this.page.getByRole('button', { name: /^Create$/i });
  }

  get tenantSelector() {
    return this.page.getByRole('combobox', { name: /Workspace tenant filter/i });
  }

  navLink(label: 'Overview' | 'Agents' | 'Workflows' | 'Tools & MCP' | 'Runs & Profiling') {
    return this.sidebarNav.getByRole('link', { name: new RegExp(label, 'i') });
  }

  async expectOverviewReady(): Promise<void> {
    await expect(this.page).toHaveURL(/\/studio/);
    await expect(this.heading).toBeVisible({ timeout: 15_000 });
    await expect(this.page.getByText('Active Agents')).toBeVisible();
    await expect(this.page.getByText('Active Workflows')).toBeVisible();
  }

  async openCreateMenuItem(label: 'New Agent' | 'New Workflow' | 'Configure New Tool' | 'Connect MCP Server') {
    await expect(this.createButton).toBeVisible();
    await this.createButton.click();
    const item = this.page.getByRole('menuitem', { name: new RegExp(label, 'i') });
    await expect(item).toBeVisible();
    await item.click();
  }
}

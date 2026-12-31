import { expect, type Page } from '@playwright/test';

export type HostedMcpAuthType = 'none' | 'bearer' | 'api_key_header' | 'oauth2';

export interface CreateHostedMcpValues {
  name: string;
  slug: string;
  authType: HostedMcpAuthType;
  oauthAppId?: string;
}

/**
 * Page Object for `/studio/mcp` (Gateway-Hosted MCP Servers & Manage/Test drawer).
 * Shared between Playwright specs and Cucumber BDD steps.
 */
export class StudioMcpPage {
  constructor(private readonly page: Page) {}

  get hostedSectionHeading() {
    return this.page.getByRole('heading', { name: 'Gateway-Hosted MCP Servers' });
  }

  get createHostedButton() {
    return this.page.getByRole('button', { name: 'Create Hosted MCP Server' });
  }

  get oauthAppSelect() {
    return this.page.getByLabel(/OAuth App Config/i);
  }

  get drawer() {
    return this.page.getByRole('dialog');
  }

  async goto(): Promise<void> {
    await this.page.goto('/studio/mcp');
  }

  async createHostedServer(values: CreateHostedMcpValues): Promise<void> {
    await this.createHostedButton.click();
    await this.page.getByLabel(/Server Name/i).fill(values.name);
    await this.page.getByLabel(/Slug/i).fill(values.slug);
    await this.page.getByLabel(/Inbound Auth/i).selectOption(values.authType);

    if (values.authType === 'oauth2') {
      await expect(this.oauthAppSelect).toBeVisible();
      if (values.oauthAppId) {
        await this.oauthAppSelect.selectOption(values.oauthAppId);
      }
    } else {
      await expect(this.oauthAppSelect).toBeHidden();
    }

    await this.page.getByRole('button', { name: 'Create Hosted Server' }).click();
    await expect(this.page.getByText(values.name)).toBeVisible();
  }

  async openManageAndTest(serverName?: string): Promise<void> {
    if (serverName) {
      const card = this.page
        .locator('div')
        .filter({ hasText: serverName })
        .filter({ has: this.page.getByRole('button', { name: 'Manage & Test' }) })
        .last();
      await card.getByRole('button', { name: 'Manage & Test' }).click();
    } else {
      await this.page.getByRole('button', { name: 'Manage & Test' }).first().click();
    }
    await expect(this.drawer).toBeVisible();
  }

  async openAttachedToolsTab(): Promise<void> {
    await this.drawer.getByRole('button', { name: /Attached Tools/i }).click();
  }

  async attachToolInDrawer(toolId: string, requiredScopes?: string): Promise<void> {
    await this.drawer.getByRole('combobox').first().selectOption(toolId);
    if (requiredScopes !== undefined) {
      await this.drawer.getByPlaceholder(/Required scopes/i).fill(requiredScopes);
    }
    await this.drawer.getByRole('button', { name: 'Attach', exact: true }).click();
  }

  async runToolsListTest(): Promise<void> {
    await this.drawer.getByRole('button', { name: 'test', exact: true }).click();
    await this.drawer.getByRole('button', { name: 'Run' }).click();
  }
}

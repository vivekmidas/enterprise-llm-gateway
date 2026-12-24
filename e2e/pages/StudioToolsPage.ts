import { expect, type Locator, type Page } from '@playwright/test';

export interface CreateNodeConfigInput {
  baseNodeValue?: string;
  name: string;
  description?: string;
}

export interface CreateToolInput {
  parentNodeConfigName: string;
  name: string;
  description: string;
  tableName?: string;
  columnsJson?: string;
  condition?: string;
  expectedExposedParams?: number;
}

/**
 * Shared Page Object for /studio/tools (Base Nodes, Node Configs, Tier-2 Tools).
 * Reusable across both Playwright Test specs and Cucumber BDD step definitions.
 */
export class StudioToolsPage {
  constructor(private readonly page: Page) {}

  get baseNodesTab(): Locator {
    return this.page.getByRole('tab', { name: /1\. Base Nodes/i });
  }

  get nodeConfigsTab(): Locator {
    return this.page.getByRole('tab', { name: /2\. Node Configs/i });
  }

  get toolsTab(): Locator {
    return this.page.getByRole('tab', { name: /3\. Tools/i });
  }

  get newNodeConfigButton(): Locator {
    return this.page.getByRole('button', { name: /New Node Config/i });
  }

  get createToolButton(): Locator {
    return this.page.getByRole('button', { name: /^Create Tool$/i }).first();
  }

  get resourceDialog(): Locator {
    return this.page.getByRole('dialog', { name: 'Resource details' });
  }

  get toolDialog(): Locator {
    return this.page.getByRole('dialog', { name: 'Tool details' });
  }

  async gotoNodeConfigs(): Promise<void> {
    await this.page.goto('/studio/tools?subtab=resources');
    await expect(this.nodeConfigsTab).toHaveAttribute('aria-selected', 'true');
  }

  async gotoTools(): Promise<void> {
    await this.page.goto('/studio/tools?subtab=tools');
    await expect(this.toolsTab).toHaveAttribute('aria-selected', 'true');
  }

  async openNewNodeConfigDrawer(): Promise<Locator> {
    await this.newNodeConfigButton.click();
    await expect(this.resourceDialog).toBeVisible();
    return this.resourceDialog;
  }

  async createNodeConfig(input: CreateNodeConfigInput): Promise<void> {
    const dialog = await this.openNewNodeConfigDrawer();

    if (input.baseNodeValue) {
      const baseNodeSelect = dialog.getByLabel('Platform Base Node');
      await expect(baseNodeSelect).toBeVisible();
      await expect(baseNodeSelect.locator(`option[value="${input.baseNodeValue}"]`)).toHaveCount(1);
      await baseNodeSelect.selectOption(input.baseNodeValue);
    }

    const nameInput = dialog.getByPlaceholder('e.g. Customer Tickets DB');
    await nameInput.fill(input.name);
    await expect(nameInput).toHaveValue(input.name);

    if (input.description) {
      await dialog
        .getByPlaceholder('Connection details & operational purpose...')
        .fill(input.description);
    }

    const submit = dialog.getByRole('button', { name: 'Create Config' });
    await expect(submit).toBeEnabled();
    await submit.click();

    await expect(dialog).toBeHidden();
    await expect(this.page.getByText(input.name)).toBeVisible();
  }

  async openCreateToolDrawer(): Promise<Locator> {
    await this.createToolButton.click();
    await expect(this.toolDialog).toBeVisible();
    return this.toolDialog;
  }

  async createTool(input: CreateToolInput): Promise<void> {
    await this.toolsTab.click();
    await expect(this.page).toHaveURL(/subtab=tools/);

    const dialog = await this.openCreateToolDrawer();

    const parentSelect = dialog.locator('select').first();
    await expect(parentSelect.locator('option', { hasText: input.parentNodeConfigName })).toHaveCount(
      1,
    );
    const parentValue = await parentSelect
      .locator('option', { hasText: input.parentNodeConfigName })
      .first()
      .getAttribute('value');
    if (parentValue) {
      await parentSelect.selectOption(parentValue);
    }

    await dialog.getByPlaceholder('e.g. Retrieve Customer Tickets').fill(input.name);
    await dialog
      .getByPlaceholder('Fetch open support tickets for a given customer ID and priority...')
      .fill(input.description);

    if (input.tableName) {
      await dialog.getByPlaceholder('users', { exact: true }).fill(input.tableName);
    }
    if (input.columnsJson) {
      await dialog.getByPlaceholder('["id", "name", "email"]').fill(input.columnsJson);
    }
    if (input.condition) {
      await dialog
        .getByPlaceholder('customer_id = :customer_id AND status = :status')
        .fill(input.condition);
    }
    if (input.expectedExposedParams !== undefined) {
      await expect(
        dialog.getByText(new RegExp(`Exposed Runtime Parameters \\(${input.expectedExposedParams}\\)`, 'i')),
      ).toBeVisible();
    }

    await dialog.getByRole('button', { name: 'Publish v1' }).click();
    await expect(dialog).toBeHidden();
    await expect(this.page.getByText(input.name)).toBeVisible();
  }

  async publishNewToolVersion(toolName: string, nextDescription: string, changelog: string): Promise<void> {
    await this.gotoTools();

    const card = this.page
      .locator('div')
      .filter({ hasText: toolName })
      .filter({ has: this.page.getByRole('button', { name: /Edit \/ v\d+/i }) })
      .last();
    await expect(card).toBeVisible();
    await card.getByRole('button', { name: /Edit \/ v\d+/i }).click();

    const dialog = this.toolDialog;
    await expect(dialog).toBeVisible();
    await dialog
      .getByPlaceholder('Fetch open support tickets for a given customer ID and priority...')
      .fill(nextDescription);
    await dialog.getByPlaceholder('Describe what changed in this version...').fill(changelog);

    await dialog.getByRole('button', { name: 'Publish New Version' }).click();
    await expect(dialog).toBeHidden();
    // Version badge increments on publish (v1 -> v2, so button becomes Edit / v3)
    const updatedCard = this.page
      .locator('div')
      .filter({ hasText: toolName })
      .filter({ has: this.page.getByRole('button', { name: /Edit \/ v3/i }) })
      .last();
    await expect(updatedCard).toBeVisible();
  }
}

import { expect, type Locator, type Page } from '@playwright/test';

export interface CreateAgentInput {
  name: string;
  description: string;
  instructions: string;
}

/**
 * Shared Page Object for /studio/agents/new and /studio/agents/:id.
 * Reusable across both Playwright Test specs and Cucumber BDD step definitions.
 */
export class StudioAgentBuilderPage {
  constructor(private readonly page: Page) {}

  get saveButton(): Locator {
    return this.page.getByRole('button', { name: 'Save Agent' });
  }

  get attachToolButton(): Locator {
    return this.page.getByRole('button', { name: 'Attach Tool' });
  }

  get testPromptInput(): Locator {
    return this.page.getByPlaceholder('Ask this Agent to perform a task…');
  }

  get sendPromptButton(): Locator {
    return this.page.getByRole('button').filter({ has: this.page.locator('svg.lucide-send') });
  }

  async gotoNew(): Promise<void> {
    await this.page.goto('/studio/agents/new');
    await expect(this.page.getByRole('heading', { name: 'New Standalone Agent' })).toBeVisible();
  }

  async fillDetails(input: CreateAgentInput): Promise<void> {
    await this.page.getByPlaceholder('e.g. Support Triage Agent').fill(input.name);
    await this.page
      .getByPlaceholder('Short summary shown in Studio & DAG Palette')
      .fill(input.description);
    await this.page.locator('textarea').first().fill(input.instructions);
  }

  async attachTier2Tool(toolName: string): Promise<void> {
    await this.attachToolButton.click();
    await expect(this.page.getByText('Attach Tools & External MCP')).toBeVisible();

    const toolCard = this.page
      .locator('div')
      .filter({ hasText: toolName })
      .filter({ has: this.page.getByRole('button', { name: 'Attach', exact: true }) })
      .last();
    await expect(toolCard).toBeVisible();
    await toolCard.getByRole('button', { name: 'Attach', exact: true }).click();

    // Close picker drawer
    await this.page.locator('button').filter({ has: this.page.locator('svg.lucide-x') }).first().click();
    await expect(this.page.getByText(toolName)).toBeVisible();
  }

  async save(): Promise<void> {
    await expect(this.saveButton).toBeEnabled();
    await this.saveButton.click();
    await expect(this.page.getByText('Agent saved')).toBeVisible();
    // Exclude /studio/agents/new so reload waits for the real persisted agent ID route
    await expect(this.page).toHaveURL(/\/studio\/agents\/(?!new$)[^/]+$/);
  }

  async runPrompt(prompt: string): Promise<void> {
    await this.testPromptInput.fill(prompt);
    await this.sendPromptButton.click();
  }

  async expectToolTrace(toolSlug: string, latencyLabel: string): Promise<void> {
    await this.page.getByRole('button', { name: /Trace \(1\)/i }).click();
    const toolTraceBtn = this.page.getByRole('button', {
      name: new RegExp(`TOOL\\s+${toolSlug}`, 'i'),
    });
    await expect(toolTraceBtn).toBeVisible();
    await expect(
      this.page.locator('span').filter({ hasText: new RegExp(`^${latencyLabel}$`) }),
    ).toBeVisible();
  }
}

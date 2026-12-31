import { expect, type Locator, type Page } from '@playwright/test';

/**
 * Page Object for `/studio/agents/*` (Agent Builder, Tool Picker, Live Test Runner & Trace Panel).
 * Shared between Playwright specs and Cucumber BDD steps.
 */
export class StudioAgentBuilderPage {
  constructor(private readonly page: Page) {}

  get nameInput() {
    return this.page.getByPlaceholder('e.g. Support Triage Agent');
  }

  get instructionsInput() {
    return this.page.getByPlaceholder("Describe the Agent's goal, tone, and rules for choosing tools...");
  }

  get attachToolButton() {
    return this.page.getByRole('button', { name: 'Attach Tool' });
  }

  get saveButton() {
    return this.page.getByRole('button', { name: 'Save Agent' });
  }

  get testPromptInput() {
    return this.page.getByPlaceholder('Ask this Agent to perform a task…');
  }

  get sendTestPromptButton() {
    return this.page.getByRole('button').filter({ has: this.page.locator('svg.lucide-send') });
  }

  async goto(agentIdOrNew: string): Promise<void> {
    await this.page.goto(`/studio/agents/${agentIdOrNew}`);
  }

  async fillDetails(name: string, instructions: string): Promise<void> {
    await this.nameInput.fill(name);
    await this.instructionsInput.fill(instructions);
  }

  async openToolPicker(): Promise<void> {
    await this.attachToolButton.click();
  }

  async selectExternalMcpTab(): Promise<Locator> {
    const tab = this.page.getByRole('tab', { name: /External MCP/i });
    await expect(tab).toBeVisible();
    await tab.click();
    return tab;
  }

  /**
   * Finds the picker card containing `text` AND an `Attach` button (avoiding nested label/badge divs)
   * and clicks `Attach`.
   */
  async attachCardByText(text: string): Promise<void> {
    const card = this.page
      .locator('div')
      .filter({ hasText: text })
      .filter({ has: this.page.getByRole('button', { name: 'Attach', exact: true }) })
      .last();
    await card.getByRole('button', { name: 'Attach', exact: true }).click();
  }

  async closeToolPicker(): Promise<void> {
    await this.page.locator('button').filter({ has: this.page.locator('svg.lucide-x') }).first().click();
  }

  async save(): Promise<void> {
    await this.saveButton.click();
  }

  async sendTestPrompt(prompt: string): Promise<void> {
    await this.testPromptInput.fill(prompt);
    await this.sendTestPromptButton.click();
  }

  async openTracePanel(count?: number): Promise<void> {
    const pattern = count !== undefined ? new RegExp(`Trace \\(${count}\\)`, 'i') : /Trace \(\d+\)/i;
    await this.page.getByRole('button', { name: pattern }).click();
  }

  traceRow(toolName: string, latencyLabel: string): Locator {
    return this.page
      .locator('div')
      .filter({ hasText: toolName })
      .filter({ hasText: latencyLabel })
      .last();
  }
}

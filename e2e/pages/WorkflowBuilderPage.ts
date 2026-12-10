import { expect, type Page } from '@playwright/test';

/**
 * Page Object for /workflow-builder.
 */
export class WorkflowBuilderPage {
  constructor(private readonly page: Page) {}

  get canvas() {
    return this.page.locator('.react-flow');
  }

  get newWorkflowButton() {
    return this.page.getByTitle('New Workflow');
  }

  get renameTrigger() {
    return this.page.getByTitle('Click to rename workflow');
  }

  async goto(): Promise<void> {
    await this.page.goto('/workflow-builder');
    await this.expectReady();
  }

  async expectReady(): Promise<void> {
    await expect(this.page).toHaveURL(/\/workflow-builder/);
    await expect(this.canvas).toBeVisible({ timeout: 15_000 });
  }
}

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

  get toolbar() {
    return this.page.getByRole('toolbar', { name: 'Workflow actions' });
  }

  get runButton() {
    return this.toolbar.getByRole('button', { name: /^Run$/i });
  }

  get clearRunToolbarButton() {
    return this.toolbar.getByRole('button', { name: /^Clear Run$/i });
  }

  get saveButton() {
    return this.toolbar.getByRole('button', { name: 'Save workflow' });
  }

  get runLogDialog() {
    return this.page.getByRole('dialog', { name: 'Run Log' });
  }

  get runLogClearButton() {
    return this.runLogDialog.getByRole('button', { name: 'Clear run status' });
  }

  get runLogHideButton() {
    return this.runLogDialog.getByRole('button', { name: 'Hide run log' });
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

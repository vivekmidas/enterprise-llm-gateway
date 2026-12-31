import { expect, type Page } from '@playwright/test';

export interface OAuthAppFormValues {
  preset?: string;
  name?: string;
  clientId?: string;
  clientSecret?: string;
  authorizationUrl?: string;
  tokenUrl?: string;
  revocationUrl?: string;
  scopes?: string;
  issuer?: string;
  audience?: string;
  jwksUrl?: string;
  introspectionUrl?: string;
}

/**
 * Page Object for `/studio/oauth` (Named OAuth Apps & Test Connection drawer).
 * Shared between Playwright specs and Cucumber BDD steps.
 */
export class StudioOAuthPage {
  constructor(private readonly page: Page) {}

  get newAppButton() {
    return this.page.getByRole('button', { name: /New OAuth App/i });
  }

  get presetSelect() {
    return this.page.getByLabel(/Provider Preset/i);
  }

  get tenantSelect() {
    return this.page.getByLabel(/Tenant \*/i);
  }

  get testConnectionButton() {
    return this.page.getByRole('button', { name: 'Test Connection' });
  }

  get createSubmitButton() {
    return this.page.getByRole('button', { name: 'Create OAuth App' });
  }

  get microsoftTenantHelperNote() {
    return this.page.getByText(/Microsoft Entra \/ Azure AD Tenant ID/i);
  }

  async goto(): Promise<void> {
    await this.page.goto('/studio/oauth');
  }

  async openNewAppDrawer(): Promise<void> {
    await this.newAppButton.click();
  }

  async selectPreset(preset: string): Promise<void> {
    await this.presetSelect.selectOption(preset);
  }

  async fillForm(values: OAuthAppFormValues): Promise<void> {
    if (values.preset !== undefined) await this.presetSelect.selectOption(values.preset);
    if (values.name !== undefined) await this.page.getByLabel(/App Name/i).fill(values.name);
    if (values.clientId !== undefined) await this.page.getByLabel(/Client ID/i).fill(values.clientId);
    if (values.clientSecret !== undefined) await this.page.getByLabel(/Client Secret/i).fill(values.clientSecret);
    if (values.authorizationUrl !== undefined) {
      await this.page.getByLabel(/Authorization URL/i).fill(values.authorizationUrl);
    }
    if (values.tokenUrl !== undefined) await this.page.getByLabel(/Token URL/i).fill(values.tokenUrl);
    if (values.revocationUrl !== undefined) {
      await this.page.getByLabel(/Revocation URL/i).fill(values.revocationUrl);
    }
    if (values.scopes !== undefined) await this.page.getByLabel(/Default Scopes/i).fill(values.scopes);

    // Optional inbound validation fields
    if (values.issuer !== undefined) {
      const loc = this.page.getByLabel(/Issuer/i);
      if ((await loc.count()) > 0) await loc.first().fill(values.issuer);
    }
    if (values.audience !== undefined) {
      const loc = this.page.getByLabel(/Audience/i);
      if ((await loc.count()) > 0) await loc.first().fill(values.audience);
    }
    if (values.jwksUrl !== undefined) {
      const loc = this.page.getByLabel(/JWKS URL/i);
      if ((await loc.count()) > 0) await loc.first().fill(values.jwksUrl);
    }
    if (values.introspectionUrl !== undefined) {
      const loc = this.page.getByLabel(/Introspection URL/i);
      if ((await loc.count()) > 0) await loc.first().fill(values.introspectionUrl);
    }
  }

  async testConnection(): Promise<void> {
    await expect(this.testConnectionButton).toBeEnabled();
    await this.testConnectionButton.click();
  }

  async submitCreate(): Promise<void> {
    await this.createSubmitButton.click();
  }

  async expectAppVisible(name: string): Promise<void> {
    await expect(this.page.getByText(name)).toBeVisible();
  }
}

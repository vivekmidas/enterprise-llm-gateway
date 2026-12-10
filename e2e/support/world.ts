import { IWorldOptions, setWorldConstructor, World } from '@cucumber/cucumber';
import type { APIRequestContext, BrowserContext, Page } from '@playwright/test';
import { API_URL, BASE_URL, type UserProfileConfig } from './profiles';

/**
 * Scenario-scoped World shared across steps in a single Cucumber scenario.
 * Cucumber instantiates a fresh GatewayWorld for every scenario to enforce strict isolation.
 */
export class GatewayWorld extends World {
  baseUrl = BASE_URL;
  apiUrl = API_URL;

  context!: BrowserContext;
  page!: Page;
  apiRequest!: APIRequestContext;

  currentProfile?: UserProfileConfig;
  createdUserEmail?: string;
  pageErrors: string[] = [];

  /** Per-scenario cleanup callbacks executed automatically in the After hook. */
  private cleanupCallbacks: Array<() => Promise<void>> = [];

  constructor(options: IWorldOptions) {
    super(options);
  }

  registerCleanup(task: () => Promise<void>): void {
    this.cleanupCallbacks.push(task);
  }

  async runCleanups(): Promise<void> {
    // Run in reverse order (LIFO) so dependent resources are deleted cleanly
    for (const task of [...this.cleanupCallbacks].reverse()) {
      try {
        await task();
      } catch (err) {
        console.warn('Cleanup task failed:', err);
      }
    }
    this.cleanupCallbacks = [];
  }
}

setWorldConstructor(GatewayWorld);

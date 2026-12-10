import fs from 'node:fs';
import path from 'node:path';
import { After, AfterAll, Before, BeforeAll, setDefaultTimeout, Status } from '@cucumber/cucumber';
import { chromium, request as playwrightRequest, type Browser } from '@playwright/test';
import { GatewayWorld } from './world';

// Separate timeout budget for Cucumber steps (Playwright expect timeout stays 5s by default)
setDefaultTimeout(30 * 1000);

let sharedBrowser: Browser;

BeforeAll(async function () {
  const headless = process.env.HEADLESS !== 'false';
  sharedBrowser = await chromium.launch({ headless });
});

Before(async function (this: GatewayWorld) {
  // Fresh isolated BrowserContext per scenario (zero cookie/storage bleed)
  this.context = await sharedBrowser.newContext({
    baseURL: this.baseUrl,
    viewport: { width: 1440, height: 900 },
  });
  this.context.setDefaultTimeout(15 * 1000);

  await this.context.tracing.start({ screenshots: true, snapshots: true });

  this.page = await this.context.newPage();
  this.pageErrors = [];
  this.page.on('pageerror', (err) => {
    this.pageErrors.push(err.message);
  });

  this.apiRequest = await playwrightRequest.newContext({
    baseURL: this.apiUrl,
  });
});

After(async function (this: GatewayWorld, scenario) {
  const failed = scenario.result?.status === Status.FAILED;

  if (failed && this.page) {
    // Attach failure screenshot to Cucumber HTML report
    const screenshot = await this.page.screenshot({ fullPage: true });
    await this.attach(screenshot, 'image/png');

    // Save Playwright Trace zip for step-by-step debugging via `npx playwright show-trace`
    const traceDir = path.resolve(process.cwd(), 'reports', 'traces');
    fs.mkdirSync(traceDir, { recursive: true });
    const safeName = scenario.pickle.name.replace(/[^a-z0-9-_]+/gi, '_').slice(0, 60);
    await this.context.tracing.stop({
      path: path.join(traceDir, `${safeName}-${Date.now()}.zip`),
    });
  } else if (this.context) {
    await this.context.tracing.stop();
  }

  // Always clean up records created by this scenario
  await this.runCleanups();

  await this.apiRequest?.dispose();
  await this.context?.close();
});

AfterAll(async function () {
  await sharedBrowser?.close();
});

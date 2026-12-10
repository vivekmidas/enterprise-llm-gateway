import { test, expect } from '@playwright/test';
import { signInBrowserContext } from '../support/api-helpers';
import { USER_PROFILES } from '../support/profiles';

test.describe('@feature:ui-audit MD3 UI Consistency & Accessibility', () => {
  test('Public routes expose valid #main-content landmark, labeled forms, and zero mobile horizontal overflow', async ({
    browser,
  }) => {
    const context = await browser.newContext({ viewport: { width: 375, height: 812 } });
    const page = await context.newPage();

    try {
      for (const route of ['/', '/login', '/signup']) {
        await page.goto(route);

        // Skip link target must exist on every route
        await expect(page.getByRole('link', { name: 'Skip to main content' })).toHaveAttribute(
          'href',
          '#main-content',
        );
        await expect(page.getByRole('main')).toHaveAttribute('id', 'main-content');
        await expect(page.getByRole('heading', { level: 1 })).toBeVisible();

        // Mobile viewport must not overflow horizontally
        const hasHorizontalOverflow = await page.evaluate(
          () => document.documentElement.scrollWidth > document.documentElement.clientWidth,
        );
        expect(hasHorizontalOverflow, `${route} should not overflow at 375px width`).toBe(false);
      }

      // Canonical design tokens & MD3 shape aliases resolve cleanly on :root
      const tokens = await page.evaluate(() => {
        const s = getComputedStyle(document.documentElement);
        return {
          radius: s.getPropertyValue('--radius').trim(),
          primary: s.getPropertyValue('--primary').trim(),
          surfaceContainer: s.getPropertyValue('--surface-container').trim(),
          radiusButton: s.getPropertyValue('--radius-button').trim(),
          radiusCard: s.getPropertyValue('--radius-card').trim(),
          radiusField: s.getPropertyValue('--radius-field').trim(),
          radiusDialog: s.getPropertyValue('--radius-dialog').trim(),
          radiusMessage: s.getPropertyValue('--radius-message').trim(),
          messageUser: s.getPropertyValue('--message-user').trim(),
        };
      });
      expect(tokens.radius).not.toBe('');
      expect(tokens.primary).not.toBe('');
      expect(tokens.surfaceContainer).not.toBe('');
      expect(tokens.radiusButton).not.toBe('');
      expect(tokens.radiusCard).not.toBe('');
      expect(tokens.radiusField).not.toBe('');
      expect(tokens.radiusDialog).not.toBe('');
      expect(tokens.radiusMessage).not.toBe('');
      expect(tokens.messageUser).not.toBe('');
    } finally {
      await context.close();
    }
  });

  test('Login & Signup inputs have programmatic labels and invalid login shows dismissible alert Snackbar', async ({
    browser,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();

    try {
      // Signup page exposes accessible labeled controls and H1 heading
      await page.goto('/signup');
      await expect(page.getByRole('heading', { level: 1, name: /Create Account/i })).toBeVisible();
      await expect(page.getByLabel(/First Name/i)).toBeVisible();
      await expect(page.getByLabel(/Last Name/i)).toBeVisible();
      await expect(page.getByLabel(/Email Address/i)).toBeVisible();
      await expect(page.getByLabel(/Password/i)).toBeVisible();

      // Negative test: invalid login triggers accessible role="alert" Snackbar dismissible via Escape
      await page.goto('/login');
      await page.getByLabel(/Work Email/i).fill('invalid-user@example.com');
      await page.getByLabel(/Password/i).fill('wrong-password-123');
      await page.getByRole('button', { name: /Log in to Console/i }).click();

      const alertBanner = page
        .getByRole('alert')
        .filter({ has: page.getByRole('button', { name: 'Dismiss notification' }) });
      await expect(alertBanner).toBeVisible();

      await page.keyboard.press('Escape');
      await expect(alertBanner).toBeHidden();
    } finally {
      await context.close();
    }
  });

  test('Admin shell and Workflow Builder expose #main-content landmark and accessible toolbar controls', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext();
    const page = await context.newPage();

    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.system_admin);

      // Admin shell landmark & section nav
      await page.goto('/admin/users');
      await expect(page.getByRole('navigation', { name: 'Admin sections' })).toBeVisible();
      await expect(page.getByRole('main')).toHaveAttribute('id', 'main-content');

      // Workflow Builder landmark & accessible icon-only buttons
      await page.goto('/workflow-builder?mode=new&type=workflow');
      await expect(page.getByRole('main')).toHaveAttribute('id', 'main-content');
      await expect(page.getByRole('toolbar', { name: 'Workflow actions' })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Save workflow' })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Create new workflow' })).toBeVisible();
    } finally {
      await context.close();
    }
  });
});

import { test, expect, type Page } from '@playwright/test';
import { signInBrowserContext } from '../../support/api-helpers';
import { USER_PROFILES } from '../../support/profiles';
import { StudioOAuthPage } from '../../pages/StudioOAuthPage';
import { StudioMcpPage, type HostedMcpAuthType } from '../../pages/StudioMcpPage';

const MOCK_PRESETS = [
  {
    key: 'google',
    label: 'Google / Workspace',
    auth_url: 'https://accounts.google.com/o/oauth2/v2/auth',
    token_url: 'https://oauth2.googleapis.com/token',
    revocation_url: 'https://oauth2.googleapis.com/revoke',
    default_scopes: 'openid email',
    use_pkce: true,
  },
  {
    key: 'aws',
    label: 'AWS Cognito',
    auth_url: 'https://<domain>.auth.<region>.amazoncognito.com/oauth2/authorize',
    token_url: 'https://<domain>.auth.<region>.amazoncognito.com/oauth2/token',
    revocation_url: 'https://<domain>.auth.<region>.amazoncognito.com/oauth2/revoke',
    default_scopes: 'openid email',
    use_pkce: true,
  },
  {
    key: 'okta',
    label: 'Okta',
    auth_url: 'https://<your-org>.okta.com/oauth2/default/v1/authorize',
    token_url: 'https://<your-org>.okta.com/oauth2/default/v1/token',
    revocation_url: 'https://<your-org>.okta.com/oauth2/default/v1/revoke',
    default_scopes: 'openid email',
    use_pkce: true,
  },
  {
    key: 'microsoft',
    label: 'Microsoft / Entra ID',
    auth_url: 'https://login.microsoftonline.com/common/oauth2/v2.0/authorize',
    token_url: 'https://login.microsoftonline.com/common/oauth2/v2.0/token',
    revocation_url: '',
    default_scopes: 'offline_access openid email',
    use_pkce: true,
  },
  {
    key: 'github',
    label: 'GitHub',
    auth_url: 'https://github.com/login/oauth/authorize',
    token_url: 'https://github.com/login/oauth/access_token',
    revocation_url: '',
    default_scopes: 'read:user repo',
    use_pkce: false,
  },
  {
    key: 'apple',
    label: 'Apple',
    auth_url: 'https://appleid.apple.com/auth/authorize',
    token_url: 'https://appleid.apple.com/auth/token',
    revocation_url: 'https://appleid.apple.com/auth/revoke',
    default_scopes: 'name email',
    use_pkce: true,
  },
  {
    key: 'custom',
    label: 'Custom OAuth 2.0',
    auth_url: '',
    token_url: '',
    revocation_url: '',
    default_scopes: '',
    use_pkce: true,
  },
];

async function setupMockMcpState(page: Page) {
  const oauthApps: Record<string, any>[] = [];
  const servers: Record<string, any>[] = [];
  const bindingsByServer: Record<string, Record<string, any>[]> = {};

  await page.route('**/api/studio/v2/tools*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        total: 1,
        items: [
          {
            id: 'tool-ticket-1',
            slug: 'read_ticket',
            name: 'Read Ticket',
            description: 'Fetch a support ticket',
            is_enabled: true,
            is_mcp_exposed: false,
          },
        ],
      }),
    }),
  );
  await page.route('**/api/studio/context-resources*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ total: 0, items: [] }),
    }),
  );
  await page.route('**/api/mcp/details*', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        endpoint_url: '/api/mcp',
        protocol_version: '2025-06-18',
        tools_count: 0,
        resources_count: 0,
      }),
    }),
  );
  await page.route('**/api/studio/mcp-oauth-apps/presets', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify(MOCK_PRESETS),
    }),
  );
  await page.route('**/api/studio/mcp-oauth-apps/test', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        ok: true,
        message: 'Endpoints valid. Discovered 2 scope(s) via OIDC discovery.',
        discovery_url: 'https://login.microsoftonline.com/common/.well-known/openid-configuration',
        discovered_issuer: 'https://login.microsoftonline.com/common/v2.0',
        discovered_jwks_url: 'https://login.microsoftonline.com/common/discovery/v2.0/keys',
        scopes_supported: ['openid', 'tickets/read'],
      }),
    }),
  );
  await page.route('**/api/studio/mcp-oauth-apps*', (route) => {
    if (route.request().method() === 'POST') {
      const body = route.request().postDataJSON();
      const created = {
        id: 'oauth-app-1',
        customer_id: body.customer_id || 'cust-a',
        name: body.name,
        provider_preset: body.provider_preset,
        auth_url: body.auth_url,
        token_url: body.token_url,
        revocation_url: body.revocation_url,
        scopes: body.scopes,
        use_pkce: body.use_pkce ?? true,
        client_id_hint: '••••1234',
        has_client_secret: Boolean(body.client_secret),
        issuer: body.issuer,
        audience: body.audience,
        jwks_url: body.jwks_url,
        introspection_url: body.introspection_url,
      };
      oauthApps.push(created);
      return route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify(created),
      });
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: oauthApps, total: oauthApps.length }),
    });
  });

  await page.route('**/api/studio/mcp-servers/*/bindings*', (route) => {
    const url = new URL(route.request().url());
    const match = url.pathname.match(/\/mcp-servers\/([^/]+)\/bindings/);
    const sid = match?.[1] || '';
    bindingsByServer[sid] = bindingsByServer[sid] || [];
    if (route.request().method() === 'POST') {
      const body = route.request().postDataJSON();
      const created = {
        id: `bind-${bindingsByServer[sid].length + 1}`,
        server_id: sid,
        target_type: body.target_type || 'TIER2_TOOL',
        target_id: body.target_id,
        tool_name: 'read_ticket',
        tool_name_override: body.tool_name_override || null,
        description: 'Fetch a support ticket',
        required_scopes: body.required_scopes || [],
        is_enabled: true,
      };
      bindingsByServer[sid].push(created);
      return route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify(created),
      });
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        items: bindingsByServer[sid],
        total: bindingsByServer[sid].length,
      }),
    });
  });

  await page.route('**/api/studio/mcp-servers*', (route) => {
    if (route.request().method() === 'POST') {
      const body = route.request().postDataJSON();
      const created = {
        id: 'srv-hosted-1',
        scope: 'tenant',
        server_kind: body.server_kind || 'hosted',
        require_auth_for_list: body.require_auth_for_list ?? true,
        customer_id: body.customer_id || 'cust-a',
        slug: body.slug,
        name: body.name,
        description: body.description || null,
        endpoint_url: `/api/mcp/gateway.com/${body.slug}`,
        auth_type: body.auth_type || 'bearer',
        oauth_app_id: body.oauth_app_id || null,
        is_enabled: Boolean(body.is_enabled),
        effective_enabled: Boolean(body.is_enabled),
        disabled_globally: false,
        health_status: 'untested',
      };
      servers.push(created);
      return route.fulfill({
        status: 201,
        contentType: 'application/json',
        body: JSON.stringify(created),
      });
    }
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ items: servers, total: servers.length }),
    });
  });

  await page.route('**/api/mcp/gateway.com/**', (route) =>
    route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({
        jsonrpc: '2.0',
        id: 1,
        result: {
          tools: [
            {
              name: 'read_ticket',
              description: 'Fetch a support ticket',
              _meta: { required_scopes: ['tickets/read'] },
            },
          ],
        },
      }),
    }),
  );
}

test.describe('@mcp @oauth @feature:studio Hosted MCP Servers & OAuth Apps (all personas)', () => {
  test('tenant_admin validates, tests, saves OAuth app, creates hosted MCP server, attaches tool, and runs tools/list', async ({
    browser,
    request,
  }) => {
    test.setTimeout(60_000);
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await setupMockMcpState(page);

      const oauthPage = new StudioOAuthPage(page);
      const mcpPage = new StudioMcpPage(page);

      // 1. OAuth App Drawer: field validation + Microsoft note + Test Connection + Save
      await oauthPage.goto();
      await oauthPage.openNewAppDrawer();

      // Client ID empty -> Test Connection must stay disabled
      await expect(oauthPage.testConnectionButton).toBeDisabled();

      // Submit empty form -> inline field errors render
      await oauthPage.submitCreate();
      await expect(page.getByText('App name is required.')).toBeVisible();
      await expect(page.getByText('Client ID is required.')).toBeVisible();

      // Select Microsoft / Entra ID -> verify helper note
      await oauthPage.selectPreset('microsoft');
      await expect(oauthPage.microsoftTenantHelperNote).toBeVisible();

      // Verify all 7 presets exist
      const options = await oauthPage.presetSelect.locator('option').allTextContents();
      expect(options).toEqual(
        expect.arrayContaining([
          'Google / Workspace',
          'AWS Cognito',
          'Okta',
          'Microsoft / Entra ID',
          'GitHub',
          'Apple',
          'Custom OAuth 2.0',
        ]),
      );

      // Fill required fields -> Test Connection enables and discovers scopes
      await oauthPage.fillForm({ name: 'Ticketing OAuth', clientId: 'cid-test-1234' });
      await oauthPage.testConnection();
      await expect(page.getByText(/Discovered 2 scope\(s\)/i)).toBeVisible();

      // Save OAuth App
      await oauthPage.submitCreate();
      await oauthPage.expectAppVisible('Ticketing OAuth');

      // 2. Create Hosted MCP Server using the saved OAuth app
      await mcpPage.goto();
      await mcpPage.createHostedServer({
        name: 'Support Ticketing',
        slug: 'support-ticketing',
        authType: 'oauth2',
        oauthAppId: 'oauth-app-1',
      });
      await expect(page.getByText('POST /api/mcp/gateway.com/support-ticketing')).toBeVisible();

      // 3. Manage & Test: attach internal tool with scope, then run tools/list
      await mcpPage.openManageAndTest();
      await mcpPage.openAttachedToolsTab();
      await mcpPage.attachToolInDrawer('tool-ticket-1', 'tickets/read');
      await expect(mcpPage.drawer.getByText('read_ticket', { exact: true })).toBeVisible();

      await mcpPage.runToolsListTest();
      await expect(mcpPage.drawer.getByText(/"tickets\/read"/)).toBeVisible();
    } finally {
      await context.close();
    }
  });

  test('system_admin sees tenant selector when creating an OAuth app and hosted MCP server', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.system_admin);
      await setupMockMcpState(page);
      await page.goto('/studio/oauth');
      await page.getByRole('button', { name: /New OAuth App/i }).click();
      await expect(page.getByLabel(/Tenant \*/i)).toBeVisible();
    } finally {
      await context.close();
    }
  });

  test('workflow_designer has read-only access on /studio/mcp (no Create Hosted Server button)', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.workflow_designer);
      await setupMockMcpState(page);
      await page.goto('/studio/mcp');
      await expect(page.getByRole('heading', { name: 'Gateway-Hosted MCP Servers' })).toBeVisible();
      await expect(page.getByRole('button', { name: 'Create Hosted MCP Server' })).toBeHidden();
    } finally {
      await context.close();
    }
  });

  test('tenant_user is denied access to /studio/mcp governance controls', async ({
    browser,
    request,
  }) => {
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_user);
      await page.goto('/studio/mcp');
      await expect(page.getByRole('button', { name: 'Create Hosted MCP Server' })).toBeHidden();
    } finally {
      await context.close();
    }
  });

  test('tenant_admin can configure all 4 inbound auth_type values across topic-based hosted MCP servers', async ({
    browser,
    request,
  }) => {
    test.setTimeout(60_000);
    const context = await browser.newContext({ viewport: { width: 1366, height: 900 } });
    const page = await context.newPage();
    try {
      await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      await setupMockMcpState(page);

      const createdAuthTypes: Array<{ slug: string; auth_type: string; oauth_app_id: string | null }> = [];
      const createdServers: Record<string, any>[] = [];
      await page.route('**/api/studio/mcp-oauth-apps*', (route) =>
        route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({
            total: 1,
            items: [
              {
                id: 'oauth-app-1',
                customer_id: 'cust-a',
                name: 'Ticketing OAuth',
                provider_preset: 'custom',
                auth_url: 'https://idp.example.com/auth',
                token_url: 'https://idp.example.com/token',
                scopes: 'openid tickets/read',
                use_pkce: true,
                client_id_hint: '••••1234',
                has_client_secret: true,
              },
            ],
          }),
        }),
      );
      await page.route('**/api/studio/mcp-servers*', (route) => {
        if (route.request().method() === 'POST') {
          const body = route.request().postDataJSON();
          createdAuthTypes.push({
            slug: body.slug,
            auth_type: body.auth_type,
            oauth_app_id: body.oauth_app_id || null,
          });
          const created = {
            id: `srv-${createdAuthTypes.length}`,
            scope: 'tenant',
            server_kind: 'hosted',
            require_auth_for_list: body.require_auth_for_list ?? true,
            customer_id: 'cust-a',
            slug: body.slug,
            name: body.name,
            endpoint_url: `/api/mcp/gateway.com/${body.slug}`,
            auth_type: body.auth_type,
            oauth_app_id: body.oauth_app_id || null,
            is_enabled: Boolean(body.is_enabled),
            effective_enabled: Boolean(body.is_enabled),
            disabled_globally: false,
            health_status: 'untested',
          };
          createdServers.push(created);
          return route.fulfill({
            status: 201,
            contentType: 'application/json',
            body: JSON.stringify(created),
          });
        }
        return route.fulfill({
          status: 200,
          contentType: 'application/json',
          body: JSON.stringify({ items: createdServers, total: createdServers.length }),
        });
      });

      const mcpPage = new StudioMcpPage(page);
      const cases: Array<{ name: string; slug: string; authType: HostedMcpAuthType }> = [
        { name: 'Inventory Public', slug: 'inventory-ops', authType: 'none' },
        { name: 'Support Ticketing', slug: 'support-ticketing', authType: 'bearer' },
        { name: 'Events Hub', slug: 'events-hub', authType: 'api_key_header' },
        { name: 'OAuth Ticketing', slug: 'oauth-ticketing', authType: 'oauth2' },
      ];

      await mcpPage.goto();
      for (const item of cases) {
        await mcpPage.createHostedServer({
          name: item.name,
          slug: item.slug,
          authType: item.authType,
          oauthAppId: item.authType === 'oauth2' ? 'oauth-app-1' : undefined,
        });
      }

      expect(createdAuthTypes).toEqual([
        { slug: 'inventory-ops', auth_type: 'none', oauth_app_id: null },
        { slug: 'support-ticketing', auth_type: 'bearer', oauth_app_id: null },
        { slug: 'events-hub', auth_type: 'api_key_header', oauth_app_id: null },
        { slug: 'oauth-ticketing', auth_type: 'oauth2', oauth_app_id: 'oauth-app-1' },
      ]);
    } finally {
      await context.close();
    }
  });
});

import http from 'node:http';
import crypto from 'node:crypto';
import { test, expect } from '@playwright/test';
import { signInBrowserContext } from '../../support/api-helpers';
import { API_URL, USER_PROFILES } from '../../support/profiles';
import { StudioOAuthPage } from '../../pages/StudioOAuthPage';
import { StudioMcpPage, type HostedMcpAuthType } from '../../pages/StudioMcpPage';
import { StudioAgentBuilderPage } from '../../pages/StudioAgentBuilderPage';

interface MockOAuthHandle {
  baseUrl: string;
  jwksUrl: string;
  introspectionUrl: string;
  tokenUrl: string;
  authUrl: string;
  mintJwt: (opts: { scope: string; aud?: string; iss?: string; expiresInSec?: number }) => string;
  close: () => Promise<void>;
}

function b64url(input: Buffer | string): string {
  return Buffer.from(input).toString('base64url');
}

async function startMockOAuthServer(): Promise<MockOAuthHandle> {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('rsa', { modulusLength: 2048 });
  const jwk = publicKey.export({ format: 'jwk' }) as { n: string; e: string };
  const kid = 'e2e-rsa-key-1';

  let baseUrl = '';
  const server = http.createServer((req, res) => {
    const sendJson = (status: number, body: Record<string, unknown>) => {
      const payload = JSON.stringify(body);
      res.writeHead(status, {
        'Content-Type': 'application/json',
        'Content-Length': Buffer.byteLength(payload),
      });
      res.end(payload);
    };

    if (req.url === '/.well-known/openid-configuration' && req.method === 'GET') {
      return sendJson(200, {
        issuer: baseUrl,
        jwks_uri: `${baseUrl}/jwks.json`,
        introspection_endpoint: `${baseUrl}/oauth/introspect`,
        token_endpoint: `${baseUrl}/oauth/token`,
        scopes_supported: ['openid', 'tickets/read', 'tickets/write', 'events/publish'],
      });
    }
    if (req.url === '/jwks.json' && req.method === 'GET') {
      return sendJson(200, {
        keys: [{ kty: 'RSA', use: 'sig', alg: 'RS256', kid, n: jwk.n, e: jwk.e }],
      });
    }
    if (req.url === '/oauth/introspect' && req.method === 'POST') {
      return sendJson(200, { active: false });
    }
    return sendJson(404, { error: 'not_found' });
  });

  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const addr = server.address();
  const port = typeof addr === 'object' && addr ? addr.port : 0;
  baseUrl = `http://127.0.0.1:${port}`;

  const mintJwt = (opts: { scope: string; aud?: string; iss?: string; expiresInSec?: number }) => {
    const now = Math.floor(Date.now() / 1000);
    const header = b64url(JSON.stringify({ alg: 'RS256', typ: 'JWT', kid }));
    const payload = b64url(
      JSON.stringify({
        sub: 'e2e-oauth-client',
        iss: opts.iss ?? baseUrl,
        aud: opts.aud ?? 'hosted-mcp-e2e',
        iat: now,
        exp: now + (opts.expiresInSec ?? 300),
        scope: opts.scope,
      }),
    );
    const signer = crypto.createSign('RSA-SHA256');
    signer.update(`${header}.${payload}`);
    signer.end();
    const sig = signer.sign(privateKey).toString('base64url');
    return `${header}.${payload}.${sig}`;
  };

  return {
    baseUrl,
    jwksUrl: `${baseUrl}/jwks.json`,
    introspectionUrl: `${baseUrl}/oauth/introspect`,
    tokenUrl: `${baseUrl}/oauth/token`,
    authUrl: `${baseUrl}/authorize`,
    mintJwt,
    close: () => new Promise<void>((resolve) => server.close(() => resolve())),
  };
}

test.describe('@journey @mcp @oauth @full Greenfield Real-Backend MCP, OAuth & Agent Journey', () => {
  test('Full live lifecycle: OAuth app → 4 hosted MCP auth types → attach tools → live tools/list & auth checks → Agent with tool', async ({
    browser,
    request,
  }) => {
    test.setTimeout(180_000);
    const runId = Date.now().toString(36);
    const oauthName = `E2E OAuth ${runId}`;
    const agentName = `E2E Agent ${runId}`;
    const createdOAuthIds: string[] = [];
    const createdServerIds: string[] = [];
    const createdAgentIds: string[] = [];
    let authHeaders: Record<string, string> = {};

    const mockOAuth = await startMockOAuthServer();
    const context = await browser.newContext({ viewport: { width: 1400, height: 900 } });
    const page = await context.newPage();
    page.setDefaultTimeout(15_000);

    try {
      // 1. Sign in as tenant_admin against REAL backend
      const session = await signInBrowserContext(context, page, request, USER_PROFILES.tenant_admin);
      authHeaders = { Authorization: `Bearer ${session.token}` };

      // Pick one real enabled Tier-2 tool from the DB to attach across hosted servers & agent
      const toolsRes = await request.get(`${API_URL}/api/studio/v2/tools?limit=20`, { headers: authHeaders });
      expect(toolsRes.ok()).toBeTruthy();
      const toolsBody = await toolsRes.json();
      const toolItems: Array<{ id: string; slug: string; name: string; is_enabled?: boolean }> =
        Array.isArray(toolsBody?.items) ? toolsBody.items : [];
      const firstTool = toolItems.find((t) => t.is_enabled !== false) || toolItems[0];
      expect(firstTool, 'Expected at least 1 real Tier-2 tool in the workspace').toBeTruthy();

      const oauthPage = new StudioOAuthPage(page);
      const mcpPage = new StudioMcpPage(page);
      const agentPage = new StudioAgentBuilderPage(page);

      // 2. /studio/oauth — Create real OAuth App pointing to ephemeral mock OIDC/OAuth server
      await oauthPage.goto();
      await oauthPage.openNewAppDrawer();
      await expect(oauthPage.testConnectionButton).toBeDisabled();

      await oauthPage.fillForm({
        preset: 'custom',
        name: oauthName,
        clientId: `e2e-cid-${runId}`,
        clientSecret: `e2e-csec-${runId}`,
        authorizationUrl: mockOAuth.authUrl,
        tokenUrl: mockOAuth.tokenUrl,
        revocationUrl: '',
        scopes: 'openid tickets/read tickets/write',
        issuer: mockOAuth.baseUrl,
        audience: 'hosted-mcp-e2e',
        jwksUrl: mockOAuth.jwksUrl,
      });

      await oauthPage.testConnection();
      await oauthPage.submitCreate();
      await oauthPage.expectAppVisible(oauthName);

      // Reload to verify real DB persistence
      await page.reload();
      await oauthPage.expectAppVisible(oauthName);

      const oauthListRes = await request.get(`${API_URL}/api/studio/mcp-oauth-apps`, { headers: authHeaders });
      const oauthList = await oauthListRes.json();
      const createdOAuth = (oauthList.items || []).find((a: any) => a.name === oauthName);
      expect(createdOAuth?.id).toBeTruthy();
      createdOAuthIds.push(createdOAuth.id);

      // 3. /studio/mcp — Create all 4 Hosted MCP Server auth types via UI
      const serverSpecs: Array<{
        name: string;
        slug: string;
        authType: HostedMcpAuthType;
        scopes: string;
      }> = [
        { name: `Inv None ${runId}`, slug: `inv-none-${runId}`, authType: 'none', scopes: 'inventory/write' },
        { name: `Tkt Bearer ${runId}`, slug: `tkt-bearer-${runId}`, authType: 'bearer', scopes: 'tickets/read' },
        { name: `Evt Key ${runId}`, slug: `evt-key-${runId}`, authType: 'api_key_header', scopes: 'events/publish' },
        { name: `OAuth Tkt ${runId}`, slug: `oauth-tkt-${runId}`, authType: 'oauth2', scopes: 'tickets/write' },
      ];

      await mcpPage.goto();
      for (const spec of serverSpecs) {
        await mcpPage.createHostedServer({
          name: spec.name,
          slug: spec.slug,
          authType: spec.authType,
          oauthAppId: spec.authType === 'oauth2' ? createdOAuth.id : undefined,
        });
      }

      // Reload to confirm real DB persistence of all 4 hosted servers
      await page.reload();
      for (const spec of serverSpecs) {
        await expect(page.getByText(spec.name)).toBeVisible();
      }

      // Fetch real created server records & enable them
      const srvListRes = await request.get(`${API_URL}/api/studio/mcp-servers?server_kind=hosted`, {
        headers: authHeaders,
      });
      const srvList = await srvListRes.json();
      const srvBySlug: Record<string, any> = {};
      for (const spec of serverSpecs) {
        const found = (srvList.items || []).find((s: any) => s.slug === spec.slug);
        expect(found?.id, `Missing created server ${spec.slug}`).toBeTruthy();
        createdServerIds.push(found.id);
        srvBySlug[spec.slug] = found;

        // Attach the real Tier-2 tool with distinct required_scopes via API
        const bindRes = await request.post(`${API_URL}/api/studio/mcp-servers/${found.id}/bindings`, {
          headers: authHeaders,
          data: {
            target_type: 'TIER2_TOOL',
            target_id: firstTool.id,
            required_scopes: [spec.scopes],
            is_enabled: true,
          },
        });
        expect(bindRes.ok(), `Binding failed for ${spec.slug}: ${await bindRes.text()}`).toBeTruthy();

        // Ensure server is enabled (and set require_auth_for_list=false on the `none` server)
        const putRes = await request.put(`${API_URL}/api/studio/mcp-servers/${found.id}`, {
          headers: authHeaders,
          data: {
            is_enabled: true,
            ...(spec.authType === 'none' ? { require_auth_for_list: false } : {}),
          },
        });
        expect(putRes.ok(), `Enable failed for ${spec.slug}: ${putRes.status()} ${await putRes.text()}`).toBeTruthy();
        const updatedSrv = await putRes.json();
        expect(updatedSrv.is_enabled, `Server ${spec.slug} did not enable`).toBe(true);
        srvBySlug[spec.slug] = updatedSrv;
      }

      // 4. Open Manage & Test drawer in UI for the `none` server and verify tools/list JSON
      await page.reload();
      await mcpPage.openManageAndTest(serverSpecs[0].name);
      await mcpPage.openAttachedToolsTab();
      await expect(mcpPage.drawer.getByText(firstTool.slug, { exact: true })).toBeVisible();
      await mcpPage.runToolsListTest();
      await expect(mcpPage.drawer.getByText(new RegExp(firstTool.slug))).toBeVisible();

      // 5. Real HTTP verification across ALL 4 auth types against live backend
      const origin = new URL(API_URL).origin;
      const rpcList = { jsonrpc: '2.0', id: 1, method: 'tools/list' };
      const rpcCall = {
        jsonrpc: '2.0',
        id: 2,
        method: 'tools/call',
        params: { name: firstTool.slug, arguments: {} },
      };

      // (a) none: unauth tools/list -> 200; scoped tools/call -> 403 insufficient_scope
      const rNoneList = await request.post(`${origin}${srvBySlug[serverSpecs[0].slug].endpoint_url}`, {
        data: rpcList,
      });
      expect(rNoneList.status()).toBe(200);
      const rNoneCall = await request.post(`${origin}${srvBySlug[serverSpecs[0].slug].endpoint_url}`, {
        data: rpcCall,
      });
      expect(rNoneCall.status()).toBe(403);

      // (b) bearer: unauth tools/list -> 401; auth tools/list -> 200
      const bearerUrl = `${origin}${srvBySlug[serverSpecs[1].slug].endpoint_url}`;
      const rBearerUnauth = await request.post(bearerUrl, {
        data: rpcList,
      });
      expect(
        rBearerUnauth.status(),
        `Expected 401 at ${bearerUrl}, got ${rBearerUnauth.status()}: ${await rBearerUnauth.text()}`,
      ).toBe(401);
      const rBearerAuth = await request.post(`${origin}${srvBySlug[serverSpecs[1].slug].endpoint_url}`, {
        headers: authHeaders,
        data: rpcList,
      });
      expect(rBearerAuth.status()).toBe(200);

      // (c) api_key_header: unauth -> 401; invalid key -> 401
      const rKeyUnauth = await request.post(`${origin}${srvBySlug[serverSpecs[2].slug].endpoint_url}`, {
        data: rpcList,
      });
      expect(rKeyUnauth.status()).toBe(401);
      const rKeyBad = await request.post(`${origin}${srvBySlug[serverSpecs[2].slug].endpoint_url}`, {
        headers: { 'X-API-Key': 'gw_live_invalid_e2e_key' },
        data: rpcList,
      });
      expect(rKeyBad.status()).toBe(401);

      // (d) oauth2: unauth -> 401; expired JWT -> 401; wrong scope JWT -> 403
      const oauthUrl = `${origin}${srvBySlug[serverSpecs[3].slug].endpoint_url}`;
      const rOauthUnauth = await request.post(oauthUrl, { data: rpcCall });
      expect(rOauthUnauth.status()).toBe(401);
      const badExpJwt = mockOAuth.mintJwt({ scope: 'tickets/write', expiresInSec: -60 });
      const rOauthExp = await request.post(oauthUrl, {
        headers: { Authorization: `Bearer ${badExpJwt}` },
        data: rpcCall,
      });
      expect(rOauthExp.status()).toBe(401);
      const wrongScopeJwt = mockOAuth.mintJwt({ scope: 'tickets/read' });
      const rOauthScope = await request.post(oauthUrl, {
        headers: { Authorization: `Bearer ${wrongScopeJwt}` },
        data: rpcCall,
      });
      expect(rOauthScope.status()).toBe(403);

      // 6. /studio/agents — Create real agent via UI, attach real Tier-2 tool, save & verify persistence
      await agentPage.goto('new');
      await agentPage.fillDetails(agentName, 'Use attached tools carefully during E2E verification.');
      await agentPage.openToolPicker();
      await agentPage.attachCardByText(firstTool.name);
      await agentPage.closeToolPicker();
      await agentPage.save();
      await expect(page.getByText(/Agent saved|created/i).first()).toBeVisible();

      // Lookup created agent ID for cleanup & reload verification
      const agListRes = await request.get(`${API_URL}/api/studio/agents`, { headers: authHeaders });
      const agList = await agListRes.json();
      const createdAgent = (agList.items || []).find((a: any) => a.name === agentName);
      expect(createdAgent?.id).toBeTruthy();
      createdAgentIds.push(createdAgent.id);

      await agentPage.goto(createdAgent.id);
      await expect(page.getByRole('heading', { name: agentName })).toBeVisible();
      await expect(page.getByText(firstTool.name).first()).toBeVisible();
    } finally {
      // Clean up all created E2E records from the real DB
      // Agents are stored as workflows; DELETE /api/studio/agents/{id} does not exist (405).
      for (const id of createdAgentIds) {
        await request.delete(`${API_URL}/workflows/${id}`, { headers: authHeaders }).catch(() => {});
      }
      for (const id of createdServerIds) {
        await request.delete(`${API_URL}/api/studio/mcp-servers/${id}`, { headers: authHeaders }).catch(() => {});
      }
      for (const id of createdOAuthIds) {
        await request.delete(`${API_URL}/api/studio/mcp-oauth-apps/${id}`, { headers: authHeaders }).catch(() => {});
      }
      await context.close();
      await mockOAuth.close();
    }
  });
});

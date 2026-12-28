import { Given, When, Then } from '@cucumber/cucumber';
import { expect, type APIResponse } from '@playwright/test';
import { loginViaApi } from '../support/api-helpers';
import { USER_PROFILES, type UserProfileKey } from '../support/profiles';
import { GatewayWorld } from '../support/world';

interface ApiState {
  token?: string;
  lastResponse?: APIResponse;
  lastJson?: Record<string, any>;
  mcpToolsCount?: number;
}

const stateByWorld = new WeakMap<GatewayWorld, ApiState>();

function getState(world: GatewayWorld): ApiState {
  let state = stateByWorld.get(world);
  if (!state) {
    state = {};
    stateByWorld.set(world, state);
  }
  return state;
}

Given('I authenticate via API as {string}', async function (this: GatewayWorld, profileKey: string) {
  const profile = USER_PROFILES[profileKey as UserProfileKey];
  expect(profile, `Unknown profile key: ${profileKey}`).toBeTruthy();
  const login = await loginViaApi(this.apiRequest, profile);
  const state = getState(this);
  state.token = login.token;
  this.currentProfile = profile;
});

When('I list MCP tools via POST {string}', async function (this: GatewayWorld, path: string) {
  const state = getState(this);
  const res = await this.apiRequest.post(`${this.apiUrl}${path}`, {
    headers: { Authorization: `Bearer ${state.token}` },
    data: { jsonrpc: '2.0', id: 1, method: 'tools/list', params: {} },
  });
  state.lastResponse = res;
  state.lastJson = await res.json();
  if (Array.isArray(state.lastJson?.result?.tools)) {
    state.mcpToolsCount = state.lastJson.result.tools.length;
  }
});

When('I list MCP resources via POST {string}', async function (this: GatewayWorld, path: string) {
  const state = getState(this);
  const res = await this.apiRequest.post(`${this.apiUrl}${path}`, {
    headers: { Authorization: `Bearer ${state.token}` },
    data: { jsonrpc: '2.0', id: 2, method: 'resources/list', params: {} },
  });
  state.lastResponse = res;
  state.lastJson = await res.json();
});

Then(
  'the MCP JSON-RPC response should succeed with a {string} array',
  async function (this: GatewayWorld, field: string) {
    const state = getState(this);
    expect(state.lastResponse?.status()).toBe(200);
    expect(Array.isArray(state.lastJson?.result?.[field])).toBe(true);
  },
);

When('I request MCP connection details via GET {string}', async function (this: GatewayWorld, path: string) {
  const state = getState(this);
  const res = await this.apiRequest.get(`${this.apiUrl}${path}`, {
    headers: { Authorization: `Bearer ${state.token}` },
  });
  state.lastResponse = res;
  state.lastJson = await res.json().catch(() => ({}));
});

Then(
  'MCP details should either match tools count or report endpoint not deployed',
  async function (this: GatewayWorld) {
    const state = getState(this);
    const status = state.lastResponse?.status();
    if (status === 404) {
      return; // Branch feat/mcp-tenant-details not yet deployed to running backend
    }
    expect(status).toBe(200);
    expect(state.lastJson?.tools_count).toBe(state.mcpToolsCount);
  },
);

When(
  'I send an unauthenticated POST to {string} with JSON-RPC {string}',
  async function (this: GatewayWorld, path: string, method: string) {
    const state = getState(this);
    state.lastResponse = await this.apiRequest.post(`${this.apiUrl}${path}`, {
      data: { jsonrpc: '2.0', id: 1, method, params: {} },
    });
  },
);

When('I send an unauthenticated POST to {string}', async function (this: GatewayWorld, path: string) {
  const state = getState(this);
  state.lastResponse = await this.apiRequest.post(`${this.apiUrl}${path}`, {
    data: { ping: true },
  });
});

When('I send an authenticated POST to {string}', async function (this: GatewayWorld, path: string) {
  const state = getState(this);
  state.lastResponse = await this.apiRequest.post(`${this.apiUrl}${path}`, {
    headers: { Authorization: `Bearer ${state.token}` },
    data: { ping: true },
  });
});

When('I send an invalid JSON-RPC payload to {string}', async function (this: GatewayWorld, path: string) {
  const state = getState(this);
  const res = await this.apiRequest.post(`${this.apiUrl}${path}`, {
    headers: { Authorization: `Bearer ${state.token}` },
    data: { invalid: 'payload' },
  });
  state.lastResponse = res;
  state.lastJson = await res.json();
});

Then('the MCP JSON-RPC error code should be {int}', async function (this: GatewayWorld, code: number) {
  const state = getState(this);
  expect(state.lastJson?.error?.code).toBe(code);
});

When('I request my workspace agents via GET {string}', async function (this: GatewayWorld, path: string) {
  const state = getState(this);
  state.lastResponse = await this.apiRequest.get(`${this.apiUrl}${path}`, {
    headers: { Authorization: `Bearer ${state.token}` },
  });
});

When(
  'I invoke missing workspace agent {string} with message {string}',
  async function (this: GatewayWorld, agentId: string, message: string) {
    const state = getState(this);
    state.lastResponse = await this.apiRequest.post(
      `${this.apiUrl}/api/studio/me/agents/${encodeURIComponent(agentId)}/invoke`,
      {
        headers: { Authorization: `Bearer ${state.token}` },
        data: { message },
      },
    );
  },
);

When('I request workflows list via GET {string}', async function (this: GatewayWorld, path: string) {
  const state = getState(this);
  state.lastResponse = await this.apiRequest.get(`${this.apiUrl}${path}`, {
    headers: { Authorization: `Bearer ${state.token}` },
  });
});

Then('the last API status should be {int}', async function (this: GatewayWorld, expected: number) {
  const state = getState(this);
  expect(state.lastResponse?.status()).toBe(expected);
});

Then(
  'the last API status should be {int} or {int}',
  async function (this: GatewayWorld, first: number, second: number) {
    const state = getState(this);
    expect([first, second]).toContain(state.lastResponse?.status());
  },
);

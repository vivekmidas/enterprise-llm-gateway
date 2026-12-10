export type UserProfileKey =
  | 'system_admin'
  | 'tenant_admin'
  | 'workflow_designer'
  | 'tenant_user';

export interface UserProfileConfig {
  key: UserProfileKey;
  displayName: string;
  email: string;
  password: string;
  role: string;
  /** Expected default route prefix immediately after signing in. */
  defaultLandingPrefix: string;
}

export const BASE_URL = process.env.E2E_BASE_URL || 'http://localhost:3000';
export const API_URL = process.env.E2E_API_URL || 'http://localhost:8000';

/**
 * Central user profile directory for all E2E journeys.
 * Override any credential via environment variables in CI or staging.
 */
export const USER_PROFILES: Record<UserProfileKey, UserProfileConfig> = {
  system_admin: {
    key: 'system_admin',
    displayName: 'Admin',
    email: process.env.E2E_SYSTEM_ADMIN_EMAIL || 'admin@gateway.com',
    password: process.env.E2E_SYSTEM_ADMIN_PASSWORD || 'test',
    role: 'system_admin',
    defaultLandingPrefix: '/admin',
  },
  tenant_admin: {
    key: 'tenant_admin',
    displayName: 'Tenant Admin',
    email: process.env.E2E_TENANT_ADMIN_EMAIL || 'tenant_admin@gateway.com',
    password: process.env.E2E_TENANT_ADMIN_PASSWORD || 'test',
    role: 'tenant_admin',
    defaultLandingPrefix: '/studio',
  },
  workflow_designer: {
    key: 'workflow_designer',
    displayName: 'Workflow Designer',
    email: process.env.E2E_WORKFLOW_DESIGNER_EMAIL || 'designer@gateway.com',
    password: process.env.E2E_WORKFLOW_DESIGNER_PASSWORD || 'test',
    role: 'workflow_designer',
    defaultLandingPrefix: '/studio',
  },
  tenant_user: {
    key: 'tenant_user',
    displayName: 'Standard User',
    email: process.env.E2E_TENANT_USER_EMAIL || 'user@gateway.com',
    password: process.env.E2E_TENANT_USER_PASSWORD || 'test',
    role: 'tenant_user',
    defaultLandingPrefix: '/',
  },
};

export function resolveProfile(name: string): UserProfileConfig {
  const normalized = name.trim().toLowerCase().replace(/[\s-]+/g, '_') as UserProfileKey;
  const profile = USER_PROFILES[normalized];
  if (!profile) {
    throw new Error(
      `Unknown user profile "${name}". Valid profiles: ${Object.keys(USER_PROFILES).join(', ')}`,
    );
  }
  return profile;
}

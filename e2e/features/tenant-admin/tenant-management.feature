@journey @regression @tenant-admin @role:tenant-admin @admin @feature:tenant-admin
Feature: Tenant Admin Console Journey
  As a Tenant Administrator
  I want to sign in to my organization's admin console and manage my tenant users and API keys
  So that I can administer my team without affecting other tenants

  @smoke @sanity @feature:auth
  Scenario: Tenant admin signs in and reaches the Studio Control Panel
    Given I am on the login page
    When I sign in as a "tenant_admin" using the login form
    Then I should be on a page matching "/studio"
    And I should see the heading "Studio Control Panel"

  @sanity @feature:admin-users
  Scenario: Tenant admin creates a new user inside their tenant and verifies persistence
    Given I am signed in as a "tenant_admin"
    When I open the "/admin/users" page
    Then I should see the heading "User Management"
    When I create a test user named "Tenant Team Member"
    Then the created test user should appear in the user list
    When I reload the page
    Then the created test user should appear in the user list

  @smoke @feature:api-keys
  Scenario: Tenant admin opens API Keys management
    Given I am signed in as a "tenant_admin"
    When I open the "/admin/api-keys" page
    Then I should see the heading "API Keys"

  @sanity @negative @rbac
  Scenario: Tenant admin cannot access system-level customer management
    Given I am signed in as a "tenant_admin"
    When I open the "/admin/customers" page
    Then I should be redirected away from "/admin/customers"

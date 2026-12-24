@journey @regression @system-admin @role:system-admin @admin @feature:admin-users
Feature: System Admin Core Console Management
  As a System Administrator
  I want to manage customer tenants, node allotment, users, API keys, and workflows
  So that organizations can be onboarded and governed centrally

  @sanity
  Scenario: System admin creates a user and verifies reload persistence
    Given I am signed in as a "system_admin"
    When I open the "/admin/users" page
    Then I should see the heading "User Management"
    When I create a test user named "E2E QA User"
    Then the created test user should appear in the user list
    When I reload the page
    Then the created test user should appear in the user list

  @sanity @feature:admin-tenants
  Scenario: System admin creates a tenant, persists across reload, and opens node allotment
    Given I am signed in as a "system_admin"
    When I open the "/admin/customers" page
    Then I should see the heading "Customer Management"
    When I create a test tenant named "E2E QA Tenant"
    Then the created test tenant should persist after reload
    When I open node allotment for the created test tenant
    Then the tenant node management view should be visible

  @sanity @feature:api-keys
  Scenario: System admin generates an API key, verifies reload persistence, and revokes it
    Given I am signed in as a "system_admin"
    When I open the "/admin/api-keys" page
    Then I should see the heading "API Keys"
    When I generate an API key named "E2E Journey Key"
    Then the generated API key should persist after reload
    When I revoke the generated API key
    Then the generated API key should be marked revoked or removed

  @smoke
  Scenario Outline: System admin can open core management sections
    Given I am signed in as a "system_admin"
    When I open the "<route>" page
    Then I should see the heading "<heading>"

    Examples:
      | route            | heading             |
      | /admin/customers | Customer Management |
      | /admin/users     | User Management     |
      | /admin/api-keys  | API Keys            |
      | /admin/workflows | Workflow Catalog    |

@journey @system-admin @admin @feature:admin-users
Feature: System Admin Core Console Management
  As a System Administrator
  I want to manage customer tenants, users, API keys, and workflows
  So that organizations can be onboarded and governed centrally

  Scenario: System admin creates a user and sees it in User Management
    Given I am signed in as a "system_admin"
    When I open the "/admin/users" page
    Then I should see the heading "User Management"
    When I create a test user named "E2E QA User"
    Then the created test user should appear in the user list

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

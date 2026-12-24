@journey @regression @system-admin @feature:auth
Feature: Authentication, Multi-Persona Login, and Admin Navigation
  As a User or System Administrator
  I want non-users blocked from signing in, valid personas routed to their workspace,
  and System Admin able to open core admin modules and critical tables
  So that platform access and core consoles are verified end to end

  @smoke @sanity @negative @role:visitor
  Scenario Outline: Non-users and invalid credentials cannot sign in
    Given I am on the login page
    When I sign in with email "<email>" and password "<password>"
    Then I should see the login error "Invalid credential or password does not match"
    And I should be on a page matching "/login"

    Examples:
      | email                    | password           |
      | nobody@gateway.test      | wrong-password-123 |
      | admin@gateway.com        | wrong-password-123 |

  @smoke @sanity @role:system-admin @role:tenant-admin @role:workflow-designer
  Scenario Outline: Valid personas sign in and land on their expected workspace
    Given I am on the login page
    When I sign in as a "<persona>" using the login form
    Then I should be on a page matching "<landing>"

    Examples:
      | persona           | landing |
      | system_admin      | /admin  |
      | tenant_admin      | /studio |
      | workflow_designer | /studio |

  @smoke @sanity @role:system-admin @feature:admin
  Scenario: System admin inspects available admin modules and critical tables
    Given I am signed in as a "system_admin"
    Then the admin modules navigation should be visible
    When I click the admin section tab "nodes"
    Then I should be on a page matching "/admin/nodes"
    And I should see the heading "Nodes Catalog Registry"
    And the critical data table should be visible
    When I click the admin section tab "customers"
    Then I should be on a page matching "/admin/customers"
    And I should see the heading "Customer Management"
    And the critical data table should be visible
    When I click the admin section tab "api-keys"
    Then I should be on a page matching "/admin/api-keys"
    And I should see the heading "API Keys"
    And the critical data table should be visible
    When I click the admin section tab "workflows"
    Then I should be on a page matching "/admin/workflows"
    And I should see the heading "Workflow Catalog"
    And the critical data table should be visible
    When I click the admin section tab "users"
    Then I should be on a page matching "/admin/users"
    And I should see the heading "User Management"
    And the critical data table should be visible

  @smoke @sanity @role:system-admin @feature:studio
  Scenario: System admin switches from Admin Console to Studio Control Panel and back
    Given I am signed in as a "system_admin"
    When I switch role to "Studio"
    Then I should be on a page matching "/studio"
    And I should see the heading "Studio Control Panel"
    When I switch role to "Admin"
    Then I should be on a page matching "/admin"

  @smoke @sanity @role:system-admin @rbac
  Scenario: System admin logs out and cannot reopen admin routes or go back
    Given I am signed in as a "system_admin"
    When I log out
    Then I should be on a page matching "/login"
    When I navigate back in browser history
    Then I should be on a page matching "/login"
    When I open the "/admin/users" page
    Then I should be on a page matching "/login"

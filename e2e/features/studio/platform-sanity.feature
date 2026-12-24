@sanity @regression @feature:studio
Feature: Platform Sanity — Auth, Node Config, Tool, Agent, and Execution
  As a Tenant Admin
  I want to verify authentication, Node Config creation, Tool creation and versioning, Agent assembly, and execution
  So that I can confirm core platform workflows work end to end

  @auth @feature:auth @smoke @role:tenant-admin
  Scenario: Invalid login is blocked, valid login opens Studio, and logout guards Studio
    Given I am on the login page
    When I sign in with email "invalid-user@gateway.com" and password "wrong-password-123"
    Then I should see the login error "Invalid credential or password does not match"
    When I sign in as a "tenant_admin" using the login form
    Then the Studio overview KPIs should be visible
    When I log out
    And I open the "/studio" page
    Then I should be on a page matching "/login"

  @journey @smoke @role:tenant-admin
  Scenario: Tenant admin builds and runs a customer ticket checking agent end to end
    Given I am on the login page
    And I sign in as a "tenant_admin" using the login form
    And the Studio overview KPIs should be visible
    When I create a ticket Node Config using base node "sqlite_query_executor"
    Then the created Node Config should persist after reload
    When I create a customer ticket Tool bound to that Node Config
    Then the created Tool should persist after reload
    When I create a ticket Agent and attach that Tool
    Then the created Agent and Tool binding should persist after reload
    When I execute the Agent with prompt "Check open customer tickets for cust-42"
    Then the Agent should display a ticket summary and tool trace
    When the Agent execution endpoint fails with status 500
    Then the Agent should surface an error message gracefully
    When I publish a new version of the created Tool
    Then the Tool should show version 2 ready for next update
    When I open the "/studio/runs" page
    Then I should see the heading "Runs & Profiling"

  @negative @role:tenant-admin
  Scenario: Required fields prevent saving empty Node Config, Tool, and Agent
    Given I am signed in as a "tenant_admin"
    Then saving a Node Config without a name should be disabled
    And saving a Tool without a name should be disabled
    And saving an Agent without a name should be disabled

  @negative @rbac @role:tenant-user
  Scenario: Standard tenant user cannot see Studio creation controls
    Given I am signed in as a "tenant_user"
    When I open the "/studio/tools?subtab=resources" page
    Then Studio creation buttons should be hidden

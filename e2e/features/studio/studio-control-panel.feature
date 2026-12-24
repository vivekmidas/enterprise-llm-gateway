@journey @regression @feature:studio
Feature: Unified Studio Control Panel
  As a Tenant Admin, Workflow Designer, or System Admin
  I want a unified post-login Studio Control Panel for Agents, Workflows, Tools, and Runs
  So that I can manage, run, edit, and profile AI assets from a single governed workspace

  @smoke @sanity @role:tenant-admin
  Scenario: Tenant admin lands on Studio Control Panel with governance access
    Given I am signed in as a "tenant_admin"
    Then the Studio overview KPIs should be visible
    And the Studio workspace governance section should be visible
    When I navigate to Studio tab "Agents"
    Then I should be on a page matching "/studio/agents"
    And I should see the heading "Agents"
    When I navigate to Studio tab "Workflows"
    Then I should be on a page matching "/studio/workflows"
    And I should see the heading "Workflows"
    When I navigate to Studio tab "Tools & MCP"
    Then I should be on a page matching "/studio/tools"
    And I should see the heading "Tools & MCP Catalog"
    When I navigate to Studio tab "Runs & Profiling"
    Then I should be on a page matching "/studio/runs"
    And I should see the heading "Runs & Profiling"

  @sanity @role:workflow-designer
  Scenario: Workflow designer lands on Studio without Admin governance controls
    Given I am signed in as a "workflow_designer"
    Then the Studio overview KPIs should be visible
    And the Studio workspace governance section should not be visible

  @sanity @role:system-admin
  Scenario: System admin switches to Studio and sees tenant scope selector
    Given I am signed in as a "system_admin"
    When I switch role to "Studio"
    Then the Studio overview KPIs should be visible
    And the Studio tenant scope selector should be visible

  @smoke @negative @rbac @role:tenant-user
  Scenario: Standard tenant user is redirected away from Studio
    Given I am signed in as a "tenant_user"
    When I open the "/studio" page
    Then I should be redirected away from "/studio"

@journey @studio @mcp @oauth
Feature: Gateway-Hosted MCP Servers and OAuth Apps

  Scenario: Tenant Admin adds, tests, and saves an OAuth app and exposes a hosted MCP server
    Given I am signed in as a "tenant_admin"
    When I navigate to "/studio/oauth"
    And I open the New OAuth App drawer
    Then the OAuth Test Connection button should be disabled until required fields are filled
    When I select OAuth preset "microsoft"
    Then I should see the Microsoft Entra tenant ID helper note
    When I navigate to "/studio/mcp"
    Then the Gateway-Hosted MCP Servers section should be visible
    And the "Create Hosted MCP Server" button should be visible

  Scenario: System Admin can manage hosted MCP servers across tenants
    Given I am signed in as a "system_admin"
    When I navigate to "/studio/mcp"
    Then the Gateway-Hosted MCP Servers section should be visible
    And the "Create Hosted MCP Server" button should be visible

  Scenario: Workflow Designer has read-only visibility on hosted MCP servers
    Given I am signed in as a "workflow_designer"
    When I navigate to "/studio/mcp"
    Then the Gateway-Hosted MCP Servers section should be visible
    And the "Create Hosted MCP Server" button should not be visible

  Scenario: Tenant User cannot create hosted MCP servers
    Given I am signed in as a "tenant_user"
    When I navigate to "/studio/mcp"
    Then the "Create Hosted MCP Server" button should not be visible

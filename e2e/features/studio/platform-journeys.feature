@journey @feature:platform-journeys
Feature: Platform MCP, Webhook, Agent, and Workflow Daily Journeys
  As a Tenant Admin or Tenant User
  I want automated daily regression checks for MCP discovery, webhook triggers,
  and /home agent invocation
  So that breaking contract or auth regressions are caught immediately

  Scenario: Tenant admin verifies MCP tools and resources discovery
    Given I authenticate via API as "tenant_admin"
    When I list MCP tools via POST "/api/mcp"
    Then the MCP JSON-RPC response should succeed with a "tools" array
    When I list MCP resources via POST "/api/mcp"
    Then the MCP JSON-RPC response should succeed with a "resources" array
    When I request MCP connection details via GET "/api/mcp/details"
    Then MCP details should either match tools count or report endpoint not deployed

  @negative @rbac
  Scenario: Unauthenticated MCP and webhook calls are rejected
    When I send an unauthenticated POST to "/api/mcp" with JSON-RPC "tools/list"
    Then the last API status should be 401 or 403
    When I send an unauthenticated POST to "/webhooks/run/daily-check-missing"
    Then the last API status should be 401

  @negative
  Scenario: Authenticated missing webhook returns 404 and invalid RPC returns -32600
    Given I authenticate via API as "tenant_admin"
    When I send an authenticated POST to "/webhooks/run/daily-check-missing"
    Then the last API status should be 404
    When I send an invalid JSON-RPC payload to "/api/mcp"
    Then the MCP JSON-RPC error code should be -32600

  Scenario: Tenant user lists /home agents and missing agent invoke fails closed
    Given I authenticate via API as "tenant_user"
    When I request my workspace agents via GET "/api/studio/me/agents"
    Then the last API status should be 200
    When I invoke missing workspace agent "nonexistent-daily-check" with message "ping"
    Then the last API status should be 404
    When I request workflows list via GET "/workflows"
    Then the last API status should be 200 or 403

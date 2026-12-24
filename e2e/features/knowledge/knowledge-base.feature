@journey @sanity @regression @knowledge @role:tenant-admin @feature:knowledge
Feature: Knowledge Base and Read-Only Resources
  As a Tenant Admin
  I want to navigate to the Resources catalog and search read-only context assets
  So that I can verify knowledge bases and static documents are accessible

  Scenario: Tenant admin opens Studio Resources catalog and filters by search
    Given I am signed in as a "tenant_admin"
    When I open the "/studio/resources" page
    Then I should see the heading "Resources (Read-Only Context)"
    And the resources catalog should load without errors
    When I search resources for "nonexistent-e2e-resource-xyz"
    Then the resources catalog should load without errors

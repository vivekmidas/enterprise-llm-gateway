@journey @regression @workflow-designer @role:workflow-designer @feature:workflow-builder
Feature: Workflow Designer Workspace and Access Control
  As a Workflow Designer
  I want to land in the Studio Control Panel, open the Workflow Builder canvas, and stay isolated from Admin Console settings
  So that I can manage and build workflows safely

  @smoke @sanity
  Scenario: Workflow designer lands on Studio and opens the Workflow Builder canvas
    Given I am signed in as a "workflow_designer"
    Then I should be on a page matching "/studio"
    And I should see the heading "Studio Control Panel"
    When I open the "/workflow-builder" page
    Then the workflow builder canvas should be visible
    And I should see the workflow builder toolbar actions

  @sanity @negative @rbac
  Scenario Outline: Workflow designer is redirected away from Admin Console routes
    Given I am signed in as a "workflow_designer"
    When I open the "<route>" page
    Then I should be redirected away from "/admin"

    Examples:
      | route            |
      | /admin/users     |
      | /admin/customers |
      | /admin/roles     |

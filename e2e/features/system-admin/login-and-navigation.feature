@journey @smoke @system-admin @feature:auth
Feature: System Admin Login, Navigation, and Logout
  As a System Administrator
  I want to sign in, switch between Admin Console and Workflow Designer, and sign out safely
  So that I can operate the platform across all workspaces

  Scenario: System admin signs in and lands on the admin console
    Given I am on the login page
    When I sign in as a "system_admin" using the login form
    Then I should be on a page matching "/admin"

  Scenario: System admin switches from Admin Console to Studio Control Panel and back
    Given I am signed in as a "system_admin"
    When I switch role to "Studio"
    Then I should be on a page matching "/studio"
    And I should see the heading "Studio Control Panel"
    When I switch role to "Admin"
    Then I should be on a page matching "/admin"

  Scenario: System admin logs out and cannot reopen admin routes
    Given I am signed in as a "system_admin"
    When I log out
    Then I should be on a page matching "/login"
    When I open the "/admin/users" page
    Then I should be on a page matching "/login"

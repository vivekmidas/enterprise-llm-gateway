@journey @smoke @sanity @regression @tenant-user @role:tenant-user @rbac @feature:rbac
Feature: Standard Tenant User Access Guard and Session
  As a Standard Tenant User
  I want to sign in safely and be prevented from accessing administrative screens
  So that RBAC boundaries are strictly enforced

  @negative
  Scenario: Standard user cannot access the Admin Console
    Given I am signed in as a "tenant_user"
    When I open the "/admin/users" page
    Then I should be redirected away from "/admin"

  @negative @feature:auth
  Scenario: Invalid login credentials show a clear error message
    Given I am on the login page
    When I sign in with email "user@gateway.com" and password "wrong-password-123"
    Then I should see the login error "Invalid credential or password does not match"
    And I should be on a page matching "/login"

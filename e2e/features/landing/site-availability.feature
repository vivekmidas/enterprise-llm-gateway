@journey @smoke @sanity @regression @role:visitor @feature:landing
Feature: Landing Site Availability
  As a Visitor
  I want to open the public landing site and verify it loads cleanly
  So that I know the application is reachable and primary calls to action work

  Scenario: Visitor opens the landing site and sees hero content and CTAs
    When I open the "/" page
    Then the landing page should be loaded cleanly
    And the link "Start Free" should point to "/signup"
    And the link "View Live Demo" should point to "/admin"

  Scenario: Visitor can navigate from landing site to login page
    When I open the "/" page
    And I follow the link "View Live Demo"
    Then I should be on a page matching "/login"

// Cucumber.js profile configuration for Enterprise LLM Gateway E2E suite.
// Each user profile has its own folder under e2e/features/<profile>/ and dedicated CLI script.

const common = {
  requireModule: ['tsx/cjs'],
  require: ['support/world.ts', 'support/hooks.ts', 'steps/**/*.steps.ts'],
  format: ['progress-bar', 'html:reports/cucumber-report.html'],
  formatOptions: {
    snippetInterface: 'async-await',
  },
};

module.exports = {
  default: {
    ...common,
    paths: ['features/**/*.feature'],
    tags: 'not @wip',
  },
  journeys: {
    ...common,
    paths: ['features/**/*.feature'],
    tags: '@journey and not @wip',
  },
  smoke: {
    ...common,
    paths: ['features/**/*.feature'],
    tags: '@smoke and not @wip',
  },
  sanity: {
    ...common,
    paths: ['features/**/*.feature'],
    tags: '@sanity and not @wip',
  },
  regression: {
    ...common,
    paths: ['features/**/*.feature'],
    tags: '@regression and not @wip',
  },
  'system-admin': {
    ...common,
    paths: ['features/system-admin/**/*.feature'],
    tags: 'not @wip',
  },
  'tenant-admin': {
    ...common,
    paths: ['features/tenant-admin/**/*.feature'],
    tags: 'not @wip',
  },
  'workflow-designer': {
    ...common,
    paths: ['features/workflow-designer/**/*.feature'],
    tags: 'not @wip',
  },
  'tenant-user': {
    ...common,
    paths: ['features/tenant-user/**/*.feature'],
    tags: 'not @wip',
  },
  studio: {
    ...common,
    paths: ['features/studio/**/*.feature'],
    tags: 'not @wip',
  },
  knowledge: {
    ...common,
    paths: ['features/knowledge/**/*.feature'],
    tags: 'not @wip',
  },
};

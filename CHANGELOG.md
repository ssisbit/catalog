# Changelog

Notable changes to this project are documented here.

## [0.1.0] - 2027-01-01

### Added

- Searchable GitHub Pages catalog for ssisbit's public repositories.
- Catalog API v1 endpoints for repository metadata, yearly and monthly contributions, build status, and OpenAPI 3.1.0 in YAML and JSON.
- Repository version lookup that prefers the latest GitHub release tag and falls back to the latest repository tag.
- Monthly, push-triggered, and manually triggered Pages builds, with generated API payload validation before deployment.
- Contribution history with active-day totals and current and longest streaks.

### Privacy

- Catalog inventory is limited to public repositories; private repository metadata is excluded.

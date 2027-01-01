# ssisbit GitHub Catalog

A searchable catalog of public repositories owned by [@ssisbit](https://github.com/ssisbit), published with GitHub Pages.

The Pages workflow rebuilds the site on pushes to `main`, on demand, and monthly. It uses GitHub's public REST API for repository metadata and GraphQL for contribution history. Private repository names and metadata are never included.

## Catalog API v1

| Endpoint | Contents |
| --- | --- |
| `/api/v1/catalog.json` | Public repository metadata, statistics, and generation details |
| `/api/v1/contributions.json` | Yearly/monthly counts, active days, and contribution streaks |
| `/api/v1/status.json` | Build and site metadata compatible with `kreier/status-api` |
| `/api/v1/openapi.yaml` and `/api/v1/openapi.json` | OpenAPI 3.1.0 specification |

The API follows the [Catalog API v1 reference](https://github.com/kreier/catalog). Repository `version` values use the latest GitHub release tag, falling back to the latest repository tag. Status `version` is the newest reachable Git tag at build time.

## Local build

```sh
GITHUB_TOKEN="$(gh auth token)" python3 scripts/build_catalog.py \
  --owner ssisbit \
  --output-dir _site \
  --skip-status-cache \
  --skip-accounts
mkdir -p _site/api/v1
cp index.html _site/
cp api/v1/openapi.yaml api/v1/openapi.json _site/api/v1/
```

The hosted workflow also generates `/api/v1/status.json`, validates all required endpoints, and deploys `_site` to GitHub Pages.

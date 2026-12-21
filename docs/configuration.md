# Configuration reference

wbforms is configured entirely through environment variables (or a `.env` file). The
settings model lives in `src/wbforms/settings.py` (`Settings`, based on
pydantic-settings):

- all variables use the prefix `WBFORMS_`,
- a `.env` file in the **project root** or the current working directory is loaded
  automatically (UTF-8); set the real environment variable `WBFORMS_ENV_FILE` to load a
  different file instead (e.g. `WBFORMS_ENV_FILE=.env.factgrid`),
- unknown variables in the environment/`.env` are ignored,
- settings are read **once** per process (`get_settings()` is cached) — configuration
  changes require a restart (editing `.env` does not trigger the `fastapi dev` reloader),
- the startup log reports which env file(s) were loaded and which Wikibase instance is
  targeted; if none is found the service falls back to the built-in ceur-dev defaults.

A ready-to-edit template is tracked at `.env.example`; copy it to `.env` and fill in the
values. Keep one preset file per deployment target (e.g. a CEUR-dev and a FactGrid
variant) and either copy the one you need over `.env` or select it via
`WBFORMS_ENV_FILE`. **Never commit `.env` files containing real OAuth secrets.**

## Settings

### Wikibase target

All URLs default to the public CEUR-dev instance, so the service runs read-only against
CEUR-dev with zero configuration. Override all six when targeting another Wikibase:

| Variable | Purpose | Default |
|---|---|---|
| `WBFORMS_WIKIBASE_WEBSITE` | Wikibase root URL | `https://ceur-dev.wikibase.cloud/` |
| `WBFORMS_WIKIBASE_SPARQL_ENDPOINT` | SPARQL query endpoint | `.../query/sparql` |
| `WBFORMS_WIKIBASE_ITEM_PREFIX` | Item IRI prefix (`.../entity/`) | `.../entity/` |
| `WBFORMS_WIKIBASE_PROPERTY_PREFIX` | Direct-property IRI prefix | `.../prop/direct/` |
| `WBFORMS_WIKIBASE_MEDIAWIKI_API_URL` | MediaWiki action API; used for login and the entity-search/label proxies | `.../w/api.php` |
| `WBFORMS_WIKIBASE_MEDIAWIKI_REST_URL` | MediaWiki REST API; used for OAuth 2.0 writes | `.../w/rest.php` |

### Schema selection

| Variable | Purpose | Default |
|---|---|---|
| `WBFORMS_SCHEMA_PATH` | Path to the LinkML schema that drives model, endpoint, and form generation (see [schema-authoring.md](schema-authoring.md)) | bundled `src/wbforms/schema/ceur_graph.yaml` |

The schema is read at import time; **switching schemas requires a process restart**.
Bundled alternatives: `ceur_graph.yaml` (CEUR-dev) and `factgrid_besucherbuch.yaml`
(FactGrid). With Docker, mount your schema file into the container (uncomment the
`volumes:` block in `docker-compose.yml`) and point `WBFORMS_SCHEMA_PATH` at the
in-container path.

### OAuth / sessions

| Variable | Purpose | Default |
|---|---|---|
| `WBFORMS_OAUTH_VERSION` | `"2.0"` (wikibase.cloud / MediaWiki REST) or `"1.0a"` (classic MediaWiki, e.g. FactGrid) | `2.0` |
| `WBFORMS_OAUTH_CLIENT_ID` | OAuth consumer ID (2.0: `client_id`; 1.0a: consumer token) | unset — required for OAuth login |
| `WBFORMS_OAUTH_CLIENT_SECRET` | OAuth consumer secret (both versions) | unset — required for OAuth login |
| `WBFORMS_OAUTH_REDIRECT_URI` | Callback URL registered with the consumer, e.g. `http://localhost:8000/oauth/callback` | unset — required for OAuth login |
| `WBFORMS_APP_BASE_URL` | Public base URL of the SPA (used for the post-login redirect) | `http://localhost:8000/` |
| `WBFORMS_SESSION_TTL_MINUTES` | Lifetime of issued session tokens (JWT) | `60` |

### Frontend search autocomplete

| Variable | Purpose | Default |
|---|---|---|
| `WBFORMS_ENTITY_SEARCH_AUTOCOMPLETE` | `true`/`false` — default for whether the entity search input (`ItemSearchInput`) shows the autocomplete suggestion dropdown fed by `/api/entity-search` (target Wikibase). Served to the SPA via `/api/config`; individual instances override it via the component's `autocomplete` prop (the aside search in `EntityEditor` passes `:autocomplete="false"`, since the downstream result lists replace the dropdown there). The downstream search result lists (FactGrid/Wikidata/GND) are independent of this flag. | `true` |

### Local data sources (XLSX)

The SPA's "Lokale Daten" search card searches local XLSX dumps in addition to
the online sources (FactGrid/Wikidata/GND). Any number of files can be
configured; each file becomes a **tab** in the card, and every search runs
across **all** files in parallel (one request to `/api/local-data-search`,
results grouped per source). The tab titles and the source list are served to
the SPA via `/api/config`.

The dumps are **ingested into a SQLite database at startup** (see
`wbforms/localdata.py`); all reads come from the DB, not from the XLSX files.
When an item is created from a local record ("Neu"), the new FactGrid QID is
written back into the DB (`POST /api/local-data/link`), so the record shows
its QID/"Laden" button immediately and across restarts.

| Variable | Purpose | Default |
|---|---|---|
| `WBFORMS_LOCAL_DATA_CONFIG` | Path to the YAML file listing the local XLSX sources | bundled `src/wbforms/resources/data/local_data.yaml` (registers the Besucherbuch dump plus a FooBar dummy copy) |
| `WBFORMS_LOCAL_DATA_DB` | Path to the SQLite database holding the ingested local data and the written-back QID links (`~` is expanded) | `src/wbforms/resources/data/local_data.db` (next to the XLSX dumps and the YAML config) |

The YAML format (the bundled file is a commented example):

```yaml
sources:
  - id: besucherbuch            # unique key, also the tab identifier
    label:                      # tab title: plain string, or localized map
      de: Besucherbuch
      en: Visitor books
    path: Besucherbuch.xlsx     # relative paths resolve against this YAML file
    columns:                    # optional — only override what differs
      label: Label              # main display value          (default: Label)
      id: Dump_ID               # record id                   (default: Dump_ID)
      qid: FactGrid_QID         # FactGrid QID, enables Load  (default: FactGrid_QID)
      gnd: GND                  #                             (default: GND)
      wikidata: Wikidata_QID    #                             (default: Wikidata_QID)
      name_parts:               # label fallback columns      (default: [Vorname, Nachname_straight])
        - Vorname
        - Nachname_straight
      description:              # description line columns    (default: [Lebensdaten, Beruf, Wirkungsort, Datum])
        - Lebensdaten
        - Beruf
      format_dates: true        # yyyy.mm.dd → dd.mm.yyyy for display (default: true)
```

Notes:

- The first worksheet of each file is read; the header row defines the column
  names. Search matches case-insensitively across **all** columns (raw values,
  so both date formats find the same records).
- `columns` is merged over the defaults shown above — a source with the
  Besucherbuch layout needs no `columns` block at all.
- Sources whose XLSX file is missing (or whose entry is invalid) are skipped
  with a log warning, so one bad entry cannot take down the whole search.
- `sources: []` disables the local data search entirely; the card and the
  "Lokale Daten zeigen" button then stay hidden/disabled.
- Each search result carries its `source` id plus `dataset_id` and `row_key`
  (the stable link key: the mapped id column, e.g. `Dump_ID`, with a `#<n>`
  row-number fallback); the draggable info modal shows the source's tab title
  next to the record id.
- Direct edit: the pencil button right of the record id opens a draggable
  modal with one input per column (raw values). Saving patches the row in the
  SQLite DB (`PATCH /api/local-data/row`, authenticated); editing the source's
  qid column sets, changes or clears the FactGrid link. The result list
  refreshes after saving. `GET /api/local-data/row` returns the raw row
  (all columns incl. empty ones, unformatted) for the modal.

Startup sync (YAML ↔ DB, runs in the app lifespan):

- New source in the YAML → full ingest (sha256 of the file is stored).
- File unchanged → nothing to do.
- File changed → re-ingest; existing QID links are preserved via the stable
  `row_key` (rows whose `row_key` no longer exists lose their link, logged).
- Source removed from the YAML → deactivated (`active=0`), not deleted: links
  are kept in case the source reappears; searches only see `active=1`.

Caveats:

- **The DB file is the only persistence of the QID links** — include
  `WBFORMS_LOCAL_DATA_DB` in the backup routine. In the sxrm deployment the
  path is overridden via `.env.factgrid-prod` (`~/wbforms-data/local_data.db`).
- Sources without an id column fall back to row-number `row_key`s, which can
  shift when the file changes — links may then attach to the wrong row. Keep
  an id column in the source mappings.
- Stale links (item deleted in the Wikibase) are kept; there is no automatic
  reconciliation. Linking the same row again overwrites the QID (last write
  wins).
- Single-writer assumption: WAL + `busy_timeout` mitigate concurrent access,
  but the deployment stays single-worker.

### Other environment variables (not `WBFORMS_`-prefixed)

| Variable | Purpose | Default |
|---|---|---|
| `LOG_LEVEL` | Python logging level of the app logger | `DEBUG` |
| `PYTHONUTF8` | Set to `1` on Windows — avoids a cp1252 encoding error in the FastAPI CLI startup banner | unset |

## Authentication setup

wbforms supports three login mechanisms; all of them end in a JWT bearer token that the
generated CRUD endpoints require.

### OAuth 2.0 (default — wikibase.cloud instances)

Register an OAuth 2.0 consumer (confidential client, authorization-code grant) at
`${WBFORMS_WIKIBASE_WEBSITE}wiki/Special:OAuthConsumerRegistration/propose`, with the
callback URL set to your `WBFORMS_OAUTH_REDIRECT_URI`. Put the resulting client id and
secret into `WBFORMS_OAUTH_CLIENT_ID` / `WBFORMS_OAUTH_CLIENT_SECRET`.

### OAuth 1.0a (classic MediaWiki, e.g. FactGrid)

Set `WBFORMS_OAUTH_VERSION=1.0a` and register a 1.0a consumer at
`${WBFORMS_WIKIBASE_WEBSITE}wiki/Special:OAuthConsumerRegistration/propose/oauth1a` with
the same callback URL. Use the consumer token/secret as
`WBFORMS_OAUTH_CLIENT_ID` / `WBFORMS_OAUTH_CLIENT_SECRET`.

In both cases the SPA's login button redirects to the wiki, and after consent the user
returns to the SPA with a session token in the URL fragment.

### Bot password (non-interactive clients)

`POST /token` with username/password form fields (a MediaWiki bot password works)
returns a bearer token directly — useful for scripts and API clients that cannot do the
OAuth dance.

### Operational caveats

- The JWT signing key is generated randomly **per process** (`api/auth.py`): all issued
  tokens become invalid on restart, and tokens are not portable across multiple worker
  processes.
- Sessions live in an in-process dict — run a single worker, or put sticky sessions in
  front if you scale out.

## Deployment

```shell
docker compose up      # serves on port 9005
```

Copy `.env.example` to `.env` first and fill in the OAuth credentials plus any Wikibase
URL overrides; `docker-compose.yml` passes the `.env` file to the container. For local
development instead:

```shell
PYTHONUTF8=1 uv run fastapi dev src/wbforms/main.py    # serves on port 8000
```

### Updating a running deployment

`git pull` + `docker compose restart` only reloads the bind-mounted source code
(`./src/wbforms`); installed packages come from the image and stay as they were at
build time. Whenever a change adds or updates a dependency (e.g. `gnd2wikibase`,
pinned as a `git+https` dependency in `pyproject.toml`), the image must be rebuilt
once:

```shell
git pull
docker compose up -d --build
```

Building the image requires `git` (already installed in the Dockerfile) and network
access to gitlab.com, because pip resolves the `gnd2wikibase @ git+https://…` direct
reference at build time. At runtime the package is already installed in the image; the
service then only needs outbound HTTPS to lobid.org (GND search/import) and to the
configured Wikibase. After the one-time rebuild, plain pull + restart is sufficient
again until the next dependency change.

If wbforms runs from a host venv behind systemd instead of Docker, the equivalent
update step after `git pull` is `.venv/bin/pip install .` (or `uv sync --locked`),
then `systemctl restart <service>` — same rule: packages are only installed by an
explicit install step, never by a restart.

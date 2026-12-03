# Aquarius Governance

Backend API for the Aquarius DAO on the Stellar network. It manages the full
governance-proposal lifecycle — creation, discussion, weekly voting-slot booking,
on-chain voting via Stellar claimable balances, result tallying with a quorum
check, and (for asset proposals) execution of the outcome through a Soroban
on-chain asset registry.

Live: <https://gov.aqua.network/>

## Place in the Aquarius system

- **Serves** the Aquarius web frontend with proposal, vote, asset-token and
  voting-queue data.
- **Reads** on-chain state and vote claimable balances from **Stellar Horizon**
  and executes asset-registry changes through **Soroban RPC**.
- **Pulls** circulating-supply figures from `cmc.aqua.network` (AQUA) and
  `ice-distributor.aqua.network` (ICE) to compute quorum.

Proposals are voted on-chain: voters send AQUA / `governICE` / `gdICE` as
claimable balances to per-proposal accounts; the service indexes and tallies them.

## Tech stack

Python 3.10 · Django 3.2 · Django REST Framework · Celery (RabbitMQ) · PostgreSQL · Stellar SDK (Horizon + Soroban) · django-quill-editor · Sentry.

## Getting started

Requires Python 3.10, PostgreSQL, and [`pipenv`](https://pipenv.pypa.io/).
RabbitMQ is only needed if you run Celery workers (in dev, tasks run eagerly).

```bash
# 1. Install dependencies (incl. dev tools)
pipenv sync --dev

# 2. Create a local .env (see Configuration). At minimum:
echo 'DATABASE_URL=postgres://postgres:postgres@localhost/aqua_governance' > .env

# 3. Apply migrations
pipenv run python manage.py migrate --noinput

# 4. Run the dev server (settings default to config.settings.dev)
pipenv run python manage.py runserver 0.0.0.0:8000
```

Admin and API are then served on port 8000 (`/open/cms/` for the admin).

## Operational health monitoring

Public `GET /api/health/` (also `HEAD`) reports records that require manual
review. Configure an external monitor to require HTTP **200** and alert on
non-200 responses:

- **200**: `{"status": "ok", "requires_review": {"proposals": 0, "asset_tokens": 0}}`.
- **503**: `{"status": "requires_review", "requires_review": {"proposals": 1, "asset_tokens": 0}}`
  when any proposal execution or asset-token synchronization has
  `REQUIRES_REVIEW` status. The separate counts include hidden and draft
  proposals and tokens without proposals; no record details are exposed.
- **503**: `{"status": "unavailable"}` if the database cannot be queried.

Responses use `Cache-Control: no-store`. The endpoint only reads the database;
it does not contact Horizon or Soroban RPC, enqueue work, or repair records.
Other execution and synchronization states do not trigger this review signal.
Use it as an operational alert, **not a liveness/readiness probe**: review work
does not mean the process should be restarted or removed from traffic. Polling
does not itself send notifications; the external monitor must handle alerts.

## Commands

| Command | What it does |
|---|---|
| `pipenv sync --dev` | Install locked runtime + dev dependencies |
| `pipenv run python manage.py migrate --noinput` | Apply database migrations |
| `pipenv run python manage.py runserver 0.0.0.0:8000` | Run the development server |
| `pipenv run python manage.py test` | Run the Django test suite (`aqua_governance/governance/tests/`) |
| `pipenv run celery -A aqua_governance.taskapp worker -l info` | Run the Celery worker |
| `pipenv run celery -A aqua_governance.taskapp beat -l info` | Run the Celery beat scheduler |
| `pipenv run flake8` | Lint (config in `.flake8`, max line length 120) |
| `pipenv run isort .` | Sort imports (config in `.isort.cfg`) |
| `pipenv run black .` | Format code |

## Configuration

Settings live in `config/settings/` (`base.py` + `dev.py` / `prod.py`). Runtime
config comes from environment variables (loaded from `.env`, which is
git-ignored — **never commit secrets**). `manage.py` defaults to
`config.settings.dev`; production sets `DJANGO_SETTINGS_MODULE=config.settings.prod`.

Common variables:

| Variable | Meaning |
|---|---|
| `DATABASE_URL` | PostgreSQL connection string |
| `HORIZON_URL` | Stellar Horizon endpoint (dev defaults to testnet; prod to `horizon.stellar.org`) |
| `NETWORK_PASSPHRASE` | Stellar network passphrase (public vs testnet) |
| `SOROBAN_RPC_URL` | Soroban RPC endpoint for asset-registry execution |
| `ONCHAIN_ASSET_REGISTRY_CONTRACT_ID` | Soroban asset-registry contract id |
| `ONCHAIN_ASSET_REGISTRY_MANAGER_SECRET` | **Secret** signing key for on-chain execution — set via env only |
| `CELERY_BROKER_URL` | RabbitMQ broker URL (dev defaults to local) |
| `SECRET_KEY` | Django secret key (required in prod) |
| `ALLOWED_HOSTS`, `ADMINS`, `SENTRY_DSN`, `SENTRY_ENVIRONMENT` | Standard prod deployment settings |

Governance parameters (with defaults) include `PROPOSAL_CREATE_OR_UPDATE_COST`
(100,000 AQUA), `PROPOSAL_SUBMIT_COST` (900,000 AQUA), `DISCUSSION_TIME_DAYS` (7),
`EXPIRED_TIME_DAYS` (30) and the default 20% quorum (`percent_for_quorum`).
The AQUA / `governICE` / `gdICE` asset codes and issuers have public mainnet
defaults in `config/settings/base.py`.

## Structure

```
config/
  settings/           # base.py (constants) + dev.py / prod.py overrides
  urls.py             # /api/ → governance urls; /open/cms/ → admin
aqua_governance/
  governance/         # Core app: proposals, votes, history, assets
    models.py         # Proposal, LogVote, HistoryProposal, AssetToken, ProposalQueueSlot
    views.py          # Proposal/AssetProposal/ProposalQueue/LogVote/AssetToken viewsets
    serializers*.py   # v1 (legacy) + v2 serializers
    tasks.py, task_logic/   # Celery tasks (vote indexing, status updates, expiry)
    parser.py         # Claimable-balance → LogVote parsing, vote-key generation
    onchain_hooks/, onchain_actions.py  # Soroban asset-registry execution
    proposal_queue*.py      # Weekly voting-slot booking
    receivers.py      # post_save signal → ETA-scheduled status task
    tests/            # Django TestCase suite
  taskapp/            # Celery app + beat schedule
  utils/              # Stellar/Horizon helpers, payment verification
```

## Pointers

- [`AGENTS.md`](./AGENTS.md) — operating manual and conventions for contributors
  and AI agents (architecture, lifecycle, tasks, models, gotchas). `CLAUDE.md`
  points to the same file.
- Deeper design notes live in the team's internal knowledge base (ask the
  Aquarius team for access).
- Discussion: Aquarius Discord `#governance-voting` — <https://discord.gg/sgzFscHp4C>.

## DAO governance

Apply the Django migrations first. Set `SOROBAN_RPC_URL`, `NETWORK_PASSPHRASE`,
`DAO_CONTRACT_ID` and the inclusive `DAO_DEPLOYMENT_LEDGER` to start the
listener. It reads completed operations and storage from each ledger's
`LedgerCloseMeta`. Its PostgreSQL cursor advances atomically with the proposal,
tally and ballot changes. The default batch size is 16 ledgers per five-second
tick. The health endpoint returns HTTP 503 when indexing is stale for five
minutes or the observed lag exceeds `DAO_MAX_LAG_LEDGERS` (default 60).

Point `DAO_ARCHIVE_RPC_URL` at a full-history Stellar RPC for the same network
to recover ledgers outside the live RPC window. An operator can also download
the contiguous Stellar ledger metadata batches for the gap from the network's
public ledger archive, decompress them to raw `LedgerCloseMetaBatch` XDR and
run `python manage.py sync_dao_governance --archive-file ledgers.xdr` for each
batch in order. Gzip-wrapped XDR is accepted directly. The command checks
header hashes, continuity and the next required sequence and resumes at its
committed cursor after interruption. Run `python manage.py sync_dao_governance`
to apply the next live batch. Retain the Classic database and content preimages
when restoring a service, so public IDs and proposal text survive recovery.

Set `DAO_RELEASE_WEEK` to the release Monday in UTC (`YYYY-MM-DD`) to close it
in the booking API. Finish active Classic votes and run
`python manage.py export_dao_proposals --stage binding > governance-import.json` before the
operator import. Each record contains `legacy_id`, `creator`, `proposal_type`,
`content_hash`, `content_version`, `actions` and `voting_starts`. A null
start means an open discussion. The content hash is the lowercase hexadecimal
SHA-256 of the canonical governance CREATE payload for the current author,
type, title and HTML. The proposal ID and booking start travel independently.

After the listener has caught up and the import is reconciled, switch
`DAO_VOTING_ENABLED` on. The existing proposal and asset-create routes accept
title, HTML text, creator and proposal type. Asset creation also accepts the
asset contract address or Classic code and issuer. The update and submit
routes return DAO invocation arguments. The owner's wallet submits the call
and pays its configured deposit. The backend displays content only when it
matches the on-chain hash. Existing Classic proposal detail and vote history
remain available. DAO proposals include a `dao` object with the on-chain
proposal ID (`contract_id`), hash, version, actions, status, outcome, frozen
quorum in basis points, epoch supply and used added supply.
`GET /api/proposal/{id}/ballots/` lists the latest split ballot per voter and
accepts a `voter` address filter. The existing `/api/votes-for-proposal/` route
returns the same ballots for a DAO proposal selected by `proposal_id`. Its five amounts are decimal strings in raw
contract units. The outer proposal and queue timestamps keep the historical
inclusive end-of-week format.

Supply the dedicated network fee-payer seed in `DAO_KEEPER_SECRET` to run
permissionless DAO finalization and execution. Keep the existing asset-registry
manager key as an operator fallback. The DAO job persists one signed,
time-bounded transaction before submission and polls it across restarts. The
Classic registry execution job is disabled at cutover.

During the DAO shadow period, imported Classic discussions retain their original
booking, editing and result paths. At binding, run `export_dao_proposals --stage binding` for prepaid slots only.
Close Classic edits, new proposals and new bookings before running
`export_dao_proposals --stage cutover`. Import its new prepaid slots first,
then the remaining open discussions with their final paid content. A newly paid Classic slot is exported with the same legacy ID and voting
term for `import_legacy_booking`. A changed content hash or version blocks
export and is reported by the health endpoint. Reconcile the commitment through
the creator-authorized contract update before switching. The operator import
cannot overwrite the creator's content. Wait for healthy indexed coverage,
zero outstanding imports and `import_ready` before enabling DAO writes. Run
`sync_dao_governance` at cutover to publish staged contract fields on the
existing proposal rows.

Apply migrations and run the continuous DAO listener from the actual instance
creation ledger. An existing cursor fills missing history from the same
verified deployment using the configured archive source or archive replay.
The local `/api/dao-vote-snapshot/?at=<unix>` response binds the last close
at or before the timestamp to a network, contract, proposal and content digest.
Voting terms include their start and exclude their end. Uncovered timestamps
return 503. Each page carries the same digest of the complete result.

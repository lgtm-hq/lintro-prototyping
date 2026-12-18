# lintro_service: prototype always-on Lintro service

This is a throwaway-quality prototype of the smallest end-to-end loop in the design
brief, issue #4. It is not a product, and nothing here is committed to land in
py-lintro.

The loop:

1. **Poll.** Every `LINTRO_SERVICE_POLL_SECONDS`, the service sends one conditional
   `GET /repos/{repo}/pulls?state=open` per watched repository over outbound HTTPS. An
   unchanged list answers `304 Not Modified`. The polling container listens on nothing.
2. **Decide.** It skips drafts. A fork head gets a `skipped_fork` row and is not
   reviewed. A head that already has a row is not run again, with one exception: a
   failure that provably spent nothing (lintro's structured error with no completed
   chunk and zero cost, such as `auth_failed`, or a checkout that failed before lintro
   started) is retried after 5, then 10 minutes, and given up after 3 attempts
   (`LINTRO_SERVICE_RETRY_MAX`, `LINTRO_SERVICE_RETRY_BASE_SECONDS`). A timeout or a
   crash that may have spent money is never retried. While a retry is pending, that
   repo's listing is fetched unconditionally so a `304` cannot hide the head.
3. **Budget.** Before each review it sums this month's spend from every watched
   repository's store. When the monthly cap is reached it writes a `skipped_budget` row
   and does not start lintro. When the cap is not reached it passes
   `--max-cost-usd min(per-run cap, remaining)` to lintro, which enforces it on every
   cost basis. A `running` row that reserves that ceiling is written before lintro
   starts and replaced by the real record afterwards. If the process dies mid-review,
   the reservation still counts against the cap and the head is not billed twice. A
   failed run is charged the larger of its envelope cost and lintro's state spend delta.
4. **Review.** It runs the unchanged CLI from a base-branch checkout of the repository
   (`lintro review --pr N --repo R --expect-head-sha SHA --depth 1 --output json` plus
   `--max-cost-usd X`). It adds `--post` only when `LINTRO_SERVICE_POST=true`. Dry-run
   is the default.
5. **Record.** It writes one row per decision into **one SQLite file per repository**,
   `<data>/repos/<owner>__<name>.sqlite`. A row holds the repo, PR, head SHA,
   timestamps, provider, model, transport, cost and cost basis, prompt and completion
   tokens, the verdict, the findings, the full JSON envelope and the exit code. Lintro's
   own `ReviewState` for the PR is kept in the same file, so the next push resumes
   coverage.

## Start it (one command)

```bash
cp docker/service/.env.example docker/service/.env   # edit LINTRO_SERVICE_REPOS
mkdir -p docker/service/secrets
printf %s "$GITHUB_TOKEN"      > docker/service/secrets/github_token
printf %s "$ANTHROPIC_API_KEY" > docker/service/secrets/anthropic_api_key
docker compose -f docker/service/compose.yaml up -d --build
```

Status page (read-only, localhost only): <http://127.0.0.1:8787/>, or
<http://127.0.0.1:8787/report.json> for the same data as JSON. It lists month-to-date
spend against the cap, and for each repository every PR head reviewed: verdict, P1, P2
and P3 counts, cost, tokens, model, the findings, and the reason for each skipped or
failed run. In a terminal:
`docker compose -f docker/service/compose.yaml exec service python -m lintro_service status`
(add `--format json` or `--format html`).

Logs: `docker compose -f docker/service/compose.yaml logs -f service`. Stop:
`docker compose -f docker/service/compose.yaml stop`. Start again:
`docker compose -f docker/service/compose.yaml start`. Data lives in the
`lintro-service_lintro-service-data` volume and survives both. `down -v` deletes it.

Without Docker, from the repository root:
`GITHUB_TOKEN=... LINTRO_SERVICE_REPOS=owner/name uv run python -m lintro_service run`.
The `poll-once` command runs a single polling pass instead.

## What it needs

| Variable                                                                       | Purpose                                                                        | Default              |
| ------------------------------------------------------------------------------ | ------------------------------------------------------------------------------ | -------------------- |
| `LINTRO_SERVICE_REPOS`                                                         | `owner/name` list, comma- or space-separated                                   | required             |
| `GITHUB_TOKEN` / `GITHUB_TOKEN_FILE`                                           | Polling, `gh` (diff, PR metadata) and `git fetch`. Read-only works for dry-run | required             |
| `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `CLAUDE_CODE_OAUTH_TOKEN` (or `*_FILE`) | Provider credential for the review, passed only to the review process          | none                 |
| `LINTRO_SERVICE_DATA_DIR`                                                      | Stores, checkouts, scratch                                                     | `/data` in the image |
| `LINTRO_SERVICE_MONTHLY_CAP_USD`                                               | Hard monthly cap across all repos (UTC calendar month)                         | `5`                  |
| `LINTRO_SERVICE_PER_RUN_CAP_USD`                                               | Most one review may spend                                                      | `1`                  |
| `LINTRO_SERVICE_POST`                                                          | `true` adds `--post` and passes `GITHUB_TOKEN` (needs write scope)             | `false`              |
| `LINTRO_SERVICE_PROVIDER` / `_TRANSPORT` / `_MODEL`                            | Overlays for `lintro review --provider/--transport/--model`                    | repo config          |
| `LINTRO_SERVICE_POLL_SECONDS`                                                  | Delay between polling passes                                                   | `60`                 |
| `LINTRO_SERVICE_RETRY_MAX` / `_RETRY_BASE_SECONDS`                             | Free-failure retry limit and first delay (doubles)                             | `3` / `300`          |
| `LINTRO_SERVICE_STATUS_PORT`                                                   | Host port for the status page, bound to 127.0.0.1                              | `8787`               |
| `LINTRO_SERVICE_INCLUDE_DRAFTS`                                                | Review draft PRs too                                                           | `false`              |

The `*_FILE` variants follow the Docker secrets convention. In compose they point at
`docker/service/secrets/<name>`, which is git-ignored and mounted read-only. No
credential is baked into the image. The review subprocess gets a fresh environment built
from `PATH`, `HOME`, the locale, the provider secrets and `GH_TOKEN`; nothing else from
the service's environment is passed in. Git authenticates through a credential helper
that reads `GH_TOKEN` from the environment, so the token is never written into a remote
URL or onto disk.

The default image runs the `api` transport. To use the Claude Code CLI with
`CLAUDE_CODE_OAUTH_TOKEN`, set `WITH_CLAUDE_CLI=true` and `LINTRO_SERVICE_TRANSPORT=cli`
in `.env`.

## Backup and restore

```bash
python -m lintro_service export --repo owner/name --out alpha.sqlite
python -m lintro_service import --file alpha.sqlite --data-dir /new/data [--repo owner/name]
```

An export is a consistent snapshot written with SQLite's online backup API, so it is
safe to take while the service runs. An import checks `integrity_check`, the schema
version and the repository recorded in the file. It refuses to overwrite a store that
already exists, and with `--repo` it refuses an archive that belongs to another
repository. `tests/unit/service/test_service_store_archive.py` proves the round trip.

## Layout

| File          | Role                                                                        |
| ------------- | --------------------------------------------------------------------------- |
| `config.py`   | Environment and `*_FILE` secrets                                            |
| `github.py`   | `urllib` poller with ETag and rate-limit headers                            |
| `store.py`    | Per-repo SQLite: `meta`, `runs`, `review_state`, `poll_cursor`              |
| `budget.py`   | Monthly cap summed over the repo stores                                     |
| `runner.py`   | Checkout, lintro ledger restore, `lintro review` subprocess, envelope parse |
| `service.py`  | The loop                                                                    |
| `archive.py`  | Export and import                                                           |
| `retry.py`    | Which failures are free, and the backoff for them                           |
| `report.py`   | Read-only report: text, JSON, and the HTML status page                      |
| `__main__.py` | `run`, `poll-once`, `status`, `serve`, `export`, `import`                   |

## Known gaps (prototype)

- Reviews run one at a time, so a long review delays polling of the other repos.
- A billable failure, or a head that used up its free retries, stays done. Re-running it
  means deleting its rows.
- The cap is checked before each run. One run can still overshoot by up to its own
  per-run ceiling, because lintro stops at a chunk boundary.
- Cost is lintro's estimate (`cost_basis` says which kind), not a provider invoice.
- There is no real dashboard (the status page is a plain window onto the data), no
  webhook intake and no code map yet.

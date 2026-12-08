# Wicketly Cricket API

Flask API for cricket match data collected centrally from Cricbuzz and shared
through PostgreSQL. API requests read stored data; only the separate collector
process contacts Cricbuzz.

## Architecture

- The API serves match lists, live scorecards, commentary, and legacy score
  formats from PostgreSQL.
- A single collector process periodically fetches Cricbuzz data and writes
  match metadata, live snapshots, scorecards, commentary deliveries, and
  collector status to PostgreSQL.
- A PostgreSQL advisory lock prevents multiple collector processes from
  collecting the same data at once.
- Match records are retained as history. The current match listing is stored
  separately so old matches do not appear in `/live-matches`.

Live matches refresh on each collector cycle (`COLLECTOR_INTERVAL`, default 20
seconds; minimum 10). Upcoming metadata refreshes less frequently
(`UPCOMING_REFRESH_INTERVAL`, default 3600 seconds), and unclassified matches
are checked every `UNKNOWN_REFRESH_INTERVAL` (default 60 seconds). Completed
scorecards are archived once successfully. `COLLECTOR_WORKERS` controls
concurrent collection (default 3; maximum 5). Free hosting and database plans
may sleep, impose limits, or change pricing; continuous availability and
real-time updates are not guaranteed.

The central collector also performs bounded retention cleanup once per
`CLEANUP_INTERVAL` (default 3600 seconds; minimum 3600), using batches of
`CLEANUP_BATCH_SIZE` rows (default and maximum 1000). It expires live/miniscore
snapshots older than seven days while preserving the newest snapshot of each
type per match. Commentary is removed only after a confirmed completion is
older than three days. Completed scorecards and match metadata are retained.

## Configuration

Set `DATABASE_URL` to a PostgreSQL connection URL for both the API and collector.
The collector creates the application tables on startup. The API reports a
`503 DATABASE_UNAVAILABLE` response if PostgreSQL cannot be reached.

Optional settings:

| Variable | Default | Description |
|----------|---------|-------------|
| `PORT` | `8000` | HTTP port |
| `COLLECTOR_INTERVAL` | `20` | Seconds between collection cycles |
| `COLLECTOR_WORKERS` | `3` | Concurrent match workers, capped at 5 |
| `UPCOMING_REFRESH_INTERVAL` | `3600` | Seconds between upcoming-match metadata refreshes |
| `UNKNOWN_REFRESH_INTERVAL` | `60` | Seconds between unclassified-match checks |
| `BACKFILL_MAX_MATCHES` | `50` | Maximum matches fetched by one backfill invocation, capped at 500 |
| `BACKFILL_DELAY` | `2` | Minimum seconds between historical requests |
| `CLEANUP_INTERVAL` | `3600` | Minimum seconds between cleanup attempts, bounded below at 3600 |
| `CLEANUP_BATCH_SIZE` | `1000` | Rows per cleanup category per run, capped at 1000 |

Use the PostgreSQL free tier and hosting free tiers available to you. Free-tier
limits and availability vary by provider and can change.

## API endpoints

| Endpoint | Method | Description |
|----------|--------|-------------|
| `/` | GET | API information |
| `/health` | GET | Process health |
| `/collector-health` | GET | Database connectivity, collection counts, and data freshness |
| `/live-matches` | GET | Latest centrally collected match listing |
| `/matches/{id}/live` | GET | Latest stored live score and innings scorecards |
| `/matches/{id}/score` | GET | Alias for the stored live score |
| `/matches/{id}/commentary` | GET | Stored ball-by-ball commentary and latest miniscore |
| `/score?id={id}` | GET | Legacy score response |
| `/score/live?id={id}` | GET | Legacy structured live-score response |

Successful modern endpoints retain the `success`, `code`, and `data` response
envelope. The legacy endpoints retain their existing response formats.

## Run locally

Install dependencies and set `DATABASE_URL`, then run the API and collector as
separate processes:

```bash
pip install -r requirements.txt
export DATABASE_URL='postgresql://user:password@host:5432/database'
gunicorn --bind 0.0.0.0:${PORT:-8000} wsgi:app
```

In another process:

```bash
python -m app.collector
```

Historical backfill is explicit and bounded; it resumes by selecting completed
matches whose final scorecards have not been archived:

```bash
python -m app.collector --backfill --limit 25
```

The requested limit is capped by `BACKFILL_MAX_MATCHES`. Backfill does not run
when the normal collector starts, and it exits if another collector owns the
PostgreSQL advisory lock.

## Docker Compose

Set `DATABASE_URL` in the shell or in an untracked `.env` file, then run:

```bash
docker compose up --build
```

Compose runs the API and collector as separate services against that shared
PostgreSQL database. The database is external; no paid or self-hosted database
service is started by Compose.

`/health` retains its existing uptime/version fields and reports database
connectivity. `/collector-health` reports the last successful cycle, collection
counts, cycle duration, and calculated data freshness.

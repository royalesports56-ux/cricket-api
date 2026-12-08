"""PostgreSQL connection and safe schema initialization."""

import os
import json
import math
from datetime import datetime, timedelta, timezone

SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS matches (
        match_id BIGINT PRIMARY KEY,
        title TEXT,
        status TEXT,
        start_time TEXT,
        match_data JSONB NOT NULL DEFAULT '{}'::jsonb,
        completed_at TIMESTAMPTZ,
        first_seen_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    ALTER TABLE matches
    ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_matches_completed_at
    ON matches (status, completed_at, match_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS match_snapshots (
        snapshot_id BIGSERIAL PRIMARY KEY,
        match_id BIGINT NOT NULL REFERENCES matches(match_id)
            ON DELETE CASCADE,
        snapshot_type TEXT NOT NULL,
        payload JSONB NOT NULL,
        captured_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_match_snapshots_latest
    ON match_snapshots (match_id, snapshot_type, captured_at DESC)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_match_snapshots_retention
    ON match_snapshots (snapshot_type, captured_at, match_id, snapshot_id)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_matches_status_updated
    ON matches (status, updated_at DESC, match_id)
    """,
    """
    CREATE TABLE IF NOT EXISTS commentary_deliveries (
        match_id BIGINT NOT NULL REFERENCES matches(match_id)
            ON DELETE CASCADE,
        delivery_id TEXT NOT NULL,
        innings_id TEXT,
        ball TEXT,
        payload JSONB NOT NULL,
        occurred_at TIMESTAMPTZ,
        stored_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        PRIMARY KEY (match_id, delivery_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_commentary_deliveries_latest
    ON commentary_deliveries (match_id, stored_at DESC)
    """,
    """
    CREATE TABLE IF NOT EXISTS collector_state (
        state_key TEXT PRIMARY KEY,
        state_value JSONB NOT NULL DEFAULT '{}'::jsonb,
        updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
    )
    """,
    """
    UPDATE matches AS m
    SET completed_at = to_timestamp(
        (state.state_value->>'final_scorecard_completed_at')::double precision
    )
    FROM collector_state AS state
    WHERE state.state_key = 'match:' || m.match_id::text
      AND m.status = 'Completed'
      AND m.completed_at IS NULL
      AND state.state_value->>'final_scorecard_completed' = 'true'
      AND state.state_value->>'final_scorecard_completed_at'
          ~ '^[0-9]{9,10}([.][0-9]{1,6})?$'
    """
)

def get_database_url():
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError("DATABASE_URL is not configured")
    return url

def get_connection():
    import psycopg

    return psycopg.connect(
        get_database_url(),
        connect_timeout=5,
        application_name="wicketly-cricket-api"
    )

def initialize_database():
    with get_connection() as connection:
        with connection.cursor() as cursor:
            for statement in SCHEMA_STATEMENTS:
                cursor.execute(statement)


def _json_dumps(value):
    """Serialize strict JSON accepted by PostgreSQL JSONB."""
    return json.dumps(value, allow_nan=False)


def _occurred_at(timestamp):
    if isinstance(timestamp, bool):
        return None
    try:
        value = float(timestamp)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(value):
        return None
    if value > 100_000_000_000:
        value /= 1000
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None


def save_match(match, confirm_completed=False):
    """Insert or update match data and set first confirmed completion once."""
    match_id = match.get("id")
    if match_id is None:
        match_id = match.get("match_id")
    if match_id is None:
        raise ValueError("Match is missing its ID")

    match_data = dict(match)

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO matches (
                    match_id, title, status, start_time, match_data, completed_at
                )
                VALUES (
                    %s, %s, %s, %s, %s::jsonb,
                    CASE WHEN %s AND %s = 'Completed' THEN NOW() END
                )
                ON CONFLICT (match_id) DO UPDATE SET
                    title = COALESCE(EXCLUDED.title, matches.title),
                    status = COALESCE(EXCLUDED.status, matches.status),
                    start_time = COALESCE(EXCLUDED.start_time, matches.start_time),
                    match_data = matches.match_data || EXCLUDED.match_data,
                    completed_at = COALESCE(
                        matches.completed_at,
                        CASE
                            WHEN %s AND EXCLUDED.status = 'Completed'
                            THEN NOW()
                        END
                    ),
                    updated_at = NOW()
                """,
                (
                    int(match_id),
                    match.get("title"),
                    match.get("status"),
                    str(match.get("start_time"))
                    if match.get("start_time") is not None else None,
                    _json_dumps(match_data),
                    confirm_completed,
                    match.get("status"),
                    confirm_completed,
                )
            )


def get_matches(match_ids=None, limit=100, offset=0, status=None):
    """Read stored match records, optionally limited to a given ID sequence."""
    safe_limit = max(1, min(int(limit), 500))
    safe_offset = min(10_000, max(0, int(offset)))
    columns = (
        "match_id, title, status, start_time, match_data, "
        "first_seen_at, updated_at"
    )
    with get_connection() as connection:
        with connection.cursor() as cursor:
            if match_ids is None:
                query = f"""
                    SELECT {columns}
                    FROM matches
                    {"WHERE status = %s" if status is not None else ""}
                    ORDER BY updated_at DESC, match_id DESC
                    LIMIT %s OFFSET %s
                """
                params = (
                    (status, safe_limit, safe_offset)
                    if status is not None
                    else (safe_limit, safe_offset)
                )
                cursor.execute(query, params)
            else:
                ids = [int(match_id) for match_id in match_ids]
                if not ids:
                    return []
                cursor.execute(
                    f"""
                    SELECT {columns}
                    FROM matches
                    WHERE match_id = ANY(%s)
                    ORDER BY updated_at DESC, match_id DESC
                    LIMIT %s OFFSET %s
                    """,
                    (ids, safe_limit, safe_offset)
                )
            rows = cursor.fetchall()

    column_names = (
        "match_id", "title", "status", "start_time", "match_data",
        "first_seen_at", "updated_at"
    )
    return [dict(zip(column_names, row)) for row in rows]


def get_current_matches(limit=100, offset=0):
    """Read only the match IDs in the latest successfully fetched listing."""
    match_ids = get_collector_state("current_matches")
    if not isinstance(match_ids, list):
        return []
    safe_limit = max(1, min(int(limit), 500))
    safe_offset = min(10_000, max(0, int(offset)))
    selected_ids = match_ids[safe_offset:safe_offset + safe_limit]
    if not selected_ids:
        return []
    return get_matches(selected_ids, limit=safe_limit)


def get_backfill_candidates(limit):
    """Return bounded completed matches without an archived final scorecard."""
    safe_limit = max(1, min(int(limit), 500))
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    match_id, title, status, start_time, match_data,
                    first_seen_at, updated_at
                FROM matches AS m
                WHERE m.status = 'Completed'
                  AND NOT EXISTS (
                      SELECT 1
                      FROM collector_state AS cs
                      WHERE cs.state_key = 'match:' || m.match_id::text
                        AND cs.state_value->>'final_scorecard_completed'
                            = 'true'
                  )
                ORDER BY m.updated_at, m.match_id
                LIMIT %s
                """,
                (safe_limit,)
            )
            rows = cursor.fetchall()

    column_names = (
        "match_id", "title", "status", "start_time", "match_data",
        "first_seen_at", "updated_at"
    )
    return [dict(zip(column_names, row)) for row in rows]


def get_match(match_id):
    """Read one stored match record."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT
                    match_id, title, status, start_time, match_data,
                    first_seen_at, updated_at
                FROM matches
                WHERE match_id = %s
                """,
                (int(match_id),)
            )
            row = cursor.fetchone()

    if row is None:
        return None
    return dict(zip(
        (
            "match_id", "title", "status", "start_time", "match_data",
            "first_seen_at", "updated_at"
        ),
        row
    ))


def save_match_snapshot(match_id, snapshot_type, payload):
    """Store a changed snapshot, serializing concurrent writes by snapshot key."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s), hashtext(%s))",
                (str(int(match_id)), str(snapshot_type))
            )
            cursor.execute(
                """
                SELECT payload = %s::jsonb
                FROM match_snapshots
                WHERE match_id = %s AND snapshot_type = %s
                ORDER BY captured_at DESC, snapshot_id DESC
                LIMIT 1
                """,
                (_json_dumps(payload), int(match_id), snapshot_type)
            )
            latest = cursor.fetchone()
            if latest and latest[0]:
                return None

            cursor.execute(
                """
                INSERT INTO match_snapshots (
                    match_id, snapshot_type, payload
                )
                VALUES (%s, %s, %s::jsonb)
                RETURNING snapshot_id
                """,
                (int(match_id), snapshot_type, _json_dumps(payload))
            )
            result = cursor.fetchone()
            return result[0] if result else None


def save_commentary(match_id, commentary):
    """Store unique ball deliveries and return the number newly inserted."""

    items = commentary if isinstance(commentary, list) else []
    saved_count = 0

    with get_connection() as connection:
        with connection.cursor() as cursor:
            for item in items:
                if not isinstance(item, dict):
                    continue
                if item.get("type") != "ball":
                    continue

                delivery_id = item.get("delivery_id")
                if not delivery_id:
                    continue

                cursor.execute(
                    """
                    INSERT INTO commentary_deliveries (
                        match_id, delivery_id, innings_id, ball, payload,
                        occurred_at
                    )
                    VALUES (%s, %s, %s, %s, %s::jsonb, %s)
                    ON CONFLICT (match_id, delivery_id) DO NOTHING
                    RETURNING delivery_id
                    """,
                    (
                        int(match_id),
                        str(delivery_id),
                        str(item.get("innings_id"))
                        if item.get("innings_id") is not None else None,
                        str(item.get("ball"))
                        if item.get("ball") is not None else None,
                        _json_dumps(item),
                        _occurred_at(item.get("timestamp"))
                    )
                )

                if cursor.fetchone():
                    saved_count += 1

    return saved_count


def get_latest_snapshot(match_id, snapshot_type):
    """Read the newest stored snapshot for a match."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT payload
                FROM match_snapshots
                WHERE match_id = %s AND snapshot_type = %s
                ORDER BY captured_at DESC, snapshot_id DESC
                LIMIT 1
                """,
                (int(match_id), snapshot_type)
            )
            result = cursor.fetchone()
            return result[0] if result else None


def get_latest_commentary(match_id, limit=100):
    """Read recent unique ball deliveries in chronological order."""
    safe_limit = max(1, min(int(limit), 500))

    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT payload
                FROM commentary_deliveries
                WHERE match_id = %s
                    ORDER BY
                        COALESCE(occurred_at, stored_at) DESC,
                        stored_at DESC,
                        delivery_id DESC
                LIMIT %s
                """,
                (int(match_id), safe_limit)
            )
            rows = cursor.fetchall()

    return [row[0] for row in reversed(rows)]


def save_collector_state(state_key, state_value):
    """Persist collector health and cycle information."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO collector_state (state_key, state_value)
                VALUES (%s, %s::jsonb)
                ON CONFLICT (state_key) DO UPDATE SET
                    state_value = EXCLUDED.state_value,
                    updated_at = NOW()
                """,
                (str(state_key), _json_dumps(state_value))
            )


def get_collector_state(state_key):
    """Read a previously stored collector state value."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT state_value
                FROM collector_state
                WHERE state_key = %s
                """,
                (str(state_key),)
            )
            result = cursor.fetchone()
            return result[0] if result else None


def check_database():
    """Return whether a lightweight PostgreSQL query succeeds."""
    with get_connection() as connection:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            return cursor.fetchone() == (1,)


def _delete_expired_snapshots(cursor, snapshot_type, cutoff, batch_size):
    cursor.execute(
        """
        WITH candidates AS (
            SELECT old.snapshot_id
            FROM match_snapshots AS old
            WHERE old.snapshot_type = %s
              AND old.captured_at < %s
              AND EXISTS (
                  SELECT 1
                  FROM match_snapshots AS newer
                  WHERE newer.match_id = old.match_id
                    AND newer.snapshot_type = old.snapshot_type
                    AND (newer.captured_at, newer.snapshot_id)
                        > (old.captured_at, old.snapshot_id)
              )
            ORDER BY old.captured_at, old.snapshot_id
            LIMIT %s
            FOR UPDATE OF old SKIP LOCKED
        )
        DELETE FROM match_snapshots AS snapshot
        USING candidates
        WHERE snapshot.snapshot_id = candidates.snapshot_id
        RETURNING snapshot.snapshot_id
        """,
        (snapshot_type, cutoff, batch_size)
    )
    return len(cursor.fetchall())


def cleanup_expired_data(batch_size=1000, now=None):
    """Delete bounded expired snapshots and completed-match commentary."""
    safe_batch_size = max(1, min(int(batch_size), 1000))
    current_time = now or datetime.now(timezone.utc)
    if current_time.tzinfo is None or current_time.utcoffset() is None:
        raise ValueError("Cleanup time must be timezone-aware")
    current_time = current_time.astimezone(timezone.utc)
    snapshot_cutoff = current_time - timedelta(days=7)
    commentary_cutoff = current_time - timedelta(days=3)

    with get_connection() as connection:
        with connection.cursor() as cursor:
            live_deleted = _delete_expired_snapshots(
                cursor,
                "live",
                snapshot_cutoff,
                safe_batch_size
            )
            miniscore_deleted = _delete_expired_snapshots(
                cursor,
                "miniscore",
                snapshot_cutoff,
                safe_batch_size
            )
            cursor.execute(
                """
                WITH candidates AS (
                    SELECT commentary.match_id, commentary.delivery_id
                    FROM commentary_deliveries AS commentary
                    JOIN matches AS m
                      ON m.match_id = commentary.match_id
                    WHERE m.status = %s
                      AND m.completed_at IS NOT NULL
                      AND m.completed_at < %s
                    ORDER BY
                        m.completed_at,
                        commentary.match_id,
                        commentary.delivery_id
                    LIMIT %s
                    FOR UPDATE OF commentary SKIP LOCKED
                )
                DELETE FROM commentary_deliveries AS old
                USING candidates
                WHERE old.match_id = candidates.match_id
                  AND old.delivery_id = candidates.delivery_id
                RETURNING old.delivery_id
                """,
                ("Completed", commentary_cutoff, safe_batch_size)
            )
            commentary_deleted = len(cursor.fetchall())

    return {
        "live_snapshots_deleted": live_deleted,
        "miniscore_snapshots_deleted": miniscore_deleted,
        "commentary_deleted": commentary_deleted,
    }

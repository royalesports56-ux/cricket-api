import json
import os
import sys
import types
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock, patch

from app import database


class FakeCursor:
    def __init__(
        self,
        fetchone_results=None,
        fetchall_result=None,
        fetchall_results=None,
        fail_on_execute=None,
    ):
        self.executed = []
        self.fetchone_results = list(fetchone_results or [])
        self.fetchall_result = fetchall_result or []
        self.fetchall_results = list(fetchall_results or [])
        self.fail_on_execute = fail_on_execute

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def execute(self, query, params=None):
        self.executed.append((query, params))
        if self.fail_on_execute == len(self.executed):
            raise RuntimeError("mock database failure")

    def fetchone(self):
        if self.fetchone_results:
            return self.fetchone_results.pop(0)
        return None

    def fetchall(self):
        if self.fetchall_results:
            return self.fetchall_results.pop(0)
        return self.fetchall_result


class FakeConnection:
    def __init__(self, cursor):
        self.fake_cursor = cursor
        self.context_exits = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self.context_exits.append((exc_type, exc_value, traceback))
        return False

    def cursor(self):
        return self.fake_cursor


class DatabaseConnectionTests(unittest.TestCase):

    def test_missing_database_url_raises_clear_error(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(
                RuntimeError, "DATABASE_URL is not configured"
            ):
                database.get_database_url()

    def test_connection_uses_environment_url(self):
        fake_psycopg = types.ModuleType("psycopg")
        fake_connect = Mock(return_value="fake-connection")
        fake_psycopg.connect = fake_connect

        with patch.dict(
            os.environ,
            {"DATABASE_URL": "postgresql://example.invalid/test"},
            clear=True
        ):
            with patch.dict(sys.modules, {"psycopg": fake_psycopg}):
                result = database.get_connection()

        self.assertEqual(result, "fake-connection")
        fake_connect.assert_called_once_with(
            "postgresql://example.invalid/test",
            connect_timeout=5,
            application_name="wicketly-cricket-api"
        )

    def test_schema_contains_expected_tables(self):
        schema = " ".join(database.SCHEMA_STATEMENTS)

        for table in (
            "matches",
            "match_snapshots",
            "commentary_deliveries",
            "collector_state"
        ):
            self.assertIn(f"CREATE TABLE IF NOT EXISTS {table}", schema)

        self.assertIn("JSONB", schema)
        self.assertIn("PRIMARY KEY (match_id, delivery_id)", schema)
        self.assertIn("idx_matches_status_updated", schema)
        self.assertIn("idx_match_snapshots_latest", schema)
        self.assertIn("idx_commentary_deliveries_latest", schema)
        self.assertIn("REFERENCES matches(match_id)", schema)
        self.assertIn("ON DELETE CASCADE", schema)
        self.assertIn("completed_at TIMESTAMPTZ", schema)
        self.assertIn("idx_matches_completed_at", schema)
        self.assertIn("idx_match_snapshots_retention", schema)


class DatabaseStorageTests(unittest.TestCase):

    def make_connection(self, cursor):
        return FakeConnection(cursor)

    def test_initialize_database_executes_all_schema_statements(self):
        cursor = FakeCursor()
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            database.initialize_database()

        self.assertEqual(len(cursor.executed), len(database.SCHEMA_STATEMENTS))
        self.assertEqual(connection.context_exits, [(None, None, None)])
        self.assertTrue(any(
            "ADD COLUMN IF NOT EXISTS completed_at TIMESTAMPTZ" in query
            for query, _ in cursor.executed
        ))
        self.assertTrue(any(
            "final_scorecard_completed_at" in query
            and "updated_at" not in query
            for query, _ in cursor.executed
        ))

    def test_initialize_database_exits_context_on_statement_failure(self):
        cursor = FakeCursor(fail_on_execute=2)
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            with self.assertRaisesRegex(RuntimeError, "mock database failure"):
                database.initialize_database()

        self.assertEqual(len(connection.context_exits), 1)
        self.assertIs(
            connection.context_exits[0][0],
            RuntimeError,
        )

    def test_save_match_uses_match_id_when_id_is_none(self):
        cursor = FakeCursor()
        connection = self.make_connection(cursor)
        match = {
            "id": None,
            "match_id": 12345,
            "title": "Team A vs Team B",
            "status": "Live"
        }

        with patch.object(database, "get_connection", return_value=connection):
            database.save_match(match)

        query, params = cursor.executed[0]
        self.assertIn("ON CONFLICT (match_id) DO UPDATE", query)
        self.assertIn("matches.match_data || EXCLUDED.match_data", query)
        self.assertIn("COALESCE(\n                        matches.completed_at", query)
        self.assertEqual(params[0], 12345)
        self.assertEqual(json.loads(params[4]), match)
        self.assertEqual(params[5:], (False, "Live", False))

    def test_completed_at_is_set_only_for_confirmed_completed_updates(self):
        cursor = FakeCursor()
        connection = self.make_connection(cursor)
        with patch.object(database, "get_connection", return_value=connection):
            database.save_match(
                {"id": 12345, "status": "Completed"},
                confirm_completed=True,
            )
            database.save_match(
                {"id": 12345, "status": "Completed"},
                confirm_completed=True,
            )

        self.assertEqual(len(cursor.executed), 2)
        for _, params in cursor.executed:
            self.assertEqual(params[-2:], ("Completed", True))
        query = cursor.executed[0][0]
        self.assertIn("COALESCE(\n                        matches.completed_at", query)
        self.assertIn("THEN NOW()", query)

    def test_non_completed_updates_do_not_set_completed_at(self):
        for status in ("Live", "Upcoming", "Unknown"):
            cursor = FakeCursor()
            connection = self.make_connection(cursor)
            with self.subTest(status=status), patch.object(
                database,
                "get_connection",
                return_value=connection,
            ):
                database.save_match(
                    {"id": 12345, "status": status},
                    confirm_completed=False,
                )
            self.assertEqual(cursor.executed[0][1][-2:], (status, False))

    def test_save_match_rejects_missing_id(self):
        with self.assertRaisesRegex(ValueError, "Match is missing its ID"):
            database.save_match({"title": "No ID"})

    def test_save_match_rejects_non_json_numeric_values(self):
        cursor = FakeCursor()
        connection = self.make_connection(cursor)
        with patch.object(database, "get_connection", return_value=connection):
            with self.assertRaises(ValueError):
                database.save_match({
                    "id": 12345,
                    "score": float("nan"),
                })
        self.assertEqual(
            connection.context_exits[0][0],
            ValueError,
        )

    def test_save_commentary_only_inserts_unique_ball_deliveries(self):
        cursor = FakeCursor(fetchone_results=[("delivery-1",), None])
        connection = self.make_connection(cursor)
        commentary = [
            {"type": "info", "text": "Drinks break"},
            {
                "type": "ball",
                "delivery_id": "delivery-1",
                "innings_id": "1",
                "ball": "4.1"
            },
            {
                "type": "ball",
                "delivery_id": "delivery-2",
                "innings_id": "1",
                "ball": "4.2"
            },
            {"type": "ball", "text": "Missing delivery ID"}
        ]

        with patch.object(database, "get_connection", return_value=connection):
            saved = database.save_commentary(12345, commentary)

        self.assertEqual(saved, 1)
        self.assertEqual(len(cursor.executed), 2)
        self.assertTrue(
            all("ON CONFLICT (match_id, delivery_id) DO NOTHING" in query
                for query, _ in cursor.executed)
        )

    def test_get_latest_snapshot_returns_payload(self):
        cursor = FakeCursor(fetchone_results=[({"runs": 150},)])
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            result = database.get_latest_snapshot(12345, "live")

        self.assertEqual(result, {"runs": 150})
        self.assertIn("ORDER BY captured_at DESC", cursor.executed[0][0])
        self.assertEqual(connection.context_exits, [(None, None, None)])

    def test_identical_snapshot_is_not_inserted(self):
        cursor = FakeCursor(fetchone_results=[(True,)])
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            result = database.save_match_snapshot(12345, "live", {"runs": 150})

        self.assertIsNone(result)
        self.assertEqual(len(cursor.executed), 2)
        self.assertIn("pg_advisory_xact_lock", cursor.executed[0][0])
        self.assertIn("payload = %s::jsonb", cursor.executed[1][0])

    def test_changed_snapshot_is_inserted(self):
        cursor = FakeCursor(fetchone_results=[(False,), (17,)])
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            result = database.save_match_snapshot(12345, "live", {"runs": 151})

        self.assertEqual(result, 17)
        self.assertEqual(len(cursor.executed), 3)
        self.assertIn("INSERT INTO match_snapshots", cursor.executed[2][0])

    def test_snapshot_json_serialization_rejects_non_finite_numbers(self):
        cursor = FakeCursor()
        connection = self.make_connection(cursor)
        with patch.object(database, "get_connection", return_value=connection):
            with self.assertRaises(ValueError):
                database.save_match_snapshot(
                    12345,
                    "live",
                    {"runs": float("inf")},
                )
        self.assertEqual(connection.context_exits[0][0], ValueError)

    def test_retention_cleanup_deletes_bounded_old_snapshots_and_commentary(self):
        fixed_now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        cursor = FakeCursor(fetchall_results=[
            [(1,), (2,)],
            [(3,)],
            [(4,), (5,), (6,)],
        ])
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            deleted = database.cleanup_expired_data(
                batch_size=3,
                now=fixed_now,
            )

        self.assertEqual(deleted, {
            "live_snapshots_deleted": 2,
            "miniscore_snapshots_deleted": 1,
            "commentary_deleted": 3,
        })
        live_query, live_params = cursor.executed[0]
        miniscore_query, miniscore_params = cursor.executed[1]
        commentary_query, commentary_params = cursor.executed[2]
        self.assertIn("EXISTS (", live_query)
        self.assertNotIn("NOT EXISTS", live_query)
        self.assertIn("FOR UPDATE OF old SKIP LOCKED", live_query)
        self.assertIn("old.captured_at < %s", live_query)
        self.assertEqual(live_params, (
            "live",
            fixed_now - timedelta(days=7),
            3,
        ))
        self.assertEqual(miniscore_params, (
            "miniscore",
            fixed_now - timedelta(days=7),
            3,
        ))
        self.assertNotIn("'scorecard'", live_query + miniscore_query)
        self.assertIn("m.completed_at IS NOT NULL", commentary_query)
        self.assertIn("m.completed_at < %s", commentary_query)
        self.assertIn("FOR UPDATE OF commentary SKIP LOCKED", commentary_query)
        self.assertNotIn("DELETE FROM matches", commentary_query)
        self.assertEqual(commentary_params, (
            "Completed",
            fixed_now - timedelta(days=3),
            3,
        ))
        self.assertEqual(connection.context_exits, [(None, None, None)])

    def test_retention_deletes_nine_day_snapshot_and_preserves_eight_day_newest(self):
        now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        cutoff = now - timedelta(days=7)
        nine_days_old = now - timedelta(days=9)
        eight_days_old = now - timedelta(days=8)
        cursor = FakeCursor(fetchall_results=[
            [(101,)],
            [],
            [],
        ])
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            deleted = database.cleanup_expired_data(batch_size=10, now=now)

        snapshot_query, snapshot_params = cursor.executed[0]
        self.assertEqual(snapshot_query.count("AND EXISTS ("), 1)
        self.assertNotIn("AND NOT EXISTS", snapshot_query)
        self.assertIn("newer.match_id = old.match_id", snapshot_query)
        self.assertIn("newer.snapshot_type = old.snapshot_type", snapshot_query)
        self.assertIn(
            "(newer.captured_at, newer.snapshot_id)",
            snapshot_query,
        )
        self.assertIn("(old.captured_at, old.snapshot_id)", snapshot_query)
        self.assertLess(nine_days_old, cutoff)
        self.assertLess(eight_days_old, cutoff)
        self.assertEqual(snapshot_params, ("live", cutoff, 10))
        self.assertEqual(deleted["live_snapshots_deleted"], 1)
        self.assertEqual(cursor.fetchall_results, [])

    def test_retention_preserves_single_old_snapshot_without_newer_row(self):
        now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        cutoff = now - timedelta(days=7)
        single_snapshot = now - timedelta(days=9)
        cursor = FakeCursor(fetchall_results=[[], [], []])
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            deleted = database.cleanup_expired_data(batch_size=10, now=now)

        snapshot_query, snapshot_params = cursor.executed[0]
        self.assertIn("AND EXISTS (", snapshot_query)
        self.assertIn("newer.match_id = old.match_id", snapshot_query)
        self.assertIn(
            "(newer.captured_at, newer.snapshot_id) > "
            "(old.captured_at, old.snapshot_id)",
            " ".join(snapshot_query.split()),
        )
        self.assertLess(single_snapshot, cutoff)
        self.assertEqual(snapshot_params, ("live", cutoff, 10))
        self.assertEqual(deleted["live_snapshots_deleted"], 0)
        self.assertEqual(cursor.fetchall_results, [])

    def test_retention_cleanup_caps_batch_and_rejects_naive_datetime(self):
        fixed_now = datetime(2026, 12, 8, 12, tzinfo=timezone.utc)
        cursor = FakeCursor(fetchall_results=[[], [], []])
        connection = self.make_connection(cursor)
        with patch.object(database, "get_connection", return_value=connection):
            database.cleanup_expired_data(batch_size=5000, now=fixed_now)
        self.assertTrue(all(
            params[-1] == 1000 for _, params in cursor.executed
        ))

        with self.assertRaisesRegex(ValueError, "timezone-aware"):
            database.cleanup_expired_data(now=datetime(2026, 12, 8))

    def test_retention_cleanup_failure_exits_transaction_with_error(self):
        cursor = FakeCursor(fail_on_execute=2)
        connection = self.make_connection(cursor)
        with patch.object(database, "get_connection", return_value=connection):
            with self.assertRaisesRegex(RuntimeError, "mock database failure"):
                database.cleanup_expired_data()

        self.assertEqual(len(connection.context_exits), 1)
        self.assertIs(connection.context_exits[0][0], RuntimeError)

    def test_get_match_returns_named_columns(self):
        cursor = FakeCursor(fetchone_results=[(
            12345,
            "Team A vs Team B",
            "Live",
            "Today",
            {"current_score": {"runs": 150}},
            "first-seen",
            "updated",
        )])
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            result = database.get_match(12345)

        self.assertEqual(result["match_id"], 12345)
        self.assertEqual(result["match_data"]["current_score"]["runs"], 150)
        self.assertEqual(result["first_seen_at"], "first-seen")

    def test_get_matches_can_be_limited_to_current_match_ids(self):
        cursor = FakeCursor(fetchall_result=[(
            12345,
            "Team A vs Team B",
            "Live",
            "Today",
            {"teams": ["Team A", "Team B"]},
            "first-seen",
            "updated",
        )])
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            result = database.get_matches([12345], limit=50, offset=10)

        self.assertEqual(result[0]["match_id"], 12345)
        self.assertEqual(cursor.executed[0][1], ([12345], 50, 10))
        self.assertIn("WHERE match_id = ANY(%s)", cursor.executed[0][0])
        self.assertIn("LIMIT %s OFFSET %s", cursor.executed[0][0])

    def test_get_current_matches_uses_persisted_current_listing(self):
        stored_matches = [{"match_id": 12345}]
        with patch.object(
            database, "get_collector_state", return_value=[12345]
        ), patch.object(
            database, "get_matches", return_value=stored_matches
        ) as get_matches:
            result = database.get_current_matches()

        self.assertEqual(result, stored_matches)
        get_matches.assert_called_once_with([12345], limit=100)

    def test_commentary_timestamps_accept_seconds_and_milliseconds(self):
        expected = datetime.fromtimestamp(1700000000, timezone.utc)
        self.assertEqual(database._occurred_at(1700000000), expected)
        self.assertEqual(database._occurred_at(1700000000000), expected)
        self.assertIsNone(database._occurred_at("invalid"))
        self.assertIsNone(database._occurred_at(float("inf")))

    def test_backfill_candidates_skip_archived_final_scorecards(self):
        cursor = FakeCursor()
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            result = database.get_backfill_candidates(12)

        self.assertEqual(result, [])
        query, params = cursor.executed[0]
        self.assertIn("final_scorecard_completed", query)
        self.assertIn("NOT EXISTS", query)
        self.assertEqual(params, (12,))

    def test_database_health_runs_lightweight_query(self):
        cursor = FakeCursor(fetchone_results=[(1,)])
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            self.assertTrue(database.check_database())

        self.assertEqual(cursor.executed, [("SELECT 1", None)])

    def test_get_latest_commentary_returns_chronological_order(self):
        cursor = FakeCursor(
            fetchall_result=[
                ({"ball": "5.2"},),
                ({"ball": "5.1"},)
            ]
        )
        connection = self.make_connection(cursor)

        with patch.object(database, "get_connection", return_value=connection):
            result = database.get_latest_commentary(12345, 100)

        self.assertEqual(result, [{"ball": "5.1"}, {"ball": "5.2"}])
        self.assertEqual(cursor.executed[0][1], (12345, 100))


if __name__ == "__main__":
    unittest.main()

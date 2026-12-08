import unittest
from unittest.mock import MagicMock, patch

from app import collector


class CollectorCycleTests(unittest.TestCase):
    def test_cycle_persists_current_listing_and_collects_stumps_match(self):
        matches = [
            {
                "id": 123,
                "title": "Team A vs Team B, Live",
                "status": "Live",
            },
            {
                "id": 456,
                "title": "Team C vs Team D, Stumps",
                "status": "Completed",
            },
        ]

        with patch(
            "app.collector.fetch_page",
            return_value=(object(), None),
        ), patch(
            "app.collector.extract_live_matches",
            return_value=matches,
        ), patch(
            "app.collector.save_match"
        ), patch(
            "app.collector.get_collector_state",
            return_value={},
        ), patch(
            "app.collector.save_collector_state"
        ) as save_state, patch(
            "app.collector.cleanup_expired_data",
            return_value={
                "live_snapshots_deleted": 0,
                "miniscore_snapshots_deleted": 0,
                "commentary_deleted": 0,
            },
        ), patch(
            "app.collector._collect_one_match",
            side_effect=lambda match, schedule=None: {
                "new_deliveries": 0,
                "match_id": match["id"],
                "last_success_at": 100,
            },
        ) as collect_match:
            result = collector.run_cycle()

        save_state.assert_any_call("current_matches", [123, 456])
        self.assertEqual(
            {call.args[0]["id"] for call in collect_match.call_args_list},
            {123, 456},
        )
        self.assertEqual(result["matches_collected"], 2)
        self.assertEqual(result["matches_failed"], 0)

    def test_title_words_do_not_determine_live_state(self):
        examples = [
            {"title": "Team A vs Team B, Tea", "status": "Upcoming"},
            {"title": "Tea Warriors vs Team Live", "status": "Completed"},
            {"title": "Live United vs Team A", "status": "Upcoming"},
            {"title": "Team A vs Team B"},
        ]
        for match in examples:
            with self.subTest(match=match):
                self.assertFalse(collector._is_live(match))

    def test_structured_live_break_states_are_live(self):
        for state in ("Live", "In Progress", "Innings Break", "Stumps", "Lunch", "Tea"):
            with self.subTest(state=state):
                self.assertTrue(collector._is_live({"state": state}))

    def test_completed_state_takes_priority_over_live_state(self):
        self.assertEqual(
            collector._normalized_status("Stumps", "Team A won by 5 wickets"),
            "Completed",
        )
        self.assertFalse(collector._is_live({
            "state": "Stumps",
            "status": "Completed",
        }))

    def test_upcoming_refresh_is_rate_limited(self):
        match = {"id": 123, "status": "Upcoming"}
        with patch(
            "app.collector.get_collector_state",
            return_value={"last_metadata_success_at": 1000},
        ):
            self.assertIsNone(collector._should_collect(match, 2000))
            self.assertEqual(
                collector._should_collect(
                    match,
                    1000 + collector.UPCOMING_REFRESH_INTERVAL
                ),
                "upcoming",
            )

    def test_unknown_listing_retains_last_structured_status(self):
        matches = [{
            "id": 123,
            "title": "Team A vs Team B",
            "status": "Unknown",
        }]
        match_state = {"last_status": "Live", "last_live_success_at": 100}
        with patch(
            "app.collector.fetch_page",
            return_value=(object(), None),
        ), patch(
            "app.collector.extract_live_matches",
            return_value=matches,
        ), patch(
            "app.collector.get_collector_state",
            return_value=match_state,
        ), patch(
            "app.collector.save_collector_state"
        ), patch(
            "app.collector.cleanup_expired_data",
            return_value={
                "live_snapshots_deleted": 0,
                "miniscore_snapshots_deleted": 0,
                "commentary_deleted": 0,
            },
        ), patch(
            "app.collector.save_match"
        ) as save_match, patch(
            "app.collector._collect_one_match",
            return_value={
                "new_deliveries": 0,
                "last_success_at": 200,
            },
        ) as collect_match:
            collector.run_cycle()

        self.assertEqual(save_match.call_args.args[0]["status"], "Live")
        self.assertEqual(collect_match.call_args.args[0]["status"], "Live")
        self.assertEqual(collect_match.call_args.args[1], "live")

    def test_upcoming_badge_does_not_stop_a_previously_live_match(self):
        state = {"last_status": "Live"}
        match = {"id": 123, "status": "Upcoming"}
        self.assertEqual(collector._effective_status(match, state), "Live")
        with patch("app.collector.get_collector_state", return_value=state):
            self.assertEqual(collector._should_collect(match, 2000), "live")

    def test_upcoming_collection_skips_commentary(self):
        details = {
            "title": "Team A vs Team B",
            "status": "Preview",
            "state": "Preview",
            "innings_scorecards": [],
        }
        with patch(
            "app.collector.fetch_page",
            return_value=(object(), None),
        ), patch(
            "app.collector.extract_match_data",
            return_value=details,
        ), patch(
            "app.collector.save_match"
        ) as save_match, patch(
            "app.collector.save_match_snapshot"
        ), patch(
            "app.collector.get_collector_state",
            return_value={},
        ), patch(
            "app.collector.save_collector_state"
        ), patch(
            "app.collector.fetch_match_commentary"
        ) as fetch_commentary:
            result = collector._collect_one_match(
                {"id": 123, "status": "Upcoming"},
                "upcoming",
            )

        self.assertEqual(result["status"], "Upcoming")
        self.assertEqual(save_match.call_args.args[0]["status"], "Upcoming")
        self.assertFalse(save_match.call_args.kwargs["confirm_completed"])
        fetch_commentary.assert_not_called()

    def test_completed_scorecard_is_archived_without_commentary(self):
        details = {
            "title": "Team A vs Team B",
            "status": "won by 5 wickets",
            "state": "Complete",
            "innings_scorecards": [{
                "innings": 1,
                "extras": {"total": 3},
                "fall_of_wickets": [{"wicket_number": 1}],
                "partnerships": [{"totalRuns": 50}],
            }],
            "batting": [{"name": "Batter"}],
            "bowling": [{"name": "Bowler"}],
        }
        state_writes = []
        with patch(
            "app.collector.fetch_page",
            return_value=(object(), None),
        ), patch(
            "app.collector.extract_match_data",
            return_value=details,
        ), patch(
            "app.collector.save_match"
        ) as save_match, patch(
            "app.collector.save_match_snapshot"
        ) as save_snapshot, patch(
            "app.collector.get_collector_state",
            return_value={},
        ), patch(
            "app.collector.save_collector_state",
            side_effect=lambda *args: state_writes.append(args),
        ), patch(
            "app.collector.fetch_match_commentary"
        ) as fetch_commentary:
            result = collector._collect_one_match({
                "id": 123,
                "status": "Completed",
            }, "completed")

        self.assertEqual(result["status"], "Completed")
        self.assertEqual(save_match.call_args.args[0]["status"], "Completed")
        self.assertTrue(save_match.call_args.kwargs["confirm_completed"])
        live_payload = save_snapshot.call_args_list[0].args[2]
        scorecard = save_snapshot.call_args_list[1].args[2]
        self.assertEqual(live_payload["status"], "Completed")
        self.assertEqual(scorecard[0]["extras"]["total"], 3)
        self.assertIn("final_scorecard_completed", state_writes[-1][1])
        self.assertTrue(state_writes[-1][1]["final_scorecard_completed"])
        fetch_commentary.assert_not_called()

    def test_completed_match_with_archived_scorecard_is_not_refetched(self):
        with patch(
            "app.collector.get_collector_state",
            return_value={"final_scorecard_completed": True},
        ):
            self.assertIsNone(
                collector._should_collect(
                    {"id": 123, "status": "Completed"},
                    9999999999,
                )
            )

    def test_completed_cycle_does_not_download_archived_final_again(self):
        with patch(
            "app.collector.fetch_page",
            return_value=(object(), None),
        ), patch(
            "app.collector.extract_live_matches",
            return_value=[{"id": 123, "title": "Team A vs Team B", "status": "Completed"}],
        ), patch(
            "app.collector.get_collector_state",
            return_value={"final_scorecard_completed": True},
        ), patch(
            "app.collector.save_collector_state"
        ), patch(
            "app.collector.cleanup_expired_data",
            return_value={
                "live_snapshots_deleted": 0,
                "miniscore_snapshots_deleted": 0,
                "commentary_deleted": 0,
            },
        ), patch(
            "app.collector.save_match"
        ), patch(
            "app.collector._collect_one_match"
        ) as collect_match:
            result = collector.run_cycle()

        collect_match.assert_not_called()
        self.assertEqual(result["matches_attempted"], 0)
        self.assertEqual(result["matches_failed"], 0)

    def test_backfill_is_bounded_and_uses_resumable_candidates(self):
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value.fetchone.return_value = (True,)
        candidates = [
            {"match_id": 1, "title": "A vs B", "start_time": None},
            {"match_id": 2, "title": "C vs D", "start_time": None},
        ]
        with patch("app.collector.initialize_database"), patch(
            "app.collector.get_connection",
            return_value=connection,
        ), patch(
            "app.collector.get_backfill_candidates",
            return_value=candidates,
        ) as get_candidates, patch(
            "app.collector._collect_one_match"
        ) as collect_match, patch(
            "app.collector.BACKFILL_MAX_MATCHES",
            2,
        ), patch(
            "app.collector.STOP_EVENT.wait",
            return_value=False,
        ):
            collect_match.return_value = {
                "status": "Completed",
                "confirmed_completed": True,
            }
            result = collector.run_backfill(limit=20)

        get_candidates.assert_called_once_with(2)
        self.assertEqual(collect_match.call_count, 2)
        self.assertEqual(result["limit"], 2)
        self.assertEqual(result["matches_collected"], 2)
        self.assertTrue(any(
            "pg_advisory_unlock" in call.args[0]
            for call in connection.cursor.return_value.__enter__.return_value.execute.call_args_list
        ))

    def test_cleanup_is_not_run_before_persisted_interval(self):
        now = 1_800_000_000
        recent_cleanup = {
            "last_attempt_at": now - collector.CLEANUP_INTERVAL + 1,
        }
        with patch(
            "app.collector.get_collector_state",
            return_value=recent_cleanup,
        ), patch(
            "app.collector.save_collector_state"
        ) as save_state, patch(
            "app.collector.cleanup_expired_data"
        ) as cleanup:
            result = collector._run_scheduled_cleanup(now=now)

        self.assertIsNone(result)
        cleanup.assert_not_called()
        save_state.assert_not_called()

    def test_cleanup_failure_is_recorded_and_does_not_escape_scheduler(self):
        now = 1_800_000_000
        with patch(
            "app.collector.get_collector_state",
            return_value={},
        ), patch(
            "app.collector.save_collector_state"
        ) as save_state, patch(
            "app.collector.cleanup_expired_data",
            side_effect=RuntimeError("database unavailable"),
        ):
            result = collector._run_scheduled_cleanup(now=now)

        self.assertIsNone(result)
        saved = save_state.call_args.args[1]
        self.assertEqual(saved["last_attempt_at"], now)
        self.assertNotIn("last_success_at", saved)

    def test_cleanup_exception_does_not_abort_collection_cycle(self):
        with patch(
            "app.collector.fetch_page",
            return_value=(object(), None),
        ), patch(
            "app.collector.extract_live_matches",
            return_value=[],
        ), patch(
            "app.collector.get_collector_state",
            return_value={},
        ), patch(
            "app.collector.save_collector_state"
        ), patch(
            "app.collector._run_scheduled_cleanup",
            side_effect=RuntimeError("cleanup failed"),
        ):
            result = collector.run_cycle()

        self.assertEqual(result["matches_collected"], 0)
        self.assertEqual(result["matches_failed"], 0)

    def test_collector_shutdown_releases_advisory_lock(self):
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value.fetchone.return_value = (True,)
        with patch("app.collector.initialize_database"), patch(
            "app.collector.get_connection",
            return_value=connection,
        ), patch(
            "app.collector.run_cycle",
            side_effect=lambda: collector._handle_shutdown_signal(
                collector.signal.SIGTERM,
                None,
            ),
        ) as run_cycle, patch(
            "app.collector.signal.signal"
        ):
            collector.STOP_EVENT.clear()
            collector.run_forever()

        run_cycle.assert_called_once_with()
        connection.close.assert_called_once_with()
        self.assertTrue(any(
            "pg_advisory_unlock" in call.args[0]
            for call in connection.cursor.return_value.__enter__.return_value.execute.call_args_list
        ))

    def test_collector_continues_after_cycle_failure(self):
        connection = MagicMock()
        cursor = connection.cursor.return_value.__enter__.return_value
        cursor.fetchone.return_value = (True,)
        calls = []

        def fail_then_stop():
            calls.append(None)
            if len(calls) == 1:
                raise RuntimeError("temporary database failure")
            collector.STOP_EVENT.set()

        with patch("app.collector.initialize_database"), patch(
            "app.collector.get_connection",
            return_value=connection,
        ), patch(
            "app.collector.run_cycle",
            side_effect=fail_then_stop,
        ), patch(
            "app.collector.get_collector_state",
            return_value={},
        ), patch(
            "app.collector.save_collector_state"
        ) as save_state, patch(
            "app.collector.signal.signal"
        ), patch(
            "app.collector.STOP_EVENT.wait",
            return_value=False,
        ):
            collector.STOP_EVENT.clear()
            collector.run_forever()

        self.assertEqual(len(calls), 2)
        save_state.assert_called_once()
        connection.close.assert_called_once_with()

    def test_failed_lock_acquisition_closes_connection(self):
        connection = MagicMock()
        connection.cursor.return_value.__enter__.return_value.fetchone.return_value = (False,)
        with patch("app.collector.initialize_database"), patch(
            "app.collector.get_connection",
            return_value=connection,
        ):
            collector.run_forever()

        connection.close.assert_called_once_with()
        cursor = connection.cursor.return_value.__enter__.return_value
        self.assertFalse(any(
            "pg_advisory_unlock" in call.args[0]
            for call in cursor.execute.call_args_list
        ))

    def test_normal_collector_start_does_not_run_backfill(self):
        with patch("app.collector.run_forever") as run_forever, patch(
            "app.collector.run_backfill"
        ) as run_backfill:
            collector.main([])

        run_forever.assert_called_once_with()
        run_backfill.assert_not_called()

    def test_backfill_cli_is_explicit(self):
        with patch(
            "app.collector.run_backfill",
            return_value={"matches_collected": 0},
        ) as run_backfill, patch("app.collector.run_forever") as run_forever:
            collector.main(["--backfill", "--limit", "3"])

        run_backfill.assert_called_once_with(3)
        run_forever.assert_not_called()


if __name__ == "__main__":
    unittest.main()

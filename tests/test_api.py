import unittest
from unittest.mock import patch

from app.main import create_app


class DatabaseBackedApiTests(unittest.TestCase):
    def setUp(self):
        self.app = create_app()
        self.client = self.app.test_client()

    def test_live_matches_are_read_from_current_database_listing(self):
        records = [{
            "match_id": 123,
            "title": "Team A vs Team B",
            "status": "Live",
            "start_time": "Today",
            "match_data": {
                "teams": ["Team A", "Team B"],
                "team_details": [{"name": "Team A"}, {"name": "Team B"}],
            },
        }]
        with patch(
            "app.main.database.get_current_matches",
            return_value=records,
        ) as get_current_matches, patch(
            "app.scraper.requests.get"
        ) as scraper_request:
            response = self.client.get("/live-matches")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["data"]["matches"],
            [{
                "id": 123,
                "teams": ["Team A", "Team B"],
                "team_details": [{"name": "Team A"}, {"name": "Team B"}],
                "title": "Team A vs Team B",
                "status": "Live",
                "start_time": "Today",
            }],
        )
        get_current_matches.assert_called_once_with(100, 0)
        scraper_request.assert_not_called()

    def test_live_score_uses_latest_database_snapshot(self):
        record = {
            "match_id": 123,
            "title": "Team A vs Team B",
            "status": "Live",
            "start_time": None,
            "match_data": {},
        }
        snapshot = {
            "title": "Team A vs Team B",
            "teams": ["Team A", "Team B"],
            "team_details": [],
            "status": "Live",
            "current_score": {"runs": 150, "wickets": 2, "overs": 20},
            "innings": [{"innings": 1}],
            "innings_scorecards": [{"innings": 1}],
            "run_rate": 7.5,
            "batting": [],
            "bowling": [],
        }
        with patch(
            "app.main.database.get_match",
            return_value=record,
        ), patch(
            "app.main.database.get_latest_snapshot",
            return_value=snapshot,
        ), patch(
            "app.scraper.requests.get"
        ) as scraper_request:
            response = self.client.get("/matches/123/live")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["data"]["innings_scorecards"],
            [{"innings": 1}],
        )
        scraper_request.assert_not_called()

    def test_legacy_score_reads_stored_data_without_changing_shape(self):
        record = {
            "match_id": 123,
            "title": "Team A vs Team B",
            "status": "Live",
            "start_time": None,
            "match_data": {
                "current_score": {
                    "team": "Team A",
                    "runs": 150,
                    "wickets": 2,
                    "overs": 20,
                },
                "run_rate": 7.5,
                "batting": [{"name": "Batter", "runs": 80, "balls": 40}],
                "bowling": [],
            },
        }
        with patch("app.main.database.get_match", return_value=record), patch(
            "app.main.database.get_latest_snapshot",
            return_value=None,
        ):
            response = self.client.get("/score?id=123")

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(body["title"], "Team A vs Team B")
        self.assertEqual(body["livescore"], "Team A 150-2 (20)")
        self.assertEqual(body["batterone"], "Batter")
        self.assertEqual(body["batsmanonerun"], "80")
        self.assertEqual(body["bowlerone"], "Data Not Found")

    def test_commentary_route_reads_stored_deliveries_and_miniscore(self):
        record = {"match_id": 123}
        commentary = [{
            "type": "ball",
            "delivery_id": "1-4.1-100",
            "ball": "4.1",
            "result": "1",
        }]
        miniscore = {"inningsId": 1}
        with patch(
            "app.main.database.get_match",
            return_value=record,
        ), patch(
            "app.main.database.get_latest_commentary",
            return_value=commentary,
        ), patch(
            "app.main.database.get_latest_snapshot",
            return_value=miniscore,
        ), patch(
            "app.scraper.requests.get"
        ) as scraper_request:
            response = self.client.get("/matches/123/commentary")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.get_json()["data"],
            {
                "match_id": 123,
                "commentary": commentary,
                "miniscore": miniscore,
            },
        )
        scraper_request.assert_not_called()

    def test_database_failure_is_reported_as_service_unavailable(self):
        with patch(
            "app.main.database.get_current_matches",
            side_effect=RuntimeError("database unavailable"),
        ):
            response = self.client.get("/live-matches")

        self.assertEqual(response.status_code, 503)
        self.assertEqual(
            response.get_json()["error"],
            "DATABASE_UNAVAILABLE",
        )

    def test_database_failures_on_match_routes_return_safe_503(self):
        routes = (
            "/matches/123/live",
            "/matches/123/score",
            "/matches/123/commentary",
            "/score?id=123",
            "/score/live?id=123",
        )
        for route in routes:
            with self.subTest(route=route), patch(
                "app.main.database.get_match",
                side_effect=RuntimeError("private database detail"),
            ):
                response = self.client.get(route)

            self.assertEqual(response.status_code, 503)
            body = response.get_json()
            self.assertEqual(body["error"], "DATABASE_UNAVAILABLE")
            self.assertNotIn(
                "private database detail",
                response.get_data(as_text=True),
            )

    def test_health_remains_available_when_database_is_down(self):
        with patch(
            "app.main.database.check_database",
            side_effect=RuntimeError("database down"),
        ):
            response = self.client.get("/health")

        self.assertEqual(response.status_code, 200)
        body = response.get_json()["data"]
        self.assertEqual(body["status"], "degraded")
        self.assertFalse(body["database_connected"])
        self.assertIn("uptime", body)

    def test_collector_health_reports_freshness_and_counts(self):
        with patch(
            "app.main.database.check_database",
            return_value=True,
        ), patch(
            "app.main.database.get_collector_state",
            return_value={
                "last_success_at": 1000,
                "last_match_collection_success_at": 1000,
                "duration_seconds": 2.5,
                "matches_collected": 4,
                "matches_failed": 1,
                "matches_attempted": 5,
            },
        ), patch("app.main.time.time", return_value=1010):
            response = self.client.get("/collector-health")

        self.assertEqual(response.status_code, 200)
        health = response.get_json()["data"]
        self.assertTrue(health["database_connected"])
        self.assertEqual(health["data_freshness_seconds"], 10)
        self.assertEqual(health["matches_collected"], 4)
        self.assertEqual(health["matches_failed"], 1)

    def test_live_score_status_uses_normalized_match_row(self):
        record = {
            "match_id": 123,
            "title": "Team A vs Team B",
            "status": "Completed",
            "start_time": None,
            "match_data": {},
        }
        snapshot = {
            "title": record["title"],
            "status": "Live",
            "teams": [],
            "team_details": [],
        }
        with patch(
            "app.main.database.get_match",
            return_value=record,
        ), patch(
            "app.main.database.get_latest_snapshot",
            return_value=snapshot,
        ):
            response = self.client.get("/matches/123/live")

        self.assertEqual(response.get_json()["data"]["status"], "Completed")

    def test_live_match_listing_accepts_bounded_pagination(self):
        with patch(
            "app.main.database.get_current_matches",
            return_value=[],
        ) as get_current:
            response = self.client.get("/live-matches?limit=20&offset=40")

        self.assertEqual(response.status_code, 200)
        get_current.assert_called_once_with(20, 40)

    def test_invalid_match_listing_pagination_is_rejected(self):
        response = self.client.get("/live-matches?limit=501")
        self.assertEqual(response.status_code, 400)
        self.assertEqual(
            response.get_json()["error"],
            "INVALID_PAGINATION",
        )


if __name__ == "__main__":
    unittest.main()

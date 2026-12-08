import unittest
from unittest.mock import Mock, patch

from bs4 import BeautifulSoup

from app.main import create_app
from app.scraper import (
    extract_live_matches,
    extract_match_data,
    extract_innings_scorecard,
    extract_yet_to_bat,
    fetch_match_commentary,
)


class LiveMatchStatusParsingTests(unittest.TestCase):
    def test_title_words_do_not_invent_live_status(self):
        soup = BeautifulSoup(
            '<a href="/live-cricket-scores/123/team-tea-vs-live">'
            'Tea Warriors vs Team Live</a>',
            "lxml",
        )
        matches = extract_live_matches(soup)
        self.assertEqual(len(matches), 1)
        self.assertEqual(matches[0]["status"], "Unknown")

    def test_explicit_live_status_badge_is_used(self):
        soup = BeautifulSoup(
            '<div><a href="/live-cricket-scores/123/team-a-vs-team-b">'
            'Team A vs Team B</a><span class="cb-text-live">Live</span></div>',
            "lxml",
        )
        matches = extract_live_matches(soup)
        self.assertEqual(matches[0]["status"], "Live")


class CommentaryClassificationTests(unittest.TestCase):
    def fetch_payload(self, items):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "matchCommentary": {
                str(index): item
                for index, item in enumerate(items)
            },
            "miniscore": {"inningsId": 1},
        }
        with patch("app.scraper.requests.get", return_value=response):
            return fetch_match_commentary(123)

    def test_false_wicket_text_is_not_a_wicket(self):
        result = self.fetch_payload([{
            "commType": "commentary",
            "ballMetric": 1.1,
            "commText": "The batter was caught in the deep in practice, but it was not a wicket.",
            "event": ["none", "all"],
            "inningsId": 1,
            "timestamp": 100,
        }])
        ball = result["commentary"][0]
        self.assertNotEqual(ball["delivery_type"], "wicket")
        self.assertNotEqual(ball["result"], "W")

    def test_structured_wicket_event_is_preserved(self):
        result = self.fetch_payload([{
            "commType": "commentary",
            "ballMetric": 12.4,
            "commText": "Bowled! The batter is dismissed.",
            "event": ["wicket", "all"],
            "inningsId": 2,
            "timestamp": 200,
        }])
        ball = result["commentary"][0]
        self.assertEqual(ball["delivery_type"], "wicket")
        self.assertEqual(ball["result"], "W")

    def test_event_string_and_wicket_fall_variant(self):
        result = self.fetch_payload([
            {
                "commType": "commentary",
                "ballMetric": 3.1,
                "commText": "A structured wicket event.",
                "event": "over-break, wicket_fall, all",
                "inningsId": 1,
            },
            {
                "commType": "commentary",
                "ballMetric": 3.2,
                "commText": "Another structured wicket event.",
                "event": "wicket_fall",
                "inningsId": 1,
            },
        ])
        self.assertEqual(
            [ball["delivery_type"] for ball in result["commentary"]],
            ["wicket", "wicket"],
        )

    def test_boundaries_and_ordinary_runs_are_not_wickets(self):
        result = self.fetch_payload([
            {
                "commType": "commentary",
                "ballMetric": 1.2,
                "commText": "FOUR, perfectly timed",
                "event": ["four", "all"],
                "inningsId": 1,
                "timestamp": 201,
            },
            {
                "commType": "commentary",
                "ballMetric": 1.3,
                "commText": "2 runs, placed into the gap",
                "event": ["none", "all"],
                "inningsId": 1,
                "timestamp": 202,
            },
        ])
        self.assertEqual(result["commentary"][0]["result"], "4")
        self.assertEqual(result["commentary"][1]["result"], "2")
        self.assertTrue(all(
            ball["delivery_type"] == "runs"
            for ball in result["commentary"]
        ))

    def test_extra_classifications_and_legal_delivery(self):
        result = self.fetch_payload([
            {
                "commType": "commentary",
                "ballMetric": 2.1,
                "commText": "wide down the leg side",
                "event": ["wide", "all"],
                "inningsId": 1,
            },
            {
                "commType": "commentary",
                "ballMetric": 2.2,
                "commText": "no ball, over waist height",
                "event": ["none", "all"],
                "inningsId": 1,
            },
            {
                "commType": "commentary",
                "ballMetric": 2.3,
                "commText": "3 leg byes",
                "event": ["none", "all"],
                "inningsId": 1,
            },
            {
                "commType": "commentary",
                "ballMetric": 2.4,
                "commText": "1 bye",
                "event": ["none", "all"],
                "inningsId": 1,
            },
        ])
        balls = result["commentary"]
        self.assertEqual(
            [ball["delivery_type"] for ball in balls],
            ["wide", "no-ball", "leg-bye", "bye"],
        )
        self.assertEqual(
            [ball["is_legal_delivery"] for ball in balls],
            [False, False, True, True],
        )

    def test_malformed_optional_commentary_records_are_skipped(self):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "matchCommentary": {
                "invalid": ["not", "an", "object"],
                "good": {
                    "commType": "commentary",
                    "ballMetric": 4.1,
                    "commText": "1 run",
                    "event": "none, all",
                    "batsmanDetails": [],
                    "bowlerDetails": "invalid",
                },
            }
        }
        with patch("app.scraper.requests.get", return_value=response):
            result = fetch_match_commentary(123)

        self.assertTrue(result["success"])
        self.assertEqual(len(result["commentary"]), 1)
        self.assertIsNone(result["commentary"][0]["batsman"])
        self.assertIsNone(result["commentary"][0]["bowler"])


class ScorecardCompletenessTests(unittest.TestCase):
    def make_soup(self, scorecard, match_header=None):
        import json

        payload = {
            "scoreCard": scorecard,
            "matchHeader": match_header if match_header is not None else {
                "team1": {"id": 1, "name": "Team A", "shortName": "A"},
                "team2": {"id": 2, "name": "Team B", "shortName": "B"},
                "matchDescription": "Test Match",
                "status": "Live",
                "state": "In Progress",
            },
        }
        return BeautifulSoup(
            "<html><script>" + json.dumps(payload) + "</script></html>",
            "lxml",
        )

    def test_multiple_innings_are_preserved(self):
        scorecard = [
            {
                "inningsId": 1,
                "timeScore": 300,
                "batTeamDetails": {
                    "batTeamId": 1,
                    "batTeamName": "Team A",
                    "batTeamShortName": "A",
                    "batsmenData": {
                        "bat_1": {
                            "batId": 10,
                            "batName": "Player One",
                            "runs": 50,
                            "balls": 40,
                            "fours": 5,
                            "sixes": 1,
                            "strikeRate": 125,
                            "outDesc": "b Bowler",
                        }
                    },
                },
                "bowlTeamDetails": {
                    "bowlTeamId": 2,
                    "bowlTeamName": "Team B",
                    "bowlTeamShortName": "B",
                    "bowlersData": {
                        "bowl_1": {
                            "bowlerId": 20,
                            "bowlName": "Bowler",
                            "overs": 10,
                            "runs": 30,
                            "wickets": 1,
                            "economy": 3,
                        }
                    },
                },
                "scoreDetails": {
                    "runs": 200,
                    "wickets": 3,
                    "overs": 50,
                    "runRate": 4,
                },
                "extrasData": {
                    "wides": 2,
                    "legByes": 1,
                    "total": 3,
                },
                "ppData": {
                    "pp_1": {
                        "ppId": 19,
                        "ppOversFrom": 0.1,
                        "ppOversTo": 6,
                        "ppType": "Mandatory",
                        "runsScored": 48,
                    }
                },
                "partnershipsData": {
                    "pat_1": {
                        "bat1Name": "Player One",
                        "bat2Name": "Player Two",
                        "totalRuns": 50,
                        "totalBalls": 40,
                    }
                },
                "wicketsData": {
                    "wkt_1": {
                        "batId": 10,
                        "batName": "Player One",
                        "wktOver": 40.2,
                        "wktRuns": 190,
                        "wktNbr": 3,
                    }
                },
            },
            {
                "inningsId": 2,
                "timeScore": 200,
                "batTeamDetails": {
                    "batTeamName": "Team B",
                    "batsmenData": {
                        "bat_1": {
                            "batId": 30,
                            "batName": "Player Two",
                            "runs": 10,
                            "balls": 8,
                            "fours": 1,
                            "sixes": 0,
                            "strikeRate": 125,
                            "outDesc": "not out",
                        }
                    },
                },
                "bowlTeamDetails": {
                    "bowlTeamName": "Team A",
                    "bowlersData": {
                        "bowl_1": {
                            "bowlerId": 40,
                            "bowlName": "Bowler Two",
                            "overs": 2,
                            "maidens": 0,
                            "runs": 12,
                            "wickets": 0,
                            "no_balls": 0,
                            "wides": 1,
                            "economy": 6,
                        }
                    },
                },
                "scoreDetails": {
                    "runs": 50,
                    "wickets": 1,
                    "overs": 20,
                    "runRate": 2.5,
                    "declared": False,
                },
            },
        ]

        data = extract_match_data(self.make_soup(scorecard))

        self.assertEqual(len(data["innings"]), 2)
        self.assertEqual(len(data["innings_scorecards"]), 2)
        self.assertEqual(data["current_score"]["innings"], 1)
        self.assertEqual(data["batting"][0]["name"], "Player One")
        self.assertEqual(data["bowling"][0]["name"], "Bowler")
        self.assertEqual(data["innings_scorecards"][0]["team"], "Team A")
        self.assertEqual(data["innings_scorecards"][0]["extras"]["total"], 3)
        self.assertEqual(
            data["innings_scorecards"][0]["powerplays"][0]["runs"],
            48,
        )
        self.assertEqual(
            data["innings_scorecards"][0]["partnerships"][0]["totalRuns"],
            50,
        )
        self.assertEqual(
            data["innings_scorecards"][1]["batting"][0]["name"],
            "Player Two",
        )
        self.assertEqual(
            data["innings_scorecards"][1]["bowling"][0]["name"],
            "Bowler Two",
        )
        self.assertEqual(
            data["innings_scorecards"][0]["fall_of_wickets"][0]["batsman"],
            "Player One",
        )
        self.assertFalse(data["innings_scorecards"][1]["declared"])

    def test_innings_id_breaks_equal_time_score_ties(self):
        scorecard = [
            {
                "inningsId": 2,
                "timeScore": 100,
                "scoreDetails": {"runs": 20},
                "batTeamDetails": {"batTeamName": "Team B"},
            },
            {
                "inningsId": 3,
                "timeScore": 100,
                "scoreDetails": {"runs": 30},
                "batTeamDetails": {"batTeamName": "Team C"},
            },
        ]
        data = extract_match_data(self.make_soup(scorecard))
        self.assertEqual(data["current_score"]["innings"], 3)
        self.assertEqual(data["current_score"]["team"], "Team C")

    def test_missing_player_statistics_remain_none(self):
        innings = {
            "batTeamDetails": {
                "batsmenData": {
                    "bat_1": {"batName": "Batter"},
                },
            },
            "bowlTeamDetails": {
                "bowlersData": {
                    "bowl_1": {"bowlName": "Bowler"},
                },
            },
        }
        data = extract_innings_scorecard(innings)
        batter = data["batting"][0]
        bowler = data["bowling"][0]
        for field in ("runs", "balls", "fours", "sixes", "sr"):
            self.assertIsNone(batter[field])
        for field in (
            "overs", "maidens", "runs", "wickets",
            "no_balls", "wides", "econ",
        ):
            self.assertIsNone(bowler[field])

    def test_malformed_nested_payloads_are_skipped(self):
        scorecard = [
            None,
            "invalid innings",
            {
                "inningsId": "not numeric",
                "scoreDetails": [],
                "batTeamDetails": "invalid",
                "bowlTeamDetails": [],
                "extrasData": [],
                "wicketsData": {
                    "invalid": "not a wicket",
                    "empty": {},
                },
                "ppData": {"invalid": None},
                "partnershipsData": {
                    "invalid": [],
                    "valid": {"totalRuns": 10},
                },
            },
        ]
        data = extract_match_data(
            self.make_soup(scorecard, match_header=["not", "an", "object"])
        )
        self.assertEqual(len(data["innings"]), 1)
        self.assertEqual(len(data["innings_scorecards"]), 1)
        card = data["innings_scorecards"][0]
        self.assertEqual(card["score_details"], {})
        self.assertEqual(card["batting"], [])
        self.assertEqual(card["bowling"], [])
        self.assertNotIn("extras", card)
        self.assertNotIn("fall_of_wickets", card)
        self.assertNotIn("powerplays", card)
        self.assertEqual(card["partnerships"], [{"totalRuns": 10}])

    def test_malformed_player_entries_are_skipped(self):
        innings = {
            "batTeamDetails": {
                "batsmenData": {
                    "invalid": "not a player",
                    "also_invalid": None,
                    "missing_name": {"runs": 10},
                    "valid": {"batName": "Batter", "runs": 10},
                },
            },
            "bowlTeamDetails": {
                "bowlersData": {
                    "invalid": [],
                    "missing_name": {"wickets": 1},
                    "valid": {"bowlName": "Bowler", "wickets": 1},
                },
            },
        }
        card = extract_innings_scorecard(innings)
        self.assertEqual(
            [player["name"] for player in card["batting"]],
            ["Batter"],
        )
        self.assertEqual(
            [player["name"] for player in card["bowling"]],
            ["Bowler"],
        )

    def test_malformed_player_and_optional_data_containers_are_skipped(self):
        card = extract_innings_scorecard({
            "batTeamDetails": {"batsmenData": ["not a player map"]},
            "bowlTeamDetails": {"bowlersData": "not a bowler map"},
            "wicketsData": ["not a wicket map"],
            "ppData": "not a powerplay map",
            "partnershipsData": ["not a partnership map"],
        })
        self.assertEqual(card["batting"], [])
        self.assertEqual(card["bowling"], [])
        self.assertNotIn("fall_of_wickets", card)
        self.assertNotIn("powerplays", card)
        self.assertNotIn("partnerships", card)

    def test_declaration_variants_are_preserved_only_when_present(self):
        card = extract_innings_scorecard({
            "scoreDetails": {
                "declared": True,
                "followOn": False,
                "isDeclared": True,
            },
        })
        self.assertTrue(card["declared"])
        self.assertFalse(card["follow_on"])
        self.assertTrue(card["is_declared"])
        self.assertNotIn("is_follow_on", card)

    def test_missing_optional_fields_are_not_invented(self):
        innings = {
            "inningsId": 1,
            "batTeamDetails": {
                "batTeamName": "Team A",
                "batsmenData": {},
            },
            "bowlTeamDetails": {
                "bowlTeamName": "Team B",
                "bowlersData": {},
            },
            "scoreDetails": {
                "runs": 10,
            },
        }
        card = extract_innings_scorecard(innings)
        self.assertNotIn("extras", card)
        self.assertNotIn("fall_of_wickets", card)
        self.assertNotIn("declared", card)
        self.assertNotIn("yet_to_bat", card)

    def test_yet_to_bat_requires_known_active_batters_and_complete_row(self):
        innings = {
            "inningsId": 1,
            "batTeamDetails": {
                "batTeamName": "Team A",
                "batsmenData": {
                    "active_non_striker": {
                        "batId": 10,
                        "batName": "Active Non-Striker",
                        "balls": 0,
                        "runs": 0,
                        "outDesc": "",
                    }
                },
            },
            "bowlTeamDetails": {"bowlTeamName": "Team B", "bowlersData": {}},
            "scoreDetails": {"runs": 0, "wickets": 0, "overs": 0},
        }
        card = extract_innings_scorecard(innings)
        self.assertEqual(card["batting"], [])
        self.assertNotIn("yet_to_bat", card)

        innings["batTeamDetails"]["batsmenData"].update({
            "waiting": {
                "batId": 11,
                "batName": "Waiting Batter",
                "balls": 0,
                "runs": 0,
                "outDesc": "",
                "wicketCode": "",
            },
            "incomplete": {
                "batId": 12,
                "batName": "Incomplete Batter",
                "balls": 0,
            },
        })
        self.assertEqual(
            [player["name"] for player in extract_yet_to_bat(innings, {10})],
            ["Waiting Batter"],
        )


class LiveApiCompletenessTests(unittest.TestCase):
    def test_live_route_includes_innings_scorecards(self):
        app = create_app()
        response_data = {
            "title": "Team A vs Team B",
            "teams": ["Team A", "Team B"],
            "team_details": [],
            "status": "Live",
            "start_time": None,
            "current_score": {"innings": 2},
            "innings": [{"innings": 1}, {"innings": 2}],
            "innings_scorecards": [{"innings": 1}, {"innings": 2}],
            "run_rate": 2.5,
            "batting": [],
            "bowling": [],
        }
        stored_match = {
            "match_id": 123,
            "title": response_data["title"],
            "status": response_data["status"],
            "start_time": response_data["start_time"],
            "match_data": response_data,
        }
        with patch(
            "app.main.database.get_match",
            return_value=stored_match,
        ), patch(
            "app.main.database.get_latest_snapshot",
            return_value=response_data,
        ):
            with app.test_client() as client:
                response = client.get("/matches/123/live")

        self.assertEqual(response.status_code, 200)
        body = response.get_json()
        self.assertEqual(len(body["data"]["innings_scorecards"]), 2)


if __name__ == "__main__":
    unittest.main()

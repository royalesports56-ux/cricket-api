import json
import re
import random
import requests
import logging
import html as html_unescape
import math
from bs4 import BeautifulSoup
from .config import Config

logger = logging.getLogger(__name__)


def _as_mapping(value):
    return value if isinstance(value, dict) else {}


def _mapping_values(value):
    if not isinstance(value, dict):
        return []
    return [entry for entry in value.values() if isinstance(entry, dict)]


def _numeric_sort_value(value):
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, float) and math.isfinite(value):
        return value
    return 0


def get_random_agent():
    return random.choice(Config.USER_AGENTS)

def fetch_page(url):
    headers = {
        'User-Agent': get_random_agent(),
        'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/webp,*/*;q=0.8',
        'Accept-Language': 'en-US,en;q=0.5',
        'Cache-Control': 'no-cache'
    }
    try:
        resp = requests.get(url, headers=headers, timeout=Config.REQUEST_TIMEOUT)
        resp.raise_for_status()
        logger.debug(f"Fetched {url}, status {resp.status_code}")
        return BeautifulSoup(resp.content, 'lxml'), None
    except requests.exceptions.Timeout:
        logger.error(f"Timeout fetching {url}")
        return None, "timeout"
    except requests.exceptions.ConnectionError:
        logger.error(f"Connection error fetching {url}")
        return None, "connection_error"
    except requests.exceptions.HTTPError as e:
        logger.error(f"HTTP error {e.response.status_code} fetching {url}")
        return None, f"http_{e.response.status_code}"
    except Exception as e:
        logger.error(f"Unexpected error fetching {url}: {e}")
        return None, "unknown"

# ----------------------------------------------------------------------
# Live matches extraction with title cleaning
# ----------------------------------------------------------------------
def extract_live_matches(soup):
    """Extract live matches from the Cricbuzz homepage using anchor tags."""
    matches = []
    all_links = soup.find_all('a', href=True)
    logger.debug(f"Found {len(all_links)} total links on the page")
    
    for a in all_links:
        href = a['href']
        if '/live-cricket-scores/' not in href:
            continue
        match = re.search(r'/live-cricket-scores/(\d+)', href)
        if not match:
            continue
        match_id = int(match.group(1))
        
        # Get title
        title_attr = a.get('title', '')
        if title_attr:
            title = title_attr
        else:
            title = a.get_text(strip=True)
        if not title:
            continue
        
        # CLEAN THE TITLE
        # Remove common prefixes
        title = re.sub(r'^(WATCH NOW|T20I|ODI|Test|FC|T20|OD)\s*', '', title)
        # Remove duplicate team names (e.g., "IndiaIndia" -> "India")
        title = re.sub(r'([A-Za-z]+)\1', r'\1', title)
        # Clean up whitespace
        title = re.sub(r'\s+', ' ', title).strip()
        
        # Match state is collected from explicit status badges, never team/title text.
        status = "Unknown"
        ancestor = a
        for _ in range(5):
            ancestor = ancestor.find_parent()
            if ancestor is None:
                break
            badges = ancestor.find_all(
                ["span", "div"],
                class_=re.compile(
                    r"\bcb-text-(?:live|complete|preview)\b"
                )
            )
            if not badges:
                continue
            badge_classes = " ".join(
                " ".join(badge.get("class", [])) for badge in badges
            )
            if "cb-text-live" in badge_classes:
                status = "Live"
            elif "cb-text-complete" in badge_classes:
                status = "Completed"
            elif "cb-text-preview" in badge_classes:
                status = "Upcoming"
            break
        
        # Extract teams - IMPROVED
        teams = []
        
        # Method 1: Look for "Team vs Team" pattern
        vs_match = re.search(r'([A-Za-z\s]+?)\s+vs\s+([A-Za-z\s]+)', title, re.I)
        if vs_match:
            teams = [clean_team_name(vs_match.group(1)), clean_team_name(vs_match.group(2))]
        else:
            # Method 2: Extract from title
            # Common team names mapping
            team_map = {
                'IND': 'India', 'NZ': 'New Zealand', 'AUS': 'Australia', 
                'ENG': 'England', 'SA': 'South Africa', 'PAK': 'Pakistan',
                'SL': 'Sri Lanka', 'WI': 'West Indies', 'BAN': 'Bangladesh',
                'ZIM': 'Zimbabwe', 'AFG': 'Afghanistan', 'IRE': 'Ireland'
            }
            # Look for codes in title
            for code, full_name in team_map.items():
                if code in title.upper():
                    teams.append(full_name)
                    if len(teams) >= 2:
                        break
        
        # Get start time from nearby elements
        start_time = None
        parent = a.find_parent()
        if parent:
            # Look for time elements
            time_elem = parent.find('span', class_='sch-date')
            if not time_elem:
                time_elem = parent.find('div', class_='cb-font-12')
            if time_elem:
                start_time = time_elem.get_text(strip=True)
        
        matches.append({
            'id': match_id,
            'teams': teams[:2],  # Only keep first two
            'title': title,
            'status': status,
            'start_time': start_time
        })
    
    # Remove duplicates
    unique = {m['id']: m for m in matches}
    result = list(unique.values())
    logger.info(f"Extracted {len(result)} unique matches")
    return result

def clean_team_name(name):
    """Clean team name by removing duplicates and extra text."""
    name = re.sub(r'\s+', ' ', name).strip()
    # Remove duplicate words (e.g., "IndiaIndia" -> "India")
    name = re.sub(r'([A-Za-z]+)\1', r'\1', name)
    # Remove common suffixes
    name = re.sub(r'\s+Women$', '', name)
    return name

# ----------------------------------------------------------------------
# Start time extraction from match page (for enrichment)
# ----------------------------------------------------------------------
def extract_start_time_from_match_page(soup):
    """Extract start time from the match scorecard page."""
    # Look for Date & Time in the info section
    info_items = soup.find_all('div', class_='cb-col')
    for item in info_items:
        text = item.get_text()
        if 'Date & Time' in text or 'Start Time' in text:
            # Extract the time part
            time_match = re.search(r'(\d{1,2}:\d{2}\s*(?:AM|PM).*?LOCAL)', text, re.I)
            if time_match:
                return time_match.group(1)
    
    # Fallback: look for time pattern
    time_pattern = re.compile(r'\d{1,2}:\d{2}\s*(?:AM|PM).*?LOCAL', re.I)
    time_elem = soup.find(string=time_pattern)
    if time_elem:
        return time_elem.strip()
    
    return None

# ----------------------------------------------------------------------
# Scorecard data extraction (unchanged)
# ----------------------------------------------------------------------
def extract_scorecard_json(soup):
    """Extract structured innings data from Cricbuzz embedded JSON."""
    html = html_unescape.unescape(str(soup))
    html = html.replace(r'\"', '"')

    marker = '"scoreCard":'
    position = html.find(marker)

    if position == -1:
        logger.warning("Cricbuzz scoreCard data not found")
        return []

    try:
        data, _ = json.JSONDecoder().raw_decode(
            html[position + len(marker):].lstrip()
        )
        if not isinstance(data, list):
            return []
        return [entry for entry in data if isinstance(entry, dict)]
    except (json.JSONDecodeError, TypeError):
        logger.exception("Could not decode Cricbuzz scoreCard JSON")
        return []


def extract_match_data(soup):
    """Extract detailed match data from Cricbuzz embedded scorecard JSON."""
    innings_list = extract_scorecard_json(soup)
    if not isinstance(innings_list, list):
        innings_list = []
    innings_list = [item for item in innings_list if isinstance(item, dict)]

    html = html_unescape.unescape(str(soup)).replace(r'\\"', '"').replace(r'\"', '"')
    header = {}

    marker = '"matchHeader":'
    position = html.find(marker)

    if position != -1:
        try:
            header, _ = json.JSONDecoder().raw_decode(
                html[position + len(marker):].lstrip()
            )
        except (json.JSONDecodeError, TypeError):
            logger.exception("Could not decode Cricbuzz match header")
    header = _as_mapping(header)

    team1_data = _as_mapping(header.get("team1"))
    team2_data = _as_mapping(header.get("team2"))

    team1 = team1_data.get("name")
    team2 = team2_data.get("name")
    match_description = header.get("matchDescription")

    team_details = [
        {
            "id": team.get("id"),
            "name": team.get("name"),
            "short_name": team.get("shortName"),
            "logo": None
        }
        for team in [team1_data, team2_data]
        if team.get("name")
    ]
    teams = [team["name"] for team in team_details]
    title = (
        f"{team1} vs {team2}, {match_description}"
        if team1 and team2 and match_description
        else None
    )

    status = header.get("status") or header.get("state") or "Match status unavailable"

    innings = []
    for item in sorted(
        innings_list,
        key=lambda entry: _numeric_sort_value(entry.get("inningsId"))
    ):
        score = _as_mapping(item.get("scoreDetails"))
        batting_team = _as_mapping(item.get("batTeamDetails"))
        innings.append({
            "team": batting_team.get("batTeamName"),
            "runs": score.get("runs"),
            "wickets": score.get("wickets"),
            "overs": score.get("overs"),
            "run_rate": score.get("runRate"),
            "innings": item.get("inningsId")
        })

    latest_innings = None
    if innings_list:
        latest_innings = max(
            innings_list,
            key=lambda item: (
                _numeric_sort_value(item.get("timeScore")),
                _numeric_sort_value(item.get("inningsId"))
            )
        )

    current_score = None
    run_rate = None

    if latest_innings:
        score = _as_mapping(latest_innings.get("scoreDetails"))
        batting_team = _as_mapping(latest_innings.get("batTeamDetails"))

        current_score = {
            "team": batting_team.get("batTeamName"),
            "runs": score.get("runs"),
            "wickets": score.get("wickets"),
            "overs": score.get("overs"),
            "innings": latest_innings.get("inningsId")
        }
        run_rate = score.get("runRate")

    batting = extract_batting(soup, latest_innings)
    bowling = extract_bowling(soup, latest_innings)
    innings_scorecards = [
        extract_innings_scorecard(item)
        for item in sorted(
            innings_list,
            key=lambda entry: _numeric_sort_value(entry.get("inningsId"))
        )
    ]
    start_time = extract_start_time_from_match_page(soup)

    return {
        "title": title,
        "teams": teams,
        "team_details": team_details,
        "status": status,
        "state": header.get("state"),
        "start_time": start_time,
        "current_score": current_score,
        "innings": innings,
        "innings_scorecards": innings_scorecards,
        "run_rate": run_rate,
        "batting": batting,
        "bowling": bowling
    }

def extract_status(soup):
    """Extract match status from scorecard."""
    complete_div = soup.find('div', class_='cb-text-complete')
    if complete_div:
        return complete_div.get_text(strip=True)
    
    live_div = soup.find('div', class_='cb-text-live')
    if live_div:
        return live_div.get_text(strip=True)
    
    preview_div = soup.find('div', class_='cb-text-preview')
    if preview_div:
        return preview_div.get_text(strip=True)
    
    return "Match Stats will Update Soon..."

def extract_current_score(soup):
    """Extract current score from innings header."""
    header = soup.find('div', class_='cb-scrd-hdr-rw')
    if not header:
        return None
    
    score_text = header.get_text(strip=True)
    match = re.search(r'([A-Z]+)\s+(\d+)-(\d+)\s*\((\d+\.?\d*)\)', score_text)
    if match:
        return {
            'team': match.group(1),
            'runs': int(match.group(2)),
            'wickets': int(match.group(3)),
            'overs': float(match.group(4))
        }
    return None

def extract_run_rate(soup):
    """Extract run rate from scorecard."""
    rr_text = soup.find(string=re.compile(r'RR:\s*(\d+\.?\d*)'))
    if rr_text:
        match = re.search(r'RR:\s*(\d+\.?\d*)', rr_text)
        if match:
            return float(match.group(1))
    return None

def _optional_player_metadata(player, field_names):
    """Copy player fields that genuinely exist in Cricbuzz data."""
    metadata = {}
    for source_name, output_name in field_names:
        if source_name in player:
            metadata[output_name] = player[source_name]
    return metadata


def extract_batting_from_innings(innings):
    """Extract batting data from one innings."""
    if not isinstance(innings, dict):
        return []

    team_details = _as_mapping(innings.get("batTeamDetails"))
    players = _mapping_values(team_details.get("batsmenData"))
    batting = []
    optional_fields = [
        ("batId", "id"),
        ("batShortName", "short_name"),
        ("isCaptain", "is_captain"),
        ("isKeeper", "is_keeper"),
        ("isOverseas", "is_overseas"),
        ("mins", "minutes"),
        ("dots", "dots"),
        ("ones", "ones"),
        ("twos", "twos"),
        ("threes", "threes"),
        ("fives", "fives"),
        ("boundaries", "boundaries"),
        ("sixers", "sixers"),
        ("wicketCode", "wicket_code"),
        ("bowlerId", "bowler_id"),
        ("fielderId1", "fielder_id_1"),
        ("fielderId2", "fielder_id_2"),
        ("fielderId3", "fielder_id_3"),
        ("inMatchChange", "in_match_change"),
        ("playingXIChange", "playing_xi_change"),
    ]

    for player in players:
        if not player.get("batName"):
            continue
        if player.get("balls") == 0 and not player.get("outDesc"):
            continue

        batter = {
            "name": player.get("batName"),
            "runs": player.get("runs"),
            "balls": player.get("balls"),
            "fours": player.get("fours"),
            "sixes": player.get("sixes"),
            "sr": player.get("strikeRate"),
            "dismissal": player.get("outDesc", "")
        }
        batter.update(_optional_player_metadata(player, optional_fields))
        batting.append(batter)

    return batting


def extract_batting(soup, innings=None):
    """Extract batsmen from the requested innings, or the latest innings."""
    if innings is None:
        innings_list = extract_scorecard_json(soup)
        if not innings_list:
            return []
        innings = max(
            innings_list,
            key=lambda item: (
                _numeric_sort_value(item.get("timeScore")),
                _numeric_sort_value(item.get("inningsId"))
            )
        )
    return extract_batting_from_innings(innings)


def extract_bowling_from_innings(innings):
    """Extract bowling data from one innings."""
    if not isinstance(innings, dict):
        return []

    team_details = _as_mapping(innings.get("bowlTeamDetails"))
    players = _mapping_values(team_details.get("bowlersData"))
    bowling = []
    optional_fields = [
        ("bowlerId", "id"),
        ("bowlShortName", "short_name"),
        ("isCaptain", "is_captain"),
        ("isKeeper", "is_keeper"),
        ("isOverseas", "is_overseas"),
        ("dots", "dots"),
        ("balls", "balls"),
        ("runsPerBall", "runs_per_ball"),
        ("inMatchChange", "in_match_change"),
        ("playingXIChange", "playing_xi_change"),
    ]

    for player in players:
        if not player.get("bowlName"):
            continue
        bowler = {
            "name": player.get("bowlName"),
            "overs": player.get("overs"),
            "maidens": player.get("maidens"),
            "runs": player.get("runs"),
            "wickets": player.get("wickets"),
            "no_balls": player.get("no_balls"),
            "wides": player.get("wides"),
            "econ": player.get("economy")
        }
        bowler.update(_optional_player_metadata(player, optional_fields))
        bowling.append(bowler)

    return bowling


def extract_bowling(soup, innings=None):
    """Extract bowlers from the requested innings, or the latest innings."""
    if innings is None:
        innings_list = extract_scorecard_json(soup)
        if not innings_list:
            return []
        innings = max(
            innings_list,
            key=lambda item: (
                _numeric_sort_value(item.get("timeScore")),
                _numeric_sort_value(item.get("inningsId"))
            )
        )
    return extract_bowling_from_innings(innings)


def extract_yet_to_bat(innings, active_batter_ids=None):
    """Infer yet-to-bat players only when active batter IDs are known.

    Cricbuzz batting rows can include an active non-striker with zero balls,
    so zero-ball statistics alone are not sufficient evidence. Callers must
    also know the batting rows cover the roster; this scraper does not have
    verified active-batter IDs and therefore does not infer a list.
    """
    if not isinstance(innings, dict) or active_batter_ids is None:
        return []

    team_details = _as_mapping(innings.get("batTeamDetails"))
    players = _mapping_values(team_details.get("batsmenData"))
    optional_fields = [
        ("batId", "id"),
        ("batShortName", "short_name"),
        ("isCaptain", "is_captain"),
        ("isKeeper", "is_keeper"),
        ("isOverseas", "is_overseas"),
        ("inMatchChange", "in_match_change"),
        ("playingXIChange", "playing_xi_change"),
    ]
    yet_to_bat = []
    if not isinstance(active_batter_ids, (list, tuple, set, frozenset)):
        return []

    active_ids = {
        player_id
        for player_id in active_batter_ids
        if isinstance(player_id, (int, str)) and not isinstance(player_id, bool)
    }
    for player in players:
        player_id = player.get("batId")
        if (
            not player.get("batName")
            or player_id is None
            or (
                isinstance(player_id, (int, str))
                and player_id in active_ids
            )
            or not isinstance(player_id, (int, str))
            or "balls" not in player
            or "runs" not in player
            or "outDesc" not in player
        ):
            continue
        if (
            player.get("balls") != 0
            or player.get("runs") != 0
            or player.get("outDesc") not in ("", None)
            or player.get("wicketCode") not in ("", None)
        ):
            continue
        entry = {"name": player.get("batName")}
        entry.update(_optional_player_metadata(player, optional_fields))
        yet_to_bat.append(entry)
    return yet_to_bat


def _normalized_extras(extras):
    if not isinstance(extras, dict):
        return None
    field_names = [
        ("byes", "byes"),
        ("legByes", "leg_byes"),
        ("noBalls", "no_balls"),
        ("penalty", "penalty"),
        ("total", "total"),
        ("wides", "wides"),
    ]
    result = {
        output_name: extras[source_name]
        for source_name, output_name in field_names
        if source_name in extras
    }
    return result or None


def _normalized_wickets(wickets_data):
    if not isinstance(wickets_data, dict):
        return None
    wickets = []
    for wicket in wickets_data.values():
        if not isinstance(wicket, dict):
            continue
        item = {}
        for source_name, output_name in [
            ("batId", "batsman_id"),
            ("batName", "batsman"),
            ("wktOver", "over"),
            ("wktRuns", "runs"),
            ("ballNbr", "ball_number"),
            ("wktNbr", "wicket_number"),
        ]:
            if source_name in wicket:
                item[output_name] = wicket[source_name]
        if item:
            wickets.append(item)
    return wickets or None


def _normalized_powerplays(pp_data):
    if not isinstance(pp_data, dict):
        return None
    powerplays = []
    for powerplay in pp_data.values():
        if not isinstance(powerplay, dict):
            continue
        item = {}
        for source_name, output_name in [
            ("ppId", "id"),
            ("ppOversFrom", "overs_from"),
            ("ppOversTo", "overs_to"),
            ("ppType", "type"),
            ("runsScored", "runs"),
        ]:
            if source_name in powerplay:
                item[output_name] = powerplay[source_name]
        if item:
            powerplays.append(item)
    return powerplays or None


def _normalized_partnerships(partnerships_data):
    if not isinstance(partnerships_data, dict):
        return None
    partnerships = []
    for partnership in partnerships_data.values():
        if not isinstance(partnership, dict):
            continue
        if partnership:
            partnerships.append(dict(partnership))
    return partnerships or None


def extract_innings_scorecard(innings):
    """Build a complete normalized scorecard for one innings."""
    if not isinstance(innings, dict):
        return {}

    score = _as_mapping(innings.get("scoreDetails"))
    batting_team = _as_mapping(innings.get("batTeamDetails"))
    bowling_team = _as_mapping(innings.get("bowlTeamDetails"))
    innings_id = innings.get("inningsId")

    score_summary = {
        "runs": score.get("runs"),
        "wickets": score.get("wickets"),
        "overs": score.get("overs"),
        "run_rate": score.get("runRate"),
    }

    result = {
        "innings": innings_id,
        "team": batting_team.get("batTeamName"),
        "team_id": batting_team.get("batTeamId"),
        "team_short_name": batting_team.get("batTeamShortName"),
        "score": score_summary,
        "runs": score.get("runs"),
        "wickets": score.get("wickets"),
        "overs": score.get("overs"),
        "run_rate": score.get("runRate"),
        "batting": extract_batting_from_innings(innings),
        "bowling": extract_bowling_from_innings(innings),
        "score_details": dict(score),
    }

    if "timeScore" in innings:
        result["time_score"] = innings["timeScore"]

    result["batting_team"] = {
        key: value
        for key, value in {
            "id": batting_team.get("batTeamId"),
            "name": batting_team.get("batTeamName"),
            "short_name": batting_team.get("batTeamShortName"),
        }.items()
        if value is not None
    }
    result["bowling_team"] = {
        key: value
        for key, value in {
            "id": bowling_team.get("bowlTeamId"),
            "name": bowling_team.get("bowlTeamName"),
            "short_name": bowling_team.get("bowlTeamShortName"),
        }.items()
        if value is not None
    }

    extras = _normalized_extras(innings.get("extrasData"))
    if extras is not None:
        result["extras"] = extras

    fall_of_wickets = _normalized_wickets(innings.get("wicketsData"))
    if fall_of_wickets is not None:
        result["fall_of_wickets"] = fall_of_wickets

    powerplays = _normalized_powerplays(innings.get("ppData"))
    if powerplays is not None:
        result["powerplays"] = powerplays

    partnerships = _normalized_partnerships(innings.get("partnershipsData"))
    if partnerships is not None:
        result["partnerships"] = partnerships

    yet_to_bat = extract_yet_to_bat(innings)
    if yet_to_bat:
        result["yet_to_bat"] = yet_to_bat

    declaration_fields = [
        ("declared", "declared"),
        ("followOn", "follow_on"),
        ("isDeclared", "is_declared"),
        ("isFollowOn", "is_follow_on"),
    ]
    for source_name, output_name in declaration_fields:
        if source_name in score:
            result[output_name] = score[source_name]

    return result


def fetch_match_commentary(match_id):
    """Fetch commentary with normalized delivery events and unique IDs."""
    url = f"https://www.cricbuzz.com/api/mcenter/comm/{match_id}"
    headers = {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json"
    }

    try:
        response = requests.get(
            url, headers=headers, timeout=Config.REQUEST_TIMEOUT
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            logger.error(f"Invalid commentary payload for match {match_id}")
            return {
                "commentary": [],
                "miniscore": None,
                "success": False
            }

        commentary = []

        match_commentary = payload.get("matchCommentary")
        if not isinstance(match_commentary, dict):
            match_commentary = {}

        for item in match_commentary.values():
            if not isinstance(item, dict):
                continue

            comm_type = item.get("commType")
            ball_metric = item.get("ballMetric")

            if comm_type == "over-separator":
                over_separator = _as_mapping(item.get("overSeparator"))
                commentary.append({
                    "type": "over-summary",
                    "over": over_separator.get("overNumber"),
                    "text": item.get("commText", "")
                    if isinstance(item.get("commText"), str)
                    else ""
                })
                continue

            if comm_type != "commentary":
                continue

            raw_text = item.get("commText")
            if not isinstance(raw_text, str):
                raw_text = ""
            clean_text = BeautifulSoup(
                raw_text, "html.parser"
            ).get_text(" ", strip=True)

            if ball_metric is None:
                event = item.get("event")
                commentary.append({
                    "type": "info",
                    "text": clean_text,
                    "event": event if isinstance(event, (list, str)) else [],
                    "timestamp": item.get("timestamp")
                })
                continue

            raw_event = item.get("event")
            event = raw_event if isinstance(raw_event, (list, str)) else []
            if isinstance(event, str):
                event_names = [
                    value.strip().lower()
                    for value in re.split(r"[,\s]+", event)
                    if value.strip()
                ]
            else:
                event_names = [
                    str(value).strip().lower()
                    for value in event
                    if str(value).strip()
                ]
            text_lower = clean_text.lower()

            is_wicket = (
                "wicket" in event_names
                or "wicket_fall" in event_names
            )
            is_wide = bool(re.search(r"\bwide\b", text_lower))
            is_no_ball = bool(re.search(r"\bno[- ]ball\b", text_lower))
            is_leg_bye = bool(re.search(r"\bleg[- ]byes?\b", text_lower))
            is_bye = bool(re.search(r"\bbyes?\b", text_lower)) and not is_leg_bye

            if is_wicket:
                result = "W"
                delivery_type = "wicket"
            elif is_wide:
                result = "WD"
                delivery_type = "wide"
            elif is_no_ball:
                result = "NB"
                delivery_type = "no-ball"
            elif is_leg_bye:
                result = "LB"
                delivery_type = "leg-bye"
            elif is_bye:
                result = "B"
                delivery_type = "bye"
            elif "six" in event_names or re.search(r"\bsix\b", text_lower):
                result = "6"
                delivery_type = "runs"
            elif "four" in event_names or re.search(r"\bfour\b", text_lower):
                result = "4"
                delivery_type = "runs"
            elif re.search(r"\bno run\b", text_lower):
                result = "0"
                delivery_type = "runs"
            else:
                run_match = re.search(
                    r"(?:,\s*)?(\d+)\s+runs?\b", clean_text, re.I
                )
                result = run_match.group(1) if run_match else "?"
                delivery_type = "runs"

            innings_id = item.get("inningsId")
            timestamp = item.get("timestamp")
            delivery_id = (
                f"{innings_id}-{ball_metric}-{timestamp}"
                if timestamp is not None
                else f"{innings_id}-{ball_metric}-{clean_text}"
            )

            commentary.append({
                "type": "ball",
                "ball": str(ball_metric),
                "result": result,
                "delivery_type": delivery_type,
                "delivery_id": delivery_id,
                "is_legal_delivery": not (is_wide or is_no_ball),
                "event": event,
                "text": clean_text,
                "batsman": _as_mapping(item.get("batsmanDetails")).get("playerName"),
                "bowler": _as_mapping(item.get("bowlerDetails")).get("playerName"),
                "innings_id": innings_id,
                "timestamp": timestamp
            })

        return {
            "commentary": commentary,
            "miniscore": payload.get("miniscore"),
            "success": True
        }

    except Exception as e:
        logger.error(f"Commentary fetch failed for match {match_id}: {e}")
        return {
            "commentary": [],
            "miniscore": None,
            "success": False
        }

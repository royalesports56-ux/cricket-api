import json
import re
import random
import requests
import logging
from bs4 import BeautifulSoup
from .config import Config

logger = logging.getLogger(__name__)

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
        
        # Determine status
        lower_title = title.lower()
        if 'live' in lower_title:
            status = "Live"
        elif any(word in lower_title for word in ['won', 'complete', 'stumps', 'drawn', 'rain']):
            status = "Completed"
        else:
            status = "Upcoming"
        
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
    html = str(soup)
    html = html.replace(r'\"', '"')

    marker = '"scoreCard":'
    position = html.find(marker)

    if position == -1:
        logger.warning("Cricbuzz scoreCard data not found")
        return []

    try:
        data, _ = json.JSONDecoder().raw_decode(
            html[position + len(marker):]
        )
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, TypeError):
        logger.exception("Could not decode Cricbuzz scoreCard JSON")
        return []


def extract_match_data(soup):
    """Extract detailed match data from Cricbuzz embedded scorecard JSON."""
    innings_list = extract_scorecard_json(soup)

    html = str(soup).replace(r'\\"', '"').replace(r'\"', '"')
    header = {}

    marker = '"matchHeader":'
    position = html.find(marker)

    if position != -1:
        try:
            header, _ = json.JSONDecoder().raw_decode(
                html[position + len(marker):]
            )
        except (json.JSONDecodeError, TypeError):
            logger.exception("Could not decode Cricbuzz match header")

    team1_data = header.get("team1") or {}
    team2_data = header.get("team2") or {}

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
    for item in sorted(innings_list, key=lambda entry: entry.get("inningsId") or 0):
        score = item.get("scoreDetails", {}) or {}
        batting_team = item.get("batTeamDetails", {}) or {}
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
                item.get("timeScore") or 0,
                item.get("inningsId") or 0
            )
        )

    current_score = None
    run_rate = None

    if latest_innings:
        score = latest_innings.get("scoreDetails", {})
        batting_team = latest_innings.get("batTeamDetails", {})

        current_score = {
            "team": batting_team.get("batTeamName"),
            "runs": score.get("runs"),
            "wickets": score.get("wickets"),
            "overs": score.get("overs"),
            "innings": latest_innings.get("inningsId")
        }
        run_rate = score.get("runRate")

    batting = extract_batting(soup)
    bowling = extract_bowling(soup)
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

def extract_batting(soup):
    """Extract batsmen from the latest innings."""
    innings_list = extract_scorecard_json(soup)
    if not innings_list:
        return []

    latest = max(innings_list, key=lambda x: x.get("inningsId", 0))
    players = latest.get("batTeamDetails", {}).get("batsmenData", {})

    batting = []
    for player in players.values():
        if player.get("balls", 0) == 0 and not player.get("outDesc"):
            continue

        batting.append({
            "name": player.get("batName"),
            "runs": player.get("runs", 0),
            "balls": player.get("balls", 0),
            "fours": player.get("fours", 0),
            "sixes": player.get("sixes", 0),
            "sr": player.get("strikeRate", 0),
            "dismissal": player.get("outDesc", "")
        })

    return batting


def extract_bowling(soup):
    """Extract bowlers from the latest innings."""
    innings_list = extract_scorecard_json(soup)
    if not innings_list:
        return []

    latest = max(innings_list, key=lambda x: x.get("inningsId", 0))
    players = latest.get("bowlTeamDetails", {}).get("bowlersData", {})

    bowling = []
    for player in players.values():
        bowling.append({
            "name": player.get("bowlName"),
            "overs": player.get("overs", 0),
            "maidens": player.get("maidens", 0),
            "runs": player.get("runs", 0),
            "wickets": player.get("wickets", 0),
            "no_balls": player.get("no_balls", 0),
            "wides": player.get("wides", 0),
            "econ": player.get("economy", 0)
        })


    return bowling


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

        commentary = []

        for item in payload.get("matchCommentary", {}).values():
            comm_type = item.get("commType")
            ball_metric = item.get("ballMetric")

            if comm_type == "over-separator":
                commentary.append({
                    "type": "over-summary",
                    "over": (item.get("overSeparator") or {}).get("overNumber"),
                    "text": item.get("commText", "")
                })
                continue

            if comm_type != "commentary":
                continue

            raw_text = item.get("commText") or ""
            clean_text = BeautifulSoup(
                raw_text, "html.parser"
            ).get_text(" ", strip=True)

            if ball_metric is None:
                commentary.append({
                    "type": "info",
                    "text": clean_text,
                    "event": item.get("event") or [],
                    "timestamp": item.get("timestamp")
                })
                continue

            event = item.get("event") or []
            event_names = [str(value).lower() for value in event]
            text_lower = clean_text.lower()

            is_wicket = (
                "wicket" in event_names
                or bool(re.search(r"\b(wicket|run out|stumped|lbw|caught|bowled)\b", text_lower))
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
                    r",\s*(\d+)\s+runs?\b", clean_text, re.I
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
                "batsman": (item.get("batsmanDetails") or {}).get("playerName"),
                "bowler": (item.get("bowlerDetails") or {}).get("playerName"),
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

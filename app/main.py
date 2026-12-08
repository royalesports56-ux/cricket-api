import logging
import time
from flask import Flask, jsonify, request
from flask_cors import CORS

from .config import Config
from .utils import setup_logging, success_response, error_response, json_error_response
from . import database

# Setup logging
setup_logging()
logger = logging.getLogger(__name__)

def _read_match_data(match_id):
    """Combine the latest live snapshot with stored match metadata."""
    match = database.get_match(match_id)
    if match is None:
        return None

    match_data = match.get("match_data")
    data = dict(match_data) if isinstance(match_data, dict) else {}
    snapshot = database.get_latest_snapshot(match_id, "live")
    if isinstance(snapshot, dict):
        data.update(snapshot)

    data["match_id"] = match_id
    data["title"] = data.get("title") or match.get("title")
    data["status"] = match.get("status") or data.get("status")
    data["start_time"] = data.get("start_time") or match.get("start_time")
    return data


def _database_unavailable():
    logger.exception("Could not read centrally stored cricket data")
    return error_response(
        503,
        "DATABASE_UNAVAILABLE",
        "Stored cricket data is temporarily unavailable"
    )


def _legacy_score_payload(data):
    batting = data.get("batting", [])
    bowling = data.get("bowling", [])
    batter_one = batting[0] if len(batting) > 0 else {}
    batter_two = batting[1] if len(batting) > 1 else {}
    bowler_one = bowling[0] if len(bowling) > 0 else {}
    bowler_two = bowling[1] if len(bowling) > 1 else {}

    current = data.get("current_score") or {}
    livescore = (
        f"{current.get('team', '')} {current.get('runs', 0)}-"
        f"{current.get('wickets', 0)} ({current.get('overs', 0)})"
        if current else "Data Not Found"
    )
    run_rate = data.get("run_rate")

    return {
        "title": data.get("title", "Data Not Found"),
        "update": data.get("status", "Data Not Found"),
        "livescore": livescore,
        "runrate": f"CRR: {run_rate}" if run_rate is not None else "Data Not Found",
        "batterone": batter_one.get("name", "Data Not Found"),
        "batsmanonerun": str(batter_one.get("runs", "Data Not Found")),
        "batsmanoneball": (
            f"({batter_one.get('balls')})"
            if batter_one.get("balls") is not None else "Data Not Found"
        ),
        "batsmanonesr": str(batter_one.get("sr", "Data Not Found")),
        "battertwo": batter_two.get("name", "Data Not Found"),
        "batsmantworun": str(batter_two.get("runs", "Data Not Found")),
        "batsmantwoball": (
            f"({batter_two.get('balls')})"
            if batter_two.get("balls") is not None else "Data Not Found"
        ),
        "batsmantwosr": str(batter_two.get("sr", "Data Not Found")),
        "bowlerone": bowler_one.get("name", "Data Not Found"),
        "bowleroneover": str(bowler_one.get("overs", "Data Not Found")),
        "bowleronerun": str(bowler_one.get("runs", "Data Not Found")),
        "bowleronewickers": str(bowler_one.get("wickets", "Data Not Found")),
        "bowleroneeconomy": str(bowler_one.get("econ", "Data Not Found")),
        "bowlertwo": bowler_two.get("name", "Data Not Found"),
        "bowlertwoover": str(bowler_two.get("overs", "Data Not Found")),
        "bowlertworun": str(bowler_two.get("runs", "Data Not Found")),
        "bowlertwowickers": str(bowler_two.get("wickets", "Data Not Found")),
        "bowlertwoeconomy": str(bowler_two.get("econ", "Data Not Found"))
    }

def create_app():
    app = Flask(__name__)
    app.config.from_object(Config)
    CORS(app, origins=Config.CORS_ORIGINS)

    @app.route('/')
    def home():
        return success_response({
            'api_name': 'Cricket API',
            'version': Config.API_VERSION,
            'endpoints': [
                '/health',
                '/collector-health',
                '/live-matches',
                '/matches/{id}/live',
                '/matches/{id}/commentary',
                '/matches/{id}/score',
                '/score?id={id} (legacy)',
                '/score/live?id={id} (legacy)'
            ]
        }, message='Cricket API - Serves centrally collected data')

    @app.route('/health')
    def health():
        try:
            database_connected = database.check_database()
        except Exception:
            logger.warning("Database health check failed", exc_info=True)
            database_connected = False
        return success_response({
            'status': 'ok' if database_connected else 'degraded',
            'uptime': int(time.time() - Config.START_TIME),
            'version': Config.API_VERSION,
            'timestamp': int(time.time()),
            'database_connected': database_connected
        })

    @app.route('/collector-health')
    def collector_health():
        try:
            database_connected = database.check_database()
            status = database.get_collector_state("collector_status") or {}
        except Exception:
            return _database_unavailable()
        if not isinstance(status, dict):
            status = {}

        last_success = status.get("last_success_at")
        last_match_success = status.get("last_match_collection_success_at")
        freshness = (
            max(0, int(time.time()) - int(last_match_success))
            if last_match_success is not None else None
        )
        return success_response({
            "database_connected": database_connected,
            "last_success_at": last_success,
            "last_match_collection_success_at": last_match_success,
            "last_cycle_started_at": status.get("last_cycle_started_at"),
            "last_cycle_duration_seconds": status.get("duration_seconds"),
            "data_freshness_seconds": freshness,
            "matches_discovered": status.get("matches_discovered", 0),
            "matches_attempted": status.get("matches_attempted", 0),
            "matches_collected": status.get("matches_collected", 0),
            "matches_failed": status.get("matches_failed", 0),
            "last_error": status.get("last_error"),
            "last_error_at": status.get("last_error_at"),
        })

    @app.route('/live-matches', methods=['GET'])
    def live_matches():
        """Return the latest centrally collected match listing."""
        try:
            limit = int(request.args.get("limit", 100))
            offset = int(request.args.get("offset", 0))
            if limit < 1 or limit > 500 or offset < 0 or offset > 10_000:
                raise ValueError
            matches = database.get_current_matches(limit, offset)
        except ValueError:
            return error_response(
                400,
                "INVALID_PAGINATION",
                "limit must be 1-500 and offset must be 0-10000"
            )
        except Exception:
            return _database_unavailable()

        clean_matches = []
        for match in matches:
            data = match.get("match_data")
            data = data if isinstance(data, dict) else {}
            clean_matches.append({
                "id": match["match_id"],
                "teams": data.get("teams", []),
                "team_details": data.get("team_details", []),
                "title": match.get("title"),
                "status": match.get("status"),
                "start_time": match.get("start_time")
            })
        return success_response({"matches": clean_matches})

    @app.route('/matches/<int:match_id>/live', methods=['GET'])
    def match_live(match_id):
        """Return a stored live score and scorecard for one match."""
        try:
            data = _read_match_data(match_id)
        except Exception:
            return _database_unavailable()

        if not data or not data.get("title"):
            return error_response(
                404,
                "MATCH_NOT_FOUND",
                f"No match found with id {match_id}"
            )

        response_data = {
            "match_id": match_id,
            "title": data["title"],
            "teams": data.get("teams", []),
            "team_details": data.get("team_details", []),
            "status": data.get("status"),
            "start_time": data.get("start_time"),
            "current_score": data.get("current_score"),
            "innings": data.get("innings", []),
            "innings_scorecards": data.get("innings_scorecards", []),
            "run_rate": data.get("run_rate"),
            "batting": data.get("batting", []),
            "bowling": data.get("bowling", [])
        }
        return success_response(response_data)

    @app.route('/matches/<int:match_id>/commentary', methods=['GET'])
    def match_commentary(match_id):
        try:
            match = database.get_match(match_id)
            if match is None:
                return error_response(
                    404,
                    "MATCH_NOT_FOUND",
                    f"No match found with id {match_id}"
                )
            commentary = database.get_latest_commentary(match_id)
            miniscore = database.get_latest_snapshot(match_id, "miniscore")
        except Exception:
            return _database_unavailable()

        return success_response({
            "match_id": match_id,
            "commentary": commentary,
            "miniscore": miniscore
        })

    @app.route('/matches/<int:match_id>/score', methods=['GET'])
    def match_score(match_id):
        """Return detailed scorecard for a specific match."""
        return match_live(match_id)

    # Legacy endpoints
    @app.route('/score', methods=['GET'])
    def score_legacy():
        match_id = request.args.get('id', '')
        if not match_id:
            return json_error_response()

        try:
            match_id_int = int(match_id)
        except ValueError:
            return json_error_response()

        try:
            data = _read_match_data(match_id_int)
        except Exception:
            return _database_unavailable()
        if not data or not data.get("title"):
            return json_error_response()
        return jsonify(_legacy_score_payload(data))

    @app.route('/score/live', methods=['GET'])
    def live_legacy():
        match_id = request.args.get('id', '')
        if not match_id:
            return json_error_response()
            
        try:
            int(match_id)
        except ValueError:
            return json_error_response()

        resp = score_legacy()
        if isinstance(resp, tuple):
            return resp
        data = resp.get_json()
        
        if data.get('title') != 'Data Not Found':
            return jsonify({
                'success': 'true',
                'livescore': {
                    'title': data['title'],
                    'update': data['update'],
                    'current': data['livescore'],
                    'runrate': data['runrate'],
                    'batsman': data['batterone'],
                    'batsmanrun': data['batsmanonerun'],
                    'ballsfaced': data['batsmanoneball'],
                    'sr': data['batsmanonesr'],
                    'batsmantwo': data['battertwo'],
                    'batsmantworun': data['batsmantworun'],
                    'batsmantwoballfaced': data['batsmantwoball'],
                    'batsmantwosr': data['batsmantwosr'],
                    'bowler': data['bowlerone'],
                    'bowlerover': data['bowleroneover'],
                    'bowlerruns': data['bowleronerun'],
                    'bowlerwickets': data['bowleronewickers'],
                    'bowlereconomy': data['bowleroneeconomy'],
                    'bowlertwo': data['bowlertwo'],
                    'bowlertwoover': data['bowlertwoover'],
                    'bowlertworuns': data['bowlertworun'],
                    'bowlertwowickets': data['bowlertwowickers'],
                    'bowlertwoeconomy': data['bowlertwoeconomy']
                }
            })
        else:
            return jsonify({'success': 'false', 'livescore': {}})

    @app.errorhandler(404)
    def not_found(e):
        return error_response(404, 'NOT_FOUND', 'Endpoint not found')

    @app.errorhandler(500)
    def internal_error(e):
        logger.error(f"Internal server error: {e}")
        return error_response(500, 'INTERNAL_ERROR', 'An unexpected error occurred')

    return app

if __name__ == '__main__':
    app = create_app()
    app.run(host=Config.HOST, port=Config.PORT, debug=True)
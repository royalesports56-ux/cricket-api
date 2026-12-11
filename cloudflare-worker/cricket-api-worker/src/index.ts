import {
  fetchLiveMatches,
  fetchMatchLive,
  fetchMatchCommentary,
} from "./collector";

interface Env {
  cricket_db: D1Database;
}

const corsHeaders = {
  "Access-Control-Allow-Origin": "*",
  "Access-Control-Allow-Methods": "GET, OPTIONS",
  "Access-Control-Allow-Headers": "Content-Type",
};

function json(data: unknown, status = 200): Response {
  return Response.json(data, {
    status,
    headers: corsHeaders,
  });
}

function parseJSON(value: string | null, fallback: unknown = null): unknown {
  if (!value) return fallback;
  try {
    return JSON.parse(value);
  } catch {
    return fallback;
  }
}

async function saveMatch(env: Env, match: any): Promise<void> {
  await env.cricket_db.prepare(`
    INSERT INTO matches (
      match_id, title, teams_json, team_details_json,
      status, state, start_time, updated_at
    )
    VALUES (?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
    ON CONFLICT(match_id) DO UPDATE SET
      title = excluded.title,
      teams_json = excluded.teams_json,
      team_details_json = excluded.team_details_json,
      status = excluded.status,
      state = excluded.state,
      start_time = excluded.start_time,
      updated_at = CURRENT_TIMESTAMP
  `).bind(
    String(match.id || match.match_id),
    match.title || null,
    JSON.stringify(match.teams || []),
    JSON.stringify(match.team_details || []),
    match.status || "Unknown",
    match.state || null,
    match.start_time || null,
  ).run();
}

async function runCollector(env: Env): Promise<void> {
  const startedAt = new Date().toISOString();

  const MAX_SCORE_MATCHES = 42;
  const MAX_COMMENTARY_MATCHES = 5;
  const SCORE_CONCURRENCY = 4;

  const isKnownLive = (status: string): boolean =>
    /\blive\b|\bin progress\b|\bneed \d+ runs?\b|\bstumps\b|\brain\b|\binnings break\b|\blunch\b|\btea\b|\bdinner\b|\bbad light\b/i.test(status);

  await env.cricket_db.prepare(`
    INSERT INTO collector_state (collector_name, last_run, updated_at)
    VALUES ('cricbuzz', ?, CURRENT_TIMESTAMP)
    ON CONFLICT(collector_name) DO UPDATE SET
      last_run = excluded.last_run,
      updated_at = CURRENT_TIMESTAMP
  `).bind(startedAt).run();

  try {
    const matches = await fetchLiveMatches();

    const existingResult = await env.cricket_db.prepare(`
      SELECT match_id, status, state, updated_at FROM matches
    `).all<{
      match_id: string;
      status: string | null;
      state: string | null;
      updated_at: string | null;
    }>();

    const existingById = new Map(
      existingResult.results.map((row) => [String(row.match_id), row])
    );

    const orderedMatches = [...matches].sort((a, b) => {
      const oldA = existingById.get(String(a.id));
      const oldB = existingById.get(String(b.id));

      const liveA = isKnownLive([
        a.status, a.state, oldA?.status, oldA?.state,
      ].filter(Boolean).join(" "));

      const liveB = isKnownLive([
        b.status, b.state, oldB?.status, oldB?.state,
      ].filter(Boolean).join(" "));

      if (liveA !== liveB) return liveA ? -1 : 1;

      const timeA = Date.parse(oldA?.updated_at || "") || 0;
      const timeB = Date.parse(oldB?.updated_at || "") || 0;

      return timeA - timeB;
    });

    const selectedMatches = orderedMatches.slice(0, MAX_SCORE_MATCHES);

    let collected = 0;
    let failed = 0;
    let liveDetected = 0;
    let commentarySaved = 0;
    let commentaryEmpty = 0;
    let commentaryFailed = 0;

    const liveMatchIds: string[] = [];

    // Save newly discovered matches without overwriting existing records.
    for (const listedMatch of matches) {
      const matchId = String(listedMatch.id);

      if (!existingById.has(matchId)) {
        try {
          await saveMatch(env, listedMatch);
        } catch (error) {
          console.error(`Initial match save failed for ${matchId}:`, error);
        }
      }
    }

    // Process scorecards with limited concurrency.
    let nextIndex = 0;

    const scoreWorker = async (): Promise<void> => {
      while (true) {
        const index = nextIndex++;

        if (index >= selectedMatches.length) return;

        const listedMatch = selectedMatches[index];
        const matchId = String(listedMatch.id);
        const previous = existingById.get(matchId);

        try {
          await saveMatch(env, {
            ...listedMatch,
            status: previous?.status || listedMatch.status,
            state: previous?.state || listedMatch.state,
          });

          const liveData = await fetchMatchLive(matchId);

          const freshStatus = String(liveData.status || "").trim();
          const freshState = String(liveData.state || "").trim();

          const statusUnavailable =
            !freshStatus ||
            /^(unknown|match status unavailable)$/i.test(freshStatus);

          const resolvedStatus = statusUnavailable
            ? (listedMatch.status || previous?.status || "Unknown")
            : freshStatus;

          const resolvedState =
            freshState ||
            listedMatch.state ||
            previous?.state ||
            null;

          const matchRecord = {
            ...listedMatch,
            ...liveData,
            id: matchId,
            title: liveData.title || listedMatch.title,
            status: resolvedStatus,
            state: resolvedState,
          };

          await saveMatch(env, matchRecord);

          await env.cricket_db.prepare(`
            INSERT INTO match_snapshots (match_id, payload_json)
            VALUES (?, ?)
          `).bind(matchId, JSON.stringify(liveData)).run();

          await env.cricket_db.prepare(`
            DELETE FROM match_snapshots
            WHERE match_id = ?
            AND id NOT IN (
              SELECT id FROM match_snapshots
              WHERE match_id = ?
              ORDER BY id DESC LIMIT 3
            )
          `).bind(matchId, matchId).run();

          collected++;

          if (isKnownLive(`${resolvedStatus} ${resolvedState || ""}`)) {
            liveDetected++;
            liveMatchIds.push(matchId);
          }
        } catch (error) {
          console.error(`Score collection failed for ${matchId}:`, error);
          failed++;
        }
      }
    };

    const workerCount = Math.min(
      SCORE_CONCURRENCY,
      selectedMatches.length
    );

    await Promise.all(
      Array.from({ length: workerCount }, () => scoreWorker())
    );

    // Fetch commentary separately, only for a limited number of live matches.
    for (const matchId of liveMatchIds.slice(0, MAX_COMMENTARY_MATCHES)) {
      try {
        const commentaryData = await fetchMatchCommentary(matchId);

        const entries = Array.isArray(commentaryData.commentary)
          ? commentaryData.commentary.length
          : 0;

        if (entries === 0) {
          commentaryEmpty++;
          console.log(`Commentary empty for ${matchId}`);
          continue;
        }

        await env.cricket_db.prepare(`
          INSERT INTO commentary (match_id, payload_json)
          VALUES (?, ?)
        `).bind(
          matchId,
          JSON.stringify({
            match_id: matchId,
            ...commentaryData,
          })
        ).run();

        await env.cricket_db.prepare(`
          DELETE FROM commentary
          WHERE match_id = ?
          AND id NOT IN (
            SELECT id FROM commentary
            WHERE match_id = ?
            ORDER BY id DESC LIMIT 3
          )
        `).bind(matchId, matchId).run();

        commentarySaved++;
      } catch (error) {
        commentaryFailed++;
        console.error(`Commentary collection failed for ${matchId}:`, error);
      }
    }

    await env.cricket_db.prepare(`
      INSERT INTO collector_state (
        collector_name, last_run, last_success, last_error, updated_at
      )
      VALUES ('cricbuzz', ?, ?, NULL, CURRENT_TIMESTAMP)
      ON CONFLICT(collector_name) DO UPDATE SET
        last_run = excluded.last_run,
        last_success = excluded.last_success,
        last_error = NULL,
        updated_at = CURRENT_TIMESTAMP
    `).bind(startedAt, new Date().toISOString()).run();

    console.log(
      `Collector finished: ${matches.length} matches found, ` +
      `${selectedMatches.length} selected, ${collected} scores saved, ` +
      `${failed} score failures, ${liveDetected} live detected, ` +
      `${commentarySaved} commentary saved, ${commentaryEmpty} empty, ` +
      `${commentaryFailed} commentary failures`
    );
  } catch (error) {
    const message = error instanceof Error ? error.message : "Unknown error";

    await env.cricket_db.prepare(`
      INSERT INTO collector_state (
        collector_name, last_run, last_error, updated_at
      )
      VALUES ('cricbuzz', ?, ?, CURRENT_TIMESTAMP)
      ON CONFLICT(collector_name) DO UPDATE SET
        last_run = excluded.last_run,
        last_error = excluded.last_error,
        updated_at = CURRENT_TIMESTAMP
    `).bind(startedAt, message).run();

    console.error("Collector failed:", message);
    throw error;
  }
}

export default {
  async scheduled(
    _controller: ScheduledController,
    env: Env,
    ctx: ExecutionContext,
  ): Promise<void> {
    ctx.waitUntil(runCollector(env));
  },

  async fetch(request: Request, env: Env): Promise<Response> {
    const url = new URL(request.url);
    const path = url.pathname;

    if (request.method === "OPTIONS") {
      return new Response(null, { headers: corsHeaders });
    }

    if (request.method !== "GET") {
      return json({
        success: false,
        code: 405,
        message: "Method not allowed",
      }, 405);
    }

    try {
      if (path === "/") {
        return json({
          success: true,
          message: "Cricket API - Cloudflare Worker",
          version: "v1.0.0",
          endpoints: [
            "/health",
            "/live-matches",
            "/matches/{id}/live",
            "/matches/{id}/commentary",
            "/matches/{id}/score",
          ],
        });
      }

      if (path === "/health") {
        const result = await env.cricket_db
          .prepare("SELECT 1 AS connected")
          .first<{ connected: number }>();

        return json({
          success: true,
          message: "Cricket API is healthy",
          database: result?.connected === 1 ? "connected" : "disconnected",
          version: "v1.0.0",
        });
      }

      if (path === "/live-matches") {
        const result = await env.cricket_db.prepare(`
          SELECT match_id, title, teams_json, team_details_json,
                 status, state, start_time, updated_at
          FROM matches
          ORDER BY updated_at DESC
        `).all();

        const matches = (result.results || []).map(
          (row: Record<string, unknown>) => ({
            id: row.match_id,
            match_id: row.match_id,
            title: row.title,
            teams: parseJSON(row.teams_json as string | null, []),
            team_details: parseJSON(
              row.team_details_json as string | null, []
            ),
            status: row.status,
            state: row.state,
            start_time: row.start_time,
            updated_at: row.updated_at,
          })
        );

        return json({
          success: true,
          code: 200,
          data: { matches },
          message: "Matches loaded from database",
        });
      }

      const matchRoute = path.match(
        /^\/matches\/([^/]+)\/(live|score|commentary)$/
      );

      if (matchRoute) {
        const matchId = decodeURIComponent(matchRoute[1]);
        const endpoint = matchRoute[2];

        if (endpoint === "live" || endpoint === "score") {
          const snapshot = await env.cricket_db.prepare(`
            SELECT payload_json, fetched_at
            FROM match_snapshots
            WHERE match_id = ?
            ORDER BY id DESC
            LIMIT 1
          `).bind(matchId).first<{
            payload_json: string;
            fetched_at: string;
          }>();

          if (!snapshot) {
            return json({
              success: false,
              code: 404,
              message: "Match data not available yet",
              match_id: matchId,
            }, 404);
          }

          return json({
            success: true,
            code: 200,
            data: parseJSON(snapshot.payload_json, {}),
            fetched_at: snapshot.fetched_at,
          });
        }

        const latest = await env.cricket_db.prepare(`
          SELECT payload_json, fetched_at
          FROM commentary
          WHERE match_id = ?
          ORDER BY id DESC
          LIMIT 1
        `).bind(matchId).first<{
          payload_json: string;
          fetched_at: string;
        }>();

        if (!latest) {
          return json({
            success: false,
            code: 404,
            message: "Commentary not available yet",
            match_id: matchId,
            data: { commentary: [], miniscore: null },
          }, 404);
        }

        return json({
          success: true,
          code: 200,
          data: parseJSON(latest.payload_json, {}),
          fetched_at: latest.fetched_at,
        });
      }

      return json({
        success: false,
        code: 404,
        message: "Endpoint not found",
      }, 404);

    } catch (error) {
      return json({
        success: false,
        code: 500,
        message: "Internal server error",
        error: error instanceof Error ? error.message : "Unknown error",
      }, 500);
    }
  },
} satisfies ExportedHandler<Env>;

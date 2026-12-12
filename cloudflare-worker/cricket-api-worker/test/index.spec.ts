import { beforeAll, afterAll, describe, expect, it } from "vitest";
import { env, createExecutionContext, waitOnExecutionContext } from "cloudflare:test";
import worker from "../src";

const TEST_MATCH_ID = "__vitest_cricket_api_fixture__";

async function callApi(path: string, method = "GET") {
  const ctx = createExecutionContext();
  const response = await worker.fetch(
    new Request(`http://localhost${path}`, { method }),
    env,
    ctx
  );
  await waitOnExecutionContext(ctx);
  return response;
}

async function prepareTestDatabase() {
  await env.cricket_db.prepare(`
    CREATE TABLE IF NOT EXISTS matches (
      match_id TEXT PRIMARY KEY,
      title TEXT,
      teams_json TEXT,
      team_details_json TEXT,
      status TEXT,
      state TEXT,
      start_time TEXT,
      updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
  `).run();

  await env.cricket_db.prepare(`
    CREATE TABLE IF NOT EXISTS match_snapshots (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      match_id TEXT NOT NULL,
      payload_json TEXT NOT NULL,
      fetched_at TEXT DEFAULT CURRENT_TIMESTAMP,
      FOREIGN KEY (match_id) REFERENCES matches(match_id)
    )
  `).run();

  await env.cricket_db.prepare(`
    CREATE TABLE IF NOT EXISTS commentary (
      id INTEGER PRIMARY KEY AUTOINCREMENT,
      match_id TEXT NOT NULL,
      payload_json TEXT NOT NULL,
      fetched_at TEXT DEFAULT CURRENT_TIMESTAMP,
      FOREIGN KEY (match_id) REFERENCES matches(match_id)
    )
  `).run();

  await env.cricket_db.prepare(`
    CREATE TABLE IF NOT EXISTS collector_state (
      collector_name TEXT PRIMARY KEY,
      last_run TEXT,
      last_success TEXT,
      last_error TEXT,
      updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    )
  `).run();

  await env.cricket_db.prepare(`
    INSERT OR REPLACE INTO matches
    (match_id, title, teams_json, team_details_json, status, state)
    VALUES (?, ?, ?, ?, ?, ?)
  `).bind(
    TEST_MATCH_ID,
    "Test Team A vs Test Team B",
    '["Test Team A","Test Team B"]',
    "[]",
    "Live",
    "In Progress"
  ).run();

  await env.cricket_db.prepare(`
    INSERT INTO match_snapshots (match_id, payload_json)
    VALUES (?, ?)
  `).bind(
    TEST_MATCH_ID,
    JSON.stringify({ current_score: "100/2", innings: [] })
  ).run();

  await env.cricket_db.prepare(`
    INSERT INTO commentary (match_id, payload_json)
    VALUES (?, ?)
  `).bind(
    TEST_MATCH_ID,
    JSON.stringify({ commentary: [], miniscore: null })
  ).run();
}

async function cleanupTestDatabase() {
  await env.cricket_db.prepare(
    "DELETE FROM commentary WHERE match_id = ?"
  ).bind(TEST_MATCH_ID).run();

  await env.cricket_db.prepare(
    "DELETE FROM match_snapshots WHERE match_id = ?"
  ).bind(TEST_MATCH_ID).run();

  await env.cricket_db.prepare(
    "DELETE FROM matches WHERE match_id = ?"
  ).bind(TEST_MATCH_ID).run();
}

beforeAll(async () => {
  await prepareTestDatabase();
});

afterAll(async () => {
  await cleanupTestDatabase();
});

describe("Cricket API Worker routes", () => {
  it("GET / returns API information", async () => {
    const response = await callApi("/");
    expect(response.status).toBe(200);

    const body = await response.json() as Record<string, unknown>;
    expect(body).toHaveProperty("success", true);
  });

  it("GET /health checks database connection", async () => {
    const response = await callApi("/health");
    expect(response.status).toBe(200);

    const body = await response.json() as Record<string, unknown>;
    expect(body).toHaveProperty("success", true);
  });

  it("GET /live-matches returns a matches array", async () => {
    const response = await callApi("/live-matches");
    expect(response.status).toBe(200);

    const body = await response.json() as {
      success: boolean;
      data: { matches: unknown[] };
    };

    expect(body.success).toBe(true);
    expect(Array.isArray(body.data.matches)).toBe(true);
    expect(body.data.matches.length).toBeGreaterThan(0);
  });

  it("GET /matches/:id/live returns saved score data", async () => {
    const response = await callApi(`/matches/${TEST_MATCH_ID}/live`);
    expect(response.status).toBe(200);

    const body = await response.json() as {
      success: boolean;
      data: { current_score: string };
    };

    expect(body.success).toBe(true);
    expect(body.data.current_score).toBe("100/2");
  });

  it("GET /matches/:id/score returns saved score data", async () => {
    const response = await callApi(`/matches/${TEST_MATCH_ID}/score`);
    expect(response.status).toBe(200);

    const body = await response.json() as {
      success: boolean;
      data: { current_score: string };
    };

    expect(body.success).toBe(true);
    expect(body.data.current_score).toBe("100/2");
  });

  it("GET /matches/:id/commentary returns saved commentary", async () => {
    const response = await callApi(`/matches/${TEST_MATCH_ID}/commentary`);
    expect(response.status).toBe(200);

    const body = await response.json() as {
      success: boolean;
      data: { commentary: unknown[] };
    };

    expect(body.success).toBe(true);
    expect(Array.isArray(body.data.commentary)).toBe(true);
  });

  it("returns 404 for an unknown endpoint", async () => {
    const response = await callApi("/unknown-test-route");
    expect(response.status).toBe(404);
  });

  it("returns 404 when score data is missing", async () => {
    const response = await callApi("/matches/__missing_test_match__/live");
    expect(response.status).toBe(404);
  });

  it("returns 404 when commentary data is missing", async () => {
    const response = await callApi("/matches/__missing_test_match__/commentary");
    expect(response.status).toBe(404);
  });

  it("supports CORS OPTIONS requests", async () => {
    const response = await callApi("/live-matches", "OPTIONS");
    expect(response.status).toBe(200);
    expect(response.headers.get("Access-Control-Allow-Origin")).toBe("*");
  });

  it("rejects unsupported HTTP methods", async () => {
    const response = await callApi("/live-matches", "POST");
    expect(response.status).toBe(405);
  });
});

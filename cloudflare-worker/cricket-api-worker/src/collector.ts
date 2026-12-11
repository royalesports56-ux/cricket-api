export interface CollectedMatch {
  id: string;
  title: string;
  teams: string[];
  team_details: Array<{
    id: string | null;
    name: string;
    short_name: string | null;
    logo: string | null;
  }>;
  status: string;
  state: string | null;
  start_time: string | null;
}

const CRICBUZZ = "https://www.cricbuzz.com";

function cleanTeamName(name: string): string {
  return name
    .replace(/\s+/g, " ")
    .trim();
}

function cleanTitle(value: string): string {
  return value
    .replace(/^(WATCH NOW|T20I|ODI|Test|FC|T20|OD)\s*/i, "")
    .replace(/([A-Za-z]+)\1/g, "$1")
    .replace(/\s+/g, " ")
    .trim();
}

export function extractTeams(title: string): string[] {
  const vs = title.match(/([A-Za-z][A-Za-z0-9'&.\s-]*?)\s+vs\.?\s+([A-Za-z][A-Za-z0-9'&.\s-]*?)(?=,\s|$)/i);

  if (vs) {
    return [
      cleanTeamName(vs[1]),
      cleanTeamName(vs[2].split(",")[0]),
    ].slice(0, 2);
  }

  const teamMap: Record<string, string> = {
    IND: "India",
    NZ: "New Zealand",
    AUS: "Australia",
    ENG: "England",
    SA: "South Africa",
    PAK: "Pakistan",
    SL: "Sri Lanka",
    WI: "West Indies",
    BAN: "Bangladesh",
    ZIM: "Zimbabwe",
    AFG: "Afghanistan",
    IRE: "Ireland",
  };

  const found: string[] = [];

  for (const [code, name] of Object.entries(teamMap)) {
    if (new RegExp(`\\b${code}\\b`, "i").test(title)) {
      found.push(name);
    }
    if (found.length === 2) break;
  }

  return found;
}

export function classifyStatus(title: string): string {
  const value = title.toLowerCase();

  if (/\b(won|complete|completed|drawn|abandoned|no result|cancelled|canceled)\b/.test(value)) {
    return "Completed";
  }

  if (/\blive\b|\bin progress\b|\bneed \d+ runs?\b|\bstumps\b|\brain\b|\binnings break\b|\blunch\b|\btea\b|\bdinner\b|\bbad light\b/.test(value)) {
    return "Live";
  }

  return "Upcoming";
}

export async function fetchLiveMatches(): Promise<CollectedMatch[]> {
  const response = await fetch(`${CRICBUZZ}/`, {
    headers: {
      "User-Agent": "Mozilla/5.0 (compatible; CricketApp/1.0)",
      "Accept": "text/html,application/xhtml+xml",
      "Accept-Language": "en-US,en;q=0.9",
    },
    signal: AbortSignal.timeout(15000),
  });

  if (!response.ok) {
    throw new Error(`Cricbuzz homepage returned HTTP ${response.status}`);
  }

  const html = await response.text();
  const matches = new Map<string, CollectedMatch>();

  const anchorPattern = /<a\b([^>]*?)href=["']([^"']*\/live-cricket-scores\/(\d+)[^"']*)["']([^>]*)>([\s\S]*?)<\/a>/gi;

  for (const match of html.matchAll(anchorPattern)) {
    const id = match[3];
    const attributes = `${match[1]} ${match[4]}`;
    const titleAttribute = attributes.match(/\btitle=["']([^"']+)["']/i)?.[1];

    const anchorText = match[5]
      .replace(/<[^>]*>/g, " ")
      .replace(/&nbsp;|&#160;/gi, " ")
      .replace(/&amp;/gi, "&")
      .replace(/&#39;|&apos;/gi, "'")
      .replace(/&quot;/gi, '"')
      .replace(/&lt;/gi, "<")
      .replace(/&gt;/gi, ">");

    const titleCandidates = [titleAttribute, anchorText]
      .filter((value): value is string => typeof value === "string" && Boolean(value.trim()))
      .map((value) =>
        cleanTitle(
          value
            .replace(/&amp;/gi, "&")
            .replace(/&quot;/gi, '"')
            .trim()
        )
      );

    const title =
      titleCandidates.find((candidate) => extractTeams(candidate).length === 2) ||
      titleCandidates[0] ||
      "";

    if (!id || !title) continue;

    const teams = extractTeams(title);

    matches.set(id, {
      id,
      title,
      teams,
      team_details: [],
      status: classifyStatus(title),
      state: null,
      start_time: null,
    });
  }

  return Array.from(matches.values());
}

// Extract an embedded JSON object or array safely.
function decodeNextFlightData(html: string): string {
  const chunks: string[] = [];
  const pattern = /self\.__next_f\.push\(\[1,("(?:\\.|[^"\\])*")\]\)/g;

  let match: RegExpExecArray | null;

  while ((match = pattern.exec(html)) !== null) {
    try {
      chunks.push(JSON.parse(match[1]));
    } catch {
      // Ignore malformed Flight chunks.
    }
  }

  return chunks.join("");
}

function extractEmbeddedJSON(html: string, marker: string): any {
  const decoded = decodeNextFlightData(html);
  const source = decoded.includes(marker) ? decoded : html;

  const position = source.indexOf(marker);
  if (position < 0) return null;

  const next = source
    .slice(position + marker.length)
    .match(/[\[{]/);

  if (!next || next.index === undefined) return null;

  const start = position + marker.length + next.index;
  const opening = source[start];
  const closing = opening === "{" ? "}" : "]";
  let depth = 0;
  let inString = false;
  let escaped = false;

  for (let i = start; i < source.length; i++) {
    const char = source[i];

    if (inString) {
      if (escaped) escaped = false;
      else if (char === "\\") escaped = true;
      else if (char === '"') inString = false;
      continue;
    }

    if (char === '"') {
      inString = true;
    } else if (char === opening || char === (opening === "{" ? "[" : "{")) {
      depth++;
    } else if (char === closing || char === (closing === "}" ? "]" : "}")) {
      depth--;

      if (depth === 0) {
        try {
          return JSON.parse(source.slice(start, i + 1));
        } catch {
          return null;
        }
      }
    }
  }

  return null;
}

function getLatestInnings(innings: any[]): any | null {
  if (!innings.length) return null;

  return [...innings].sort((a, b) =>
    (Number(b.timeScore) || 0) - (Number(a.timeScore) || 0) ||
    (Number(b.inningsId) || 0) - (Number(a.inningsId) || 0)
  )[0];
}

function normalizeBatting(latest: any): any[] {
  const players = latest?.batTeamDetails?.batsmenData || {};

  return Object.values(players)
    .filter((player: any) => Number(player.balls || 0) > 0 || player.outDesc)
    .map((player: any) => ({
      name: player.batName || null,
      runs: player.runs || 0,
      balls: player.balls || 0,
      fours: player.fours || 0,
      sixes: player.sixes || 0,
      sr: player.strikeRate || 0,
      dismissal: player.outDesc || "",
    }));
}

function normalizeBowling(latest: any): any[] {
  const players = latest?.bowlTeamDetails?.bowlersData || {};

  return Object.values(players).map((player: any) => ({
    name: player.bowlName || null,
    overs: player.overs || 0,
    maidens: player.maidens || 0,
    runs: player.runs || 0,
    wickets: player.wickets || 0,
    no_balls: player.no_balls || 0,
    wides: player.wides || 0,
    econ: player.economy || 0,
  }));
}

export async function fetchMatchLive(matchId: string): Promise<any> {
  const response = await fetch(
    `${CRICBUZZ}/live-cricket-scorecard/${encodeURIComponent(matchId)}`,
    {
      headers: {
        "User-Agent": "Mozilla/5.0 (compatible; CricketApp/1.0)",
        "Accept": "text/html,application/xhtml+xml",
      },
      signal: AbortSignal.timeout(15000),
    }
  );

  if (!response.ok) {
    throw new Error(`Match ${matchId}: HTTP ${response.status}`);
  }

  const html = await response.text();

  // Cricbuzz embeds these structures in its page HTML.
  const inningsData = extractEmbeddedJSON(html, '"scoreCard":') || [];
  const header = extractEmbeddedJSON(html, '"matchHeader":') || {};

  if (!header.team1?.name && !header.team2?.name) {
    throw new Error(`Match ${matchId}: match header not found`);
  }

  const teamDetails = [header.team1, header.team2]
    .filter((team: any) => team?.name)
    .map((team: any) => ({
      id: team.id ?? null,
      name: team.name,
      short_name: team.shortName ?? null,
      logo: null,
    }));

  const innings = inningsData
    .slice()
    .sort((a: any, b: any) =>
      (Number(a.inningsId) || 0) - (Number(b.inningsId) || 0)
    )
    .map((item: any) => {
      const score = item.scoreDetails || {};
      return {
        team: item.batTeamDetails?.batTeamName || null,
        runs: score.runs ?? null,
        wickets: score.wickets ?? null,
        overs: score.overs ?? null,
        run_rate: score.runRate ?? null,
        innings: item.inningsId ?? null,
      };
    });

  const latest = getLatestInnings(inningsData);
  const score = latest?.scoreDetails || {};

  const currentScore = latest ? {
    team: latest.batTeamDetails?.batTeamName || null,
    runs: score.runs ?? null,
    wickets: score.wickets ?? null,
    overs: score.overs ?? null,
    innings: latest.inningsId ?? null,
  } : null;

  const timeMatch = html.match(
    /(\d{1,2}:\d{2}\s*(?:AM|PM).*?LOCAL)/i
  );

  const team1 = header.team1?.name;
  const team2 = header.team2?.name;
  const description = header.matchDescription;

  return {
    match_id: matchId,
    title: team1 && team2 && description
      ? `${team1} vs ${team2}, ${description}`
      : null,
    teams: teamDetails.map((team: any) => team.name),
    team_details: teamDetails,
    status: header.status || header.state || "Match status unavailable",
    state: header.state || null,
    start_time: timeMatch?.[1] || null,
    current_score: currentScore,
    innings,
    run_rate: latest ? score.runRate ?? null : null,
    batting: normalizeBatting(latest),
    bowling: normalizeBowling(latest),
  };
}

function stripHTML(value: string): string {
  return value
    .replace(/<br\s*\/?>/gi, " ")
    .replace(/<[^>]*>/g, " ")
    .replace(/&nbsp;/gi, " ")
    .replace(/&amp;/gi, "&")
    .replace(/&quot;/gi, '"')
    .replace(/&#39;|&apos;/gi, "'")
    .replace(/\s+/g, " ")
    .trim();
}

export async function fetchMatchCommentary(matchId: string): Promise<any> {
  const response = await fetch(
    `${CRICBUZZ}/api/mcenter/comm/${encodeURIComponent(matchId)}`,
    {
      headers: {
        "User-Agent": "Mozilla/5.0",
        "Accept": "application/json",
      },
      signal: AbortSignal.timeout(15000),
    }
  );

  if (!response.ok) {
    throw new Error(`Commentary HTTP ${response.status} for match ${matchId}`);
  }

  const payload: any = await response.json();
  const commentary: any[] = [];
  const items = Object.values(payload.matchCommentary || {}) as any[];

  for (const item of items) {
    const commType = item.commType;
    const ballMetric = item.ballMetric;

    if (commType === "over-separator") {
      commentary.push({
        type: "over-summary",
        over: item.overSeparator?.overNumber ?? null,
        text: item.commText || "",
      });
      continue;
    }

    if (commType !== "commentary") continue;

    const cleanText = stripHTML(item.commText || "");
    const event = item.event || [];

    if (ballMetric == null) {
      commentary.push({
        type: "info",
        text: cleanText,
        event,
        timestamp: item.timestamp ?? null,
      });
      continue;
    }

    const eventNames = event.map((value: any) =>
      String(value).toLowerCase()
    );
    const lower = cleanText.toLowerCase();

    const isWicket =
      eventNames.includes("wicket") ||
      /\b(wicket|run out|stumped|lbw|caught|bowled)\b/.test(lower);

    const isWide = /\bwide\b/.test(lower);
    const isNoBall = /\bno[- ]ball\b/.test(lower);
    const isLegBye = /\bleg[- ]byes?\b/.test(lower);
    const isBye = /\bbyes?\b/.test(lower) && !isLegBye;

    let result = "?";
    let deliveryType = "runs";

    if (isWicket) {
      result = "W";
      deliveryType = "wicket";
    } else if (isWide) {
      result = "WD";
      deliveryType = "wide";
    } else if (isNoBall) {
      result = "NB";
      deliveryType = "no-ball";
    } else if (isLegBye) {
      result = "LB";
      deliveryType = "leg-bye";
    } else if (isBye) {
      result = "B";
      deliveryType = "bye";
    } else if (
      eventNames.includes("six") ||
      /\bsix\b/.test(lower)
    ) {
      result = "6";
    } else if (
      eventNames.includes("four") ||
      /\bfour\b/.test(lower)
    ) {
      result = "4";
    } else if (/\bno run\b/.test(lower)) {
      result = "0";
    } else {
      const runMatch = cleanText.match(/,\s*(\d+)\s+runs?\b/i);
      if (runMatch) result = runMatch[1];
    }

    const inningsId = item.inningsId ?? null;
    const timestamp = item.timestamp ?? null;

    const deliveryId = timestamp !== null
      ? `${inningsId}-${ballMetric}-${timestamp}`
      : `${inningsId}-${ballMetric}-${cleanText}`;

    commentary.push({
      type: "ball",
      ball: String(ballMetric),
      result,
      delivery_type: deliveryType,
      delivery_id: deliveryId,
      is_legal_delivery: !isWide && !isNoBall,
      event,
      text: cleanText,
      batsman: item.batsmanDetails?.playerName ?? null,
      bowler: item.bowlerDetails?.playerName ?? null,
      innings_id: inningsId,
      timestamp,
    });
  }

  return {
    commentary,
    miniscore: payload.miniscore ?? null,
    success: true,
  };
}

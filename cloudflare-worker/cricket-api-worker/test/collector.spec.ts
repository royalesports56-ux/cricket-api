import { describe, expect, it } from "vitest";
import { classifyStatus, extractTeams } from "../src/collector";

describe("extractTeams", () => {
  it("preserves women's U19 team names", () => {
    expect(
      extractTeams("Bangladesh Women U19 vs Sri Lanka Women U19, 4th Match")
    ).toEqual(["Bangladesh Women U19", "Sri Lanka Women U19"]);
  });

  it("extracts two men's team names", () => {
    expect(
      extractTeams("Royal Challengers Bengaluru vs Mumbai Indians, Final")
    ).toEqual(["Royal Challengers Bengaluru", "Mumbai Indians"]);
  });

  it("extracts international team names", () => {
    expect(
      extractTeams("New Zealand vs South Africa, 2nd Test")
    ).toEqual(["New Zealand", "South Africa"]);
  });
});
describe("classifyStatus", () => {
  it("keeps stumps matches ongoing", () => {
    expect(classifyStatus("India vs Australia, Day 3: Stumps")).toBe("Live");
  });

  it("keeps rain-interrupted matches ongoing", () => {
    expect(classifyStatus("India vs Australia, Rain stops play")).toBe("Live");
  });

  it("marks completed results as completed", () => {
    expect(classifyStatus("India won by 5 wickets")).toBe("Completed");
  });

  it("classifies future fixtures as upcoming", () => {
    expect(classifyStatus("India vs Australia, 1st ODI")).toBe("Upcoming");
  });
});
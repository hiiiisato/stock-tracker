import { describe, expect, it } from "vitest";
import { matchingTasks, scheduledForJst, toJstParts } from "../src/schedule";

function utc(value: string): number {
  return Date.parse(value);
}

describe("JST schedule", () => {
  it("dispatches the main batch at 16:05 JST on weekdays", () => {
    const tasks = matchingTasks(utc("2026-11-06T07:05:00Z"));
    expect(tasks.map((task) => task.id)).toEqual(["daily-market-update"]);
  });

  it("does not dispatch the main batch on Saturday", () => {
    const tasks = matchingTasks(utc("2026-11-07T07:05:00Z"));
    expect(tasks.map((task) => task.id)).not.toContain("daily-market-update");
  });

  it("retries the main batch at 18:00 JST on weekdays", () => {
    const tasks = matchingTasks(utc("2026-11-06T09:00:00Z"));
    expect(tasks.map((task) => task.id)).toEqual(["daily-market-retry"]);
  });

  it("does not schedule blocked consensus scrapers", () => {
    const tasks = matchingTasks(utc("2026-11-05T20:00:00Z"));
    expect(tasks.map((task) => task.id)).not.toContain("analyst-consensus");
  });

  it("handles Monday recovery across the UTC date boundary", () => {
    const tasks = matchingTasks(utc("2026-11-08T20:30:00Z"));
    expect(tasks.map((task) => task.id)).toContain("youtube-weekly-recovery");
  });

  it("runs fund watch only on the configured month days", () => {
    expect(matchingTasks(utc("2026-11-14T21:00:00Z")).map((task) => task.id))
      .toContain("fund-watch");
    expect(matchingTasks(utc("2026-11-15T21:00:00Z")).map((task) => task.id))
      .not.toContain("fund-watch");
  });

  it("formats the logical execution slot in JST", () => {
    const time = utc("2026-11-06T07:05:00Z");
    expect(toJstParts(time).hour).toBe(16);
    expect(scheduledForJst(time)).toBe("2026-11-06T16:05:00+09:00");
  });
});

describe("isolated review generation", () => {
  it.each([
    ["2026-12-28T10:55Z", "daily"], ["2026-12-28T12:15Z", "daily"],
    ["2026-12-27T13:25Z", "weekly"], ["2026-12-27T20:50Z", "weekly"],
    ["2026-12-28T14:15Z", "ai"], ["2027-01-01T17:10Z", "ai"],
    ["2027-01-04T21:10Z", "funds"], ["2027-01-05T21:10Z", "funds"]
  ])("dispatches %s to the new site only", (when, mode) => {
    expect(matchingTasks(utc(when))).toEqual([expect.objectContaining({
      workflow: "review_generation.yml", inputs: {mode}
    })]);
  });
  it("does not interpret Sunday morning as Friday night", () => {
    expect(matchingTasks(utc("2027-01-02T17:10Z"))).toEqual([]);
  });
});

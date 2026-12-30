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
    ["2026-12-28T12:15Z", "daily"],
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

describe("shared LINE slots", () => {
  it.each([
    ["2026-12-30T15:30Z", "edinet-and-profiles", "review_line.yml", "recovery"],
    ["2026-12-30T11:30Z", "daily-evening-final", "review_line.yml", "daily"],
    ["2026-12-30T22:30Z", "price-alerts", "review_line.yml", "prices"],
    ["2027-01-02T22:30Z", "price-alerts", "review_line.yml", "prices"],
    ["2027-01-03T13:00Z", "youtube-weekly", "review_generation.yml", "weekly"],
    ["2027-01-03T20:30Z", "youtube-weekly-recovery", "review_generation.yml", "weekly"],
    ["2026-12-30T10:00Z", "youtube-daily", "review_generation.yml", "daily"],
  ])("pairs %s without waiting for the legacy workflow", (stamp, id, workflow, mode) => {
    expect(matchingTasks(utc(stamp))).toEqual([
      expect.objectContaining({ id }), expect.objectContaining({workflow, inputs: {mode}})
    ]);
  });
  it.each(["2027-01-03T11:30Z", "2027-01-03T13:25Z", "2027-01-03T20:50Z", "2026-12-30T10:55Z"])(
    "does not leave stale triggers at %s", stamp => expect(matchingTasks(utc(stamp))).toEqual([])
  );
});

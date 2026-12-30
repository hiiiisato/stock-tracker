import { afterEach, expect, it, vi } from "vitest";
import { createExecutionContext } from "cloudflare:test";
import worker, { ReportPublished } from "../src/index";

const env = {GITHUB_TOKEN:"fake", GITHUB_OWNER:"hiiiisato", GITHUB_REPO:"stock-tracker", GITHUB_REF:"master"} as Env;
afterEach(() => { vi.unstubAllGlobals(); });

it("dispatches the new job even if the old API request fails", async () => {
  const fetch = vi.fn(async (url: string, options: RequestInit) =>
    new Response(null, {status:url.includes("/daily.yml/") ? 503 : 204}));
  vi.stubGlobal("fetch", fetch);
  await expect(worker.scheduled({scheduledTime:Date.parse("2026-12-30T11:30Z")} as ScheduledController, env))
    .rejects.toThrow("daily-evening-final");
  expect(fetch).toHaveBeenCalledTimes(2);
  const [url, req] = fetch.mock.calls[1]!;
  expect(url).toContain("/review_line.yml/dispatches");
  expect(JSON.parse(String(req.body))).toEqual({ref:"master",inputs:{
    mode:"daily",scheduled_for:"2026-12-30T20:30:00+09:00",source:"cloudflare"
  }});
});

it("only requests an independent daily delivery check on publication", async () => {
  const fetch = vi.fn(async (_: string, options: RequestInit) => new Response(null,{status:204}));
  vi.stubGlobal("fetch",fetch);
  const clock = new ReportPublished(createExecutionContext(),env);
  await clock.daily();
  expect(fetch).toHaveBeenCalledTimes(1);
  const [url, req] = fetch.mock.calls[0]!;
  expect(url).toContain("/review_line.yml/dispatches");
  expect(JSON.parse(String(req.body)).inputs.mode).toBe("daily");
});

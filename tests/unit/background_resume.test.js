// @vitest-environment node
import { readFileSync } from "node:fs";
import { runInNewContext } from "node:vm";
import { expect, it, vi } from "vitest";

const payload = {
  provider: "google-web",
  target: "ZH",
  max_paragraphs: 1,
  concurrency: 2,
  vtt_text: "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nHello\n\n00:00:01.000 --> 00:00:02.000\nWorld\n",
};

function startWorker(store, fetch) {
  let send;
  const local = {
    get: async key => structuredClone(key === null ? store : { [key]: store[key] }),
    set: async entries => Object.assign(store, structuredClone(entries)),
    remove: async keys => {
      for (const key of [keys].flat()) delete store[key];
    },
  };
  const context = {
    crypto, TextEncoder, URL, URLSearchParams, AbortController, setTimeout, clearTimeout, fetch,
    Echo360ExtensionApi: { storage: { local }, runtime: { addOnMessageListener(fn) { send = fn; } } },
    importScripts(...names) {
      for (const name of names) {
        if (["provider_config.js", "direct_translator.js"].includes(name)) load(name);
      }
    },
  };
  function load(name) {
    runInNewContext(readFileSync("extension/" + name, "utf8"), context, { filename: name });
  }
  load("background.js");
  return {
    async start(overrides = {}) {
      const reply = await send({ type: "direct-translate-async", payload: { ...payload, ...overrides } });
      return reply.data.job_id;
    },
    poll: jobId => send({ type: "direct-translate-job", jobId }),
    cancel: jobId => send({ type: "direct-translate-cancel", jobId }),
  };
}

function response(text) {
  return Response.json([[[text]]]);
}

async function waitForResult(worker, id) {
  await vi.waitFor(async () => {
    const job = (await worker.poll(id)).data;
    expect(job.error).toBeFalsy();
    expect(job.status).toBe("completed");
  });
  return (await worker.poll(id)).data.result;
}

it("resumes out-of-order batches after worker restart and honors forced translation", async () => {
  const store = {};
  const fetch = vi.fn()
    .mockImplementationOnce((url, { signal }) => new Promise((_, reject) => {
      signal.addEventListener("abort", () => reject(signal.reason));
    }))
    .mockResolvedValueOnce(response("世界"))
    .mockImplementation(async () => response("你好"));
  const first = startWorker(store, fetch);
  const id = await first.start();
  await vi.waitFor(() => expect(Object.keys(store).some(k => k.startsWith("echo360DirectProgress"))).toBe(true));
  const second = startWorker(store, fetch);
  const result = await waitForResult(second, await second.start());
  expect(fetch).toHaveBeenCalledTimes(3);
  expect(new URL(fetch.mock.calls[2][0]).searchParams.get("q")).toBe("Hello");
  expect(result.translated_vtt).toMatch(/你好[\s\S]*世界/);
  expect((await waitForResult(second, await second.start())).cache_hit).toBe(true);
  expect(fetch).toHaveBeenCalledTimes(3);
  await waitForResult(second, await second.start({ force_refresh: true }));
  expect(fetch).toHaveBeenCalledTimes(5);
  await first.cancel(id);
});

it("reattaches after page reload without duplicating requests or sharing cancellation", async () => {
  let finish;
  const fetch = vi.fn(() => new Promise(resolve => { finish = resolve; }));
  const worker = startWorker({}, fetch);
  const oldPage = await worker.start({ max_paragraphs: 2 });
  await vi.waitFor(() => expect(fetch).toHaveBeenCalledTimes(1));
  const newPage = await worker.start({ max_paragraphs: 2 });
  await worker.cancel(oldPage);
  finish(response("你好\n世界"));
  expect((await waitForResult(worker, newPage)).translated_vtt).toContain("世界");
  expect(fetch).toHaveBeenCalledTimes(1);
});

it("retries only failed batches and isolates progress by source and settings", async () => {
  const store = {};
  const fetch = vi.fn()
    .mockImplementationOnce(async () => { throw new Error("network error"); })
    .mockImplementation(async () => response("译文"));
  const worker = startWorker(store, fetch);
  const partial = await waitForResult(worker, await worker.start());
  expect(partial.incomplete).toBe(true);
  expect(partial.translated_vtt).toContain("Hello");
  await waitForResult(worker, await worker.start({ target: "JA" }));
  await waitForResult(worker, await worker.start({ vtt_text: payload.vtt_text.replace("World", "Other") }));
  expect(fetch).toHaveBeenCalledTimes(6);
  const resumed = await waitForResult(worker, await worker.start());
  expect(resumed.incomplete).toBe(false);
  expect(fetch).toHaveBeenCalledTimes(7);
  expect(new URL(fetch.mock.calls[6][0]).searchParams.get("q")).toBe("Hello");
});

it("discards responses that fail final language validation", async () => {
  const store = {};
  const fetch = vi.fn().mockImplementation(async () => response("English only"));
  const worker = startWorker(store, fetch);
  const id = await worker.start();
  await vi.waitFor(async () => expect((await worker.poll(id)).data.status).toBe("failed"));
  fetch.mockImplementation(async () => response("译文"));
  const restarted = startWorker(store, fetch);
  await waitForResult(restarted, await restarted.start());
  expect(fetch).toHaveBeenCalledTimes(4);
});

importScripts("build_config.js", "browser_api.js", "provider_config.js", "direct_translator.js", "provider_catalog.js");

const extensionApi = globalThis.Echo360ExtensionApi;
const buildConfig = globalThis.Echo360BuildConfig || {};
const STORAGE_KEY = "echo360TranslatorConfig";
const KEYLESS_PROVIDERS_BG = new Set(["google-web"]);
const DIRECT_CACHE_KEY = "echo360DirectTranslateCache";
const DIRECT_CACHE_VERSION = "v3";
const DIRECT_CACHE_MAX_ENTRIES = 10;
const DIRECT_CACHE_MAX_CHARS = 5_000_000;
const DIRECT_JOB_TTL_MS = 60 * 60 * 1000;
const DIRECT_JOB_MAX_COUNT = 100;
const directJobs = new Map();

async function sha256Text(text) {
  const bytes = new TextEncoder().encode(text);
  const digest = await crypto.subtle.digest("SHA-256", bytes);
  return Array.from(new Uint8Array(digest)).map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function buildDirectCacheKey(payload) {
  const digestInput = {
    cache_version: DIRECT_CACHE_VERSION,
    vtt_text: payload.vtt_text || "",
    provider: payload.provider || "",
    model: payload.model || "",
    endpoint: payload.provider === "deepl"
      ? Echo360ProviderConfig.deeplEndpointFor(payload.endpoint || "", "translate", payload.api_key || "")
      : payload.endpoint || "",
    target: payload.target || "",
    max_paragraphs: payload.max_paragraphs || 0,
    max_chars: payload.max_chars || 0,
    bilingual: !!payload.bilingual,
    reasoning_effort: payload.reasoning_effort || "",
    deepseek_thinking_mode: payload.deepseek_thinking_mode || "",
    deepl_formality: payload.deepl_formality || "",
    fallback_mode: payload.fallback_mode || "immediate",
    repair_concurrency: payload.repair_concurrency || 1,
    slow_split_threshold: payload.slow_split_threshold || 0,
  };
  return sha256Text(JSON.stringify(digestInput));
}

async function getDirectCache() {
  const obj = await extensionApi.storage.local.get(DIRECT_CACHE_KEY);
  const cache = obj[DIRECT_CACHE_KEY];
  return cache && typeof cache === "object" ? cache : {};
}

async function setDirectCache(cache) {
  await extensionApi.storage.local.set({ [DIRECT_CACHE_KEY]: pruneDirectCache(cache) });
}

async function getDirectCacheEntry(cacheKey) {
  const cache = await getDirectCache();
  const entry = cache[cacheKey];
  if (!entry?.translated_vtt) return null;
  entry.used_at = Date.now();
  try {
    await setDirectCache(cache);
  } catch (_) {
    // Cache metadata updates should never block a valid cache hit.
  }
  return entry;
}

function pruneDirectCache(cache) {
  const entries = Object.entries(cache)
    .filter(([, entry]) => entry?.translated_vtt)
    .sort((a, b) => Number(b[1].used_at || b[1].created_at || 0) - Number(a[1].used_at || a[1].created_at || 0));
  const next = {};
  let totalChars = 0;
  for (const [key, entry] of entries) {
    const size = Number(entry.size || entry.translated_vtt.length || 0);
    if (Object.keys(next).length >= DIRECT_CACHE_MAX_ENTRIES) continue;
    if (totalChars + size > DIRECT_CACHE_MAX_CHARS) continue;
    next[key] = entry;
    totalChars += size;
  }
  return next;
}

async function setDirectCacheEntry(cacheKey, translatedVtt) {
  if (!translatedVtt || translatedVtt.length > DIRECT_CACHE_MAX_CHARS) return false;
  const cache = await getDirectCache();
  cache[cacheKey] = {
    translated_vtt: translatedVtt,
    created_at: Date.now(),
    used_at: Date.now(),
    size: translatedVtt.length,
  };
  try {
    await setDirectCache(cache);
  } catch (_) {
    try {
      await extensionApi.storage.local.set({
        [DIRECT_CACHE_KEY]: pruneDirectCache({ [cacheKey]: cache[cacheKey] }),
      });
    } catch (err) {
      console.warn("[echo360-translator] direct cache skipped:", err?.message || String(err));
      return false;
    }
  }
  return true;
}

/**
 * Reads the stored API key for the given provider so the service worker can
 * inject it into translation payloads. Content scripts never need to touch the
 * key directly — they send payloads without api_key and the SW fills it in.
 */
async function resolveApiKey(provider) {
  if (!provider || KEYLESS_PROVIDERS_BG.has(provider)) return "";
  try {
    const obj = await extensionApi.storage.local.get(STORAGE_KEY);
    const config = obj[STORAGE_KEY];
    if (!config) return "";
    if (config.apiKeys && Object.prototype.hasOwnProperty.call(config.apiKeys, provider)) {
      return String(config.apiKeys[provider] || "");
    }
    return config.apiKey || "";
  } catch {
    return "";
  }
}

const activeTranslations = new Map();
const PROGRESS_PREFIX = "echo360DirectProgress:v1:";

// Keep incomplete work separate from complete VTT cache hits. A batch index
// is meaningful only for the same source, settings and batching algorithm.
async function openProgress(cacheKey, forceRefresh) {
  const local = extensionApi.storage.local;
  const prefix = PROGRESS_PREFIX + cacheKey + ":";
  const batches = {};
  const keys = new Set();
  try {
    const stored = await local.get(null);
    const lastUsed = new Map();
    const stale = [];
    for (const key of Object.keys(stored)) {
      if (!key.startsWith(PROGRESS_PREFIX)) continue;
      if (key.startsWith(prefix)) {
        if (forceRefresh) stale.push(key);
        else {
          keys.add(key);
          batches[key.slice(prefix.length)] = stored[key]?.texts;
        }
      } else {
        const group = key.slice(0, key.lastIndexOf(":"));
        lastUsed.set(group, Math.max(lastUsed.get(group) || 0, stored[key]?.updatedAt || 0));
      }
    }
    const expired = new Set([...lastUsed.keys()]
      .sort((a, b) => lastUsed.get(b) - lastUsed.get(a))
      .slice(DIRECT_CACHE_MAX_ENTRIES - 1));
    if (expired.size) {
      for (const key of Object.keys(stored)) {
        if (key.startsWith(PROGRESS_PREFIX) && expired.has(key.slice(0, key.lastIndexOf(":")))) stale.push(key);
      }
    }
    if (stale.length) await local.remove(stale);
  } catch (err) {
    console.warn("[echo360-translator] progress read failed:", err.message);
  }
  return { prefix, batches, keys };
}

async function createDirectJob(payload) {
  const cacheKey = await buildDirectCacheKey(payload);
  const jobId = `${Date.now()}-${Math.random().toString(36).slice(2, 10)}`;
  const active = activeTranslations.get(cacheKey);
  if (active && !payload.force_refresh) {
    // Each page owns a handle so cancelling one tab leaves other viewers running.
    directJobs.set(jobId, active);
    return jobId;
  }
  if (active) cancelDirectJob(active);
  const job = {
    status: "running",
    progress: { current: 0, total: 0 },
    partial_vtt: "",
    result: null,
    error: "",
    createdAt: Date.now(),
    updatedAt: Date.now(),
    cancelled: false,
  };
  Object.defineProperty(job, "abortController", {
    value: new AbortController(),
    enumerable: false,
  });
  directJobs.set(jobId, job);
  activeTranslations.set(cacheKey, job);

  (async () => {
    try {
      const progress = await openProgress(cacheKey, payload.force_refresh);
      if (job.cancelled) return;
      if (payload.force_refresh) {
        const cache = await getDirectCache();
        if (cache[cacheKey]) {
          delete cache[cacheKey];
          await setDirectCache(cache);
        }
      } else if (!Object.keys(progress.batches).length) {
        const cached = await getDirectCacheEntry(cacheKey);
        if (cached) {
          if (job.cancelled) return;
          job.status = "completed";
          job.result = { translated_vtt: cached.translated_vtt, warnings: [], cache_hit: true };
          job.updatedAt = Date.now();
          return;
        }
      }
      if (job.cancelled) return;
      const result = await Echo360DirectTranslator.translateVtt(payload, {
        savedBatches: progress.batches,
        onInvalidTranslation: async () => {
          if (activeTranslations.get(cacheKey) !== job) return;
          try {
            await extensionApi.storage.local.remove([...progress.keys]);
          } catch (err) {
            console.warn("[echo360-translator] failed to discard invalid translation:", err.message);
          }
        },
        onBatchComplete: async (index, texts) => {
          if (job.cancelled || activeTranslations.get(cacheKey) !== job) return;
          // Separate keys avoid rewriting the entire lecture on every response.
          const key = progress.prefix + index;
          progress.keys.add(key);
          try {
            await extensionApi.storage.local.set({
              [key]: { texts, updatedAt: Date.now() },
            });
          } catch (err) {
            console.warn("[echo360-translator] progress write failed:", err.message);
          }
        },
        isCancelled: () => job.cancelled,
        abortSignal: job.abortController.signal,
        onProgress: (current, total, line = "") => {
          job.progress = { current, total, line };
          job.updatedAt = Date.now();
        },
        onPartialVtt: (partialVtt, meta = {}) => {
          job.partial_vtt = partialVtt;
          job.progress = {
            current: Number(meta.completed || job.progress?.current || 0),
            total: Number(meta.total || job.progress?.total || 0),
            line: job.progress?.line || "",
            partial: !meta.done,
          };
          job.updatedAt = Date.now();
        },
      });
      if (job.cancelled) return;
      if (!result.incomplete) {
        try {
          const saved = await setDirectCacheEntry(cacheKey, result.translated_vtt);
          if (saved && activeTranslations.get(cacheKey) === job) {
            await extensionApi.storage.local.remove([...progress.keys]);
          }
        } catch (err) {
          console.warn("[echo360-translator] direct cache write failed:", err?.message || String(err));
        }
      }
      if (job.cancelled) return;
      job.status = "completed";
      job.result = { ...result, cache_hit: false };
      job.updatedAt = Date.now();
    } catch (err) {
      if (job.cancelled) return;
      job.status = "failed";
      job.error = err?.message || String(err);
      job.updatedAt = Date.now();
    } finally {
      if (activeTranslations.get(cacheKey) === job) activeTranslations.delete(cacheKey);
    }
  })();

  return jobId;
}

function cancelDirectJob(job) {
  job.cancelled = true;
  job.status = "cancelled";
  job.error = "translation cancelled";
  job.updatedAt = Date.now();
  job.abortController.abort();
}

function pruneDirectJobs() {
  const now = Date.now();
  for (const [jobId, job] of directJobs.entries()) {
    if (job.status !== "running" && now - (job.updatedAt || job.createdAt) > DIRECT_JOB_TTL_MS) directJobs.delete(jobId);
  }
  const overflow = directJobs.size - DIRECT_JOB_MAX_COUNT;
  if (overflow > 0) {
    const removable = Array.from(directJobs.entries())
      .filter(([, job]) => job.status === "completed" || job.status === "failed")
      .sort((a, b) => Number(a[1].updatedAt || a[1].createdAt || 0) - Number(b[1].updatedAt || b[1].createdAt || 0));
    for (const [jobId] of removable.slice(0, overflow)) directJobs.delete(jobId);
  }
}

async function proxyBackendRequest(message) {
  if (buildConfig.enableLocalBackend === false) {
    return { ok: false, error: "local backend is disabled in this build" };
  }

  const { backendUrl } = message;
  if (!backendUrl) {
    return { ok: false, error: "missing backendUrl" };
  }

  try {
    const base = backendUrl.replace(/\/+$/, "");
    const path = message.type === "proxy-translate" ? "/translate" : (message.path || "/health");
    const method = message.type === "proxy-translate" ? "POST" : (message.method || "GET");
    const headers = { "Content-Type": "application/json", ...(message.headers || {}) };
    const init = { method, headers };
    if (message.payload != null) {
      const api_key = await resolveApiKey(message.payload.provider || "");
      init.body = JSON.stringify({ ...message.payload, api_key });
    }
    const resp = await fetch(`${base}${path}`, init);
    const text = await resp.text();
    if (!resp.ok) {
      return { ok: false, error: `HTTP ${resp.status} ${text}` };
    }
    let data;
    try {
      data = JSON.parse(text);
    } catch (_) {
      return { ok: false, error: "backend returned non-JSON response" };
    }
    return { ok: true, data };
  } catch (err) {
    return { ok: false, error: err?.message || String(err) };
  }
}

extensionApi.runtime.addOnMessageListener(async (message, sender) => {
  if (!message) return undefined;

  if (["provider-discover", "provider-verify", "provider-cache", "provider-cancel"].includes(message.type)) {
    return Echo360ProviderCatalog.handleMessage(message, sender);
  }

  if (message.type === "direct-translate-async") {
    pruneDirectJobs();
    const rawPayload = message.payload || {};
    const api_key = await resolveApiKey(rawPayload.provider || "");
    const jobId = await createDirectJob({ ...rawPayload, api_key });
    return { ok: true, data: { job_id: jobId } };
  }

  if (message.type === "direct-translate-job") {
    const job = directJobs.get(message.jobId);
    if (!job) {
      return { ok: false, error: "job not found" };
    }
    return { ok: true, data: job };
  }

  if (message.type === "direct-translate-cancel") {
    const job = directJobs.get(message.jobId);
    if (!job) return { ok: false, error: "job not found" };
    if (job.status === "completed" || job.status === "failed" || job.status === "cancelled") {
      return { ok: true, data: job };
    }
    directJobs.delete(message.jobId);
    if (![...directJobs.values()].includes(job)) cancelDirectJob(job);
    else return { ok: true, data: { status: "cancelled" } };
    return { ok: true, data: job };
  }

  if (message.type === "OPEN_OPTIONS_PAGE") {
    await chrome.runtime.openOptionsPage();
    return { ok: true };
  }

  if (message.type !== "proxy-translate" && message.type !== "proxy-request") {
    return undefined;
  }

  return proxyBackendRequest(message);
});

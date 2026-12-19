/**
 * JSON-RPC sidecar spike — stdin/stdout primary, HTTP fallback documented.
 * GUI → Rust (tauri shell) → Python sidecar via core/config.py:get_venv_python()
 * Rust side should emit "python_sidecar_call" and spawn venv python.
 */
import { invoke } from "@tauri-apps/api/core";
import { listen, type UnlistenFn } from "@tauri-apps/api/event";

export type RpcRequest = {
  id: string;
  method: string;
  params?: unknown;
};

export type RpcResponse = {
  id: string;
  result?: unknown;
  error?: { code: string; message: string; retryable?: boolean };
};

/**
 * Send a typed event via Tauri emit → Python sidecar.
 * Rust handler "python_sidecar_call" should forward to sidecar stdin.
 */
export async function callSidecar(
  method: string,
  params?: unknown,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
  const payload: RpcRequest = { id, method, params };
  if (opts?.signal?.aborted) {
    return { id, error: { code: "ABORTED", message: "aborted" } };
  }

  // wire external abort signal if provided
  let externalAbortHandler: (() => void) | null = null;
  const linkAbort = (ctl: AbortController): void => {
    if (opts?.signal) {
      externalAbortHandler = (): void => ctl.abort();
      opts.signal.addEventListener("abort", externalAbortHandler, { once: true });
    }
  };
  const unlinkAbort = (ctl: AbortController): void => {
    if (externalAbortHandler && opts?.signal) {
      opts.signal.removeEventListener("abort", externalAbortHandler);
      externalAbortHandler = null;
    }
    void ctl;
  };

  // P10: ensure abort listeners are always removed (no leak)
  let primaryAbortHandler: (() => void) | null = null;
  try {
    if (opts?.signal?.aborted) throw new Error("aborted");
    // Primary: stdin/stdout via Rust shell plugin — with race against abort
    const invokePromise = invoke<RpcResponse>("python_sidecar_call", {
      payload,
    });
    if (opts?.signal) {
      const abortPromise = new Promise<never>((_, reject) => {
        primaryAbortHandler = (): void => reject(new Error("aborted"));
        opts.signal!.addEventListener("abort", primaryAbortHandler, { once: true });
      });
      try {
        const result = (await Promise.race([invokePromise, abortPromise])) as RpcResponse;
        return result;
      } finally {
        if (primaryAbortHandler && opts.signal) {
          opts.signal.removeEventListener("abort", primaryAbortHandler);
          primaryAbortHandler = null;
        }
      }
    }
    const result = await invokePromise;
    return result;
  } catch (err) {
    // cleanup primary abort handler on throw
    if (primaryAbortHandler && opts?.signal) {
      opts.signal.removeEventListener("abort", primaryAbortHandler);
      primaryAbortHandler = null;
    }
    // Fallback documented in docs/sidecar-fallback.md — keep app open, show toast
    const msg = err instanceof Error ? err.message : String(err);
    if (msg === "aborted" || opts?.signal?.aborted) {
      return { id, error: { code: "ABORTED", message: "aborted" } };
    }
    console.warn(`sidecar failed: ${msg} — http fallback gated`, err);
    // H3: unauthenticated localhost fallback is a local-CSRF vector.
    // Allow only with explicit opt-in (Vite flag or localStorage) and with
    // a per-method timeout (long M4B encode needs 300s, not 2s).
    const allowHttp =
      (typeof import.meta !== "undefined" &&
        (import.meta as unknown as Record<string, Record<string, string>>).env?.VITE_ALLOW_HTTP_FALLBACK === "1") ||
      (() => {
        try {
          return typeof localStorage !== "undefined" && localStorage.getItem("SPEAK_ALLOW_HTTP_FALLBACK") === "1";
        } catch {
          // storage blocked (private mode / sandbox) -> fallback stays disabled
          return false;
        }
      })();
    if (!allowHttp) {
      return {
        id,
        error: {
          code: "SIDECAR_FAILED",
          message: `sidecar failed: ${msg} (http fallback disabled — set VITE_ALLOW_HTTP_FALLBACK=1 for dev daemon)`,
        },
      };
    }
    const LONG_METHODS = new Set(["buildAudio", "build_audio", "buildAudiobook", "buildEpub", "build_epub"]);
    const fallbackMs = LONG_METHODS.has(method) ? 300000 : 10000;
    // Attempt HTTP fallback (best-effort) with timeout and id check
    const ctl = new AbortController();
    let t: number | null = null;
    try {
      linkAbort(ctl);
      t = (typeof window !== "undefined" ? window.setTimeout : setTimeout)(() => ctl.abort(), fallbackMs) as unknown as number;
      // if external signal already aborted, abort immediately
      if (opts?.signal?.aborted) ctl.abort();
      const res = await fetch("http://localhost:17381/rpc", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload),
        signal: ctl.signal,
      });
      if (!res.ok) throw new Error(`http ${res.status}`);
      const json = (await res.json()) as RpcResponse;
      if (json.id !== id) throw new Error(`id mismatch ${json.id} != ${id}`);
      return json;
    } catch (httpErr) {
      const httpMsg = httpErr instanceof Error ? httpErr.message : String(httpErr);
      return {
        id,
        error: {
          code: "SIDECAR_FAILED",
          message: `sidecar failed: ${msg} fallback http also failed: ${httpMsg}`,
        },
      };
    } finally {
      if (t !== null) clearTimeout(t);
      unlinkAbort(ctl);
    }
  }
}

export async function ping(): Promise<boolean> {
  const res = await callSidecar("ping");
  return (res.result as { pong?: boolean })?.pong === true || res.result === "pong";
}

// Event bus types per AD-6 — single typed bus, no polling
export type ChapterStatusEvent = {
  chapter: number;
  status: "queued" | "fetching" | "cleaning" | "done" | "error";
};
export type PartStatusEvent = {
  chapter_number: number;
  part_number: number;
  part_count: number;
  is_final_chapter_file: boolean;
  status: string;
};
export type MergeProgressEvent = {
  phase: "probing" | "merging" | "multiplex";
  done: number;
  total: number;
};
export type LogLineEvent = { line: string };
export type ThrottleChangedEvent = { tier: string; delay: number };

// Fetch Chapter(s) types — Core→Port→Adapter AD-1, politeness AD-3, cache AD-9
export type FetchChapterParams = { url: string };
export type FetchChaptersParams = {
  urls?: string[];
  novelUrl?: string;
  novel_url?: string;
  from?: number | null;
  to?: number | null;
};
export type FetchResult = {
  url: string;
  title: string;
  html: string;
  text: string;
  cover_url?: string | null;
};
export type FetchChaptersResult = {
  chapters: FetchResult[];
  skipped: number;
  total: number;
  badge?: string | null;
  logs?: string[];
  throttles?: ThrottleChangedEvent[];
};

export async function onChapterStatus(
  cb: (payload: ChapterStatusEvent) => void
): Promise<UnlistenFn> {
  return listen<ChapterStatusEvent>("chapterStatus", (e) => cb(e.payload));
}
export async function onPartStatus(
  cb: (payload: PartStatusEvent) => void
): Promise<UnlistenFn> {
  return listen<PartStatusEvent>("partStatus", (e) => cb(e.payload));
}
export async function onMergeProgress(
  cb: (payload: MergeProgressEvent) => void
): Promise<UnlistenFn> {
  return listen<MergeProgressEvent>("mergeProgress", (e) => cb(e.payload));
}
export async function onLogLine(
  cb: (payload: LogLineEvent) => void
): Promise<UnlistenFn> {
  return listen<LogLineEvent>("logLine", (e) => cb(e.payload));
}
export async function onThrottleChanged(
  cb: (payload: ThrottleChangedEvent) => void
): Promise<UnlistenFn> {
  return listen<ThrottleChangedEvent>("throttleChanged", (e) => cb(e.payload));
}

// Fetch helpers — no new transport, reuse callSidecar AD-4/6 (sidecar.ts:25)
export async function fetchChapter(
  url: string,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  return callSidecar("fetchChapter", { url }, opts);
}

export async function fetchChapters(
  params: FetchChaptersParams,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  // normalize camel/snake + trim + guard
  if (params.urls && params.urls.length > 1000) throw new Error("too many urls");
  const payload: Record<string, unknown> = {};
  if (params.urls) payload.urls = params.urls.map((u) => u.trim()).filter(Boolean);
  if (params.novelUrl) payload.novelUrl = params.novelUrl.trim();
  if (params.novel_url) payload.novelUrl = params.novel_url.trim();
  if (params.from !== undefined) payload.from = params.from;
  if (params.to !== undefined) payload.to = params.to;
  return callSidecar("fetchChapters", payload, opts);
}

export async function getCacheStatus(
  params: FetchChaptersParams,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  const payload: Record<string, unknown> = {};
  if (params.urls) payload.urls = params.urls.map((u) => u.trim()).filter(Boolean);
  if (params.novelUrl) payload.novelUrl = params.novelUrl.trim();
  if (params.novel_url) payload.novel_url = params.novel_url.trim();
  if (params.from !== undefined) payload.from = params.from;
  if (params.to !== undefined) payload.to = params.to;
  return callSidecar("getCacheStatus", payload, opts);
}

// Preview & selector boundary — AD-7 Story 2.2
export type PreviewParams = { url: string; start?: string | null; end?: string | null };
export type PreviewResult = {
  url: string;
  originalHtml: string;
  originalText: string;
  html: string;
  text: string;
  filteredHtml?: string;
  filteredText?: string;
  removedCount?: number;
  filters?: FilterItem[];
  start: string | null;
  end: string | null;
};
export type SelectorsResult = {
  site: string;
  start: string | null;
  end: string | null;
  defaultStart: string | null;
  defaultEnd: string | null;
  override: { start: string | null; end: string | null } | null;
};

export async function previewChapter(
  params: PreviewParams,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  if (!params.url || !params.url.trim()) throw new Error("url must be non-empty");
  const payload: Record<string, unknown> = { url: params.url.trim() };
  if (params.start !== undefined) payload.start = params.start?.trim() ?? null;
  if (params.end !== undefined) payload.end = params.end?.trim() ?? null;
  return callSidecar("previewChapter", payload, opts);
}

export async function getSelectors(
  params: { url?: string; site?: string },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  const payload: Record<string, unknown> = {};
  if (params.url) payload.url = params.url.trim();
  if (params.site) payload.site = params.site.trim().toLowerCase().replace(/\/$/, "");
  return callSidecar("getSelectors", payload, opts);
}

export async function saveSelectors(
  params: { url?: string; site?: string; start: string | null; end: string | null },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  const payload: Record<string, unknown> = {};
  if (params.url) payload.url = params.url.trim();
  if (params.site) payload.site = params.site.trim();
  if (params.start !== undefined) payload.start = params.start?.trim() ?? null;
  if (params.end !== undefined) payload.end = params.end?.trim() ?? null;
  return callSidecar("saveSelectors", payload, opts);
}

export async function clearSelectors(
  params: { url?: string; site?: string },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  const payload: Record<string, unknown> = {};
  if (params.url) payload.url = params.url.trim();
  if (params.site) payload.site = params.site.trim();
  return callSidecar("clearSelectors", payload, opts);
}

// Filters — plain+regex AD-2 Story 2.3
export type FilterItem = { pattern: string; isRegex: boolean };
export type FiltersResult = { filters: FilterItem[] };

export async function getFilters(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("getFilters", {}, opts);
}

export async function addFilter(
  params: { pattern: string; isRegex: boolean },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  const pat = params.pattern?.trim();
  if (!pat) throw new Error("pattern must be non-empty");
  if (pat.length > 200) throw new Error("pattern too long");
  if (params.isRegex) {
    try {
      new RegExp(pat);
    } catch {
      throw new Error(`invalid regex: ${pat}`);
    }
  }
  return callSidecar("addFilter", { pattern: pat, isRegex: params.isRegex }, opts);
}

export async function removeFilter(
  params: { index: number } | { pattern: string; isRegex?: boolean },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  const payload: Record<string, unknown> = {};
  if ("index" in params) payload.index = (params as { index: number }).index;
  if ("pattern" in params) payload.pattern = (params as { pattern: string }).pattern.trim();
  if ("isRegex" in params) payload.isRegex = (params as { isRegex?: boolean }).isRegex;
  return callSidecar("removeFilter", payload, opts);
}

export async function saveFilters(
  params: { filters: FilterItem[] },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  if (params.filters.length > 100) throw new Error("too many filters");
  const sanitized = params.filters.map((f) => ({
    pattern: f.pattern.trim(),
    isRegex: !!f.isRegex,
  }));
  for (const f of sanitized) {
    if (!f.pattern) throw new Error("pattern must be non-empty");
    if (f.pattern.length > 200) throw new Error("pattern too long");
    if (f.isRegex) {
      try {
        new RegExp(f.pattern);
      } catch {
        throw new Error(`invalid regex: ${f.pattern}`);
      }
    }
  }
  return callSidecar("saveFilters", { filters: sanitized }, opts);
}

// EPUB — Story 2.4 buildEpub gate
export type EpubParams = {
  novelUrl: string;
  from?: number | null;
  to?: number | null;
  title?: string | null;
  author?: string | null;
  coverUrl?: string | null;
  outputDir?: string | null;
  urls?: string[];
};
export type EpubResult = {
  path: string;
  size: number;
  chapter_count: number;
  epubcheck_ok: boolean;
  epubcheck_proxy?: boolean;
  messages: string[];
  logs?: string[];
  keepEPUB?: boolean;
  from?: number;
  to?: number;
  slug?: string;
};

export async function buildEpub(
  params: EpubParams,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  if (!params.novelUrl || !params.novelUrl.trim()) throw new Error("url must be non-empty");
  const novelUrl = params.novelUrl.trim();
  if (!/^https?:\/\//i.test(novelUrl)) throw new Error("url must be http(s)");
  // trim url/title sanitization
  const payload: Record<string, unknown> = { novelUrl };
  if (params.from !== undefined && params.from !== null) payload.from = Math.trunc(Number(params.from));
  if (params.to !== undefined && params.to !== null) payload.to = Math.trunc(Number(params.to));
  if (params.title !== undefined && params.title !== null) {
    const t = String(params.title).trim();
    payload.title = t.slice(0, 200);
  }
  if (params.author !== undefined && params.author !== null) {
    const a = String(params.author).trim();
    payload.author = a.slice(0, 200);
  }
  let droppedCover: string | null = null;
  if (params.coverUrl !== undefined && params.coverUrl !== null) {
    const c = String(params.coverUrl).trim();
    if (c) {
      // Best-effort like the backend (cover_url=None -> build without cover):
      // never abort the whole EPUB build over one cover URL. Surface the drop
      // in result.messages (shown in the Result panel), not just the console.
      if (c.length > 500 || !/^(https?:\/\/|data:image\/)/i.test(c)) {
        droppedCover = `cover dropped (unusable url, ${c.length} chars) — building without cover`;
        console.warn(`buildEpub: ${droppedCover}`);
      } else {
        payload.coverUrl = c;
      }
    }
  }
  if (params.outputDir) {
    const od = String(params.outputDir).trim();
    if (od.includes("..") || od.includes("\0")) throw new Error("outputDir invalid");
    // Absolute paths are allowed (native folder picker); the backend
    // resolve_output_dir creates them and surfaces real errors.
    payload.outputDir = od;
  }
  if (params.urls) {
    if (!Array.isArray(params.urls)) throw new Error("urls must be array");
    if (params.urls.length > 1000) throw new Error("too many urls");
    if (!params.urls.every((u) => typeof u === "string")) throw new Error("urls must be strings");
    const cleaned = params.urls.map((u) => u.trim()).filter(Boolean);
    if (cleaned.length === 0) throw new Error("urls empty after trim");
    payload.urls = cleaned;
  }
  const res = await callSidecar("buildEpub", payload, opts);
  if (droppedCover && res.result && Array.isArray((res.result as { messages?: unknown }).messages)) {
    (res.result as { messages: string[] }).messages.unshift(droppedCover);
  }
  return res;
}

export async function getEpubStatus(
  params: { novelUrl?: string; from?: number; to?: number; outputDir?: string },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  return callSidecar("getEpubStatus", params, opts);
}

// Audiobook — Step 7: MP3/M4A/M4B via core/audio.py build_audio gate
export type AudioParams = {
  novelUrl: string;
  from?: number | null;
  to?: number | null;
  title?: string | null;
  urls?: string[];
  voice?: string;
  parallel?: number;
  retries?: number;
  chunkSize?: number;
  format?: string;
  dialogueVoice?: string | null;
  author?: string | null;
  normalizeAudio?: boolean | null;
  trimSilence?: boolean | null;
  outputDir?: string | null;
  coverUrl?: string | null;
};
export type AudioChapter = { number: number; title: string; path: string };
export type AudioResult = {
  audio_dir: string;
  chapter_count: number;
  part_count: number;
  chapters: AudioChapter[];
  audiobook: { path: string; size: number; format: string } | null;
  format: string;
  voice: string;
  ffmpeg: boolean;
  logs?: string[];
  from?: number;
  to?: number;
  slug?: string;
};

export async function buildAudio(params: AudioParams, opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  if (!params.novelUrl || !params.novelUrl.trim()) throw new Error("url must be non-empty");
  const novelUrl = params.novelUrl.trim();
  if (!/^https?:\/\//i.test(novelUrl)) throw new Error("url must be http(s)");
  const payload: Record<string, unknown> = { novelUrl };
  if (params.from !== undefined && params.from !== null) payload.from = Math.trunc(Number(params.from));
  if (params.to !== undefined && params.to !== null) payload.to = Math.trunc(Number(params.to));
  if (params.title !== undefined && params.title !== null) {
    payload.title = String(params.title).trim().slice(0, 200);
  }
  if (params.urls) {
    if (!Array.isArray(params.urls)) throw new Error("urls must be array");
    if (params.urls.length > 1000) throw new Error("too many urls");
    if (!params.urls.every((u) => typeof u === "string")) throw new Error("urls must be strings");
    const cleaned = params.urls.map((u) => u.trim()).filter(Boolean);
    if (cleaned.length === 0) throw new Error("urls empty after trim");
    payload.urls = cleaned;
  }
  if (params.voice !== undefined && params.voice !== null) {
    const v = String(params.voice).trim();
    if (!v) throw new Error("voice must be non-empty");
    payload.voice = v.slice(0, 100);
  }
  if (params.dialogueVoice !== undefined && params.dialogueVoice !== null) {
    const dv = String(params.dialogueVoice).trim().slice(0, 100);
    if (dv) payload.dialogueVoice = dv; // "" stays unset -> backend applies the store fallback
  }
  if (params.author !== undefined && params.author !== null) {
    const a = String(params.author).trim().slice(0, 200);
    if (a) payload.author = a;
  }
  if (params.normalizeAudio !== undefined && params.normalizeAudio !== null) payload.normalizeAudio = Boolean(params.normalizeAudio);
  if (params.trimSilence !== undefined && params.trimSilence !== null) payload.trimSilence = Boolean(params.trimSilence);
  if (params.parallel !== undefined && params.parallel !== null) payload.parallel = Math.trunc(Number(params.parallel));
  if (params.retries !== undefined && params.retries !== null) payload.retries = Math.trunc(Number(params.retries));
  if (params.chunkSize !== undefined && params.chunkSize !== null)
    payload.chunkSize = Math.trunc(Number(params.chunkSize));
  if (params.format !== undefined && params.format !== null) {
    const f = String(params.format).trim().toLowerCase();
    if (f !== "mp3" && f !== "m4b" && f !== "m4a") throw new Error("format must be mp3, m4b or m4a");
    payload.format = f;
  }
  if (params.outputDir) {
    const od = String(params.outputDir).trim();
    if (od.includes("..") || od.includes("\0")) throw new Error("outputDir invalid");
    payload.outputDir = od;
  }
  return callSidecar("buildAudio", payload, opts);
}

/** RPC method names the GUI can hard-stop (must match Rust CANCELABLE_METHODS). */
export const CANCEL_METHODS_AUDIO = ["buildAudio", "build_audio", "buildAudiobook"];
export const CANCEL_METHODS_FETCH = ["fetchChapters"];
export const CANCEL_METHODS_EPUB = ["buildEpub", "build_epub"];

/**
 * Hard-stop running backend jobs (Stop buttons). Kills the Python sidecar
 * process tree for the given RPC methods via Rust `cancel_sidecar_job`;
 * omitted methods = all cancelable. Resume is safe: the pipeline
 * re-verifies/regenerates existing artifacts on the next run.
 * Returns the number of killed processes (best-effort, never throws).
 */
export async function cancelSidecarJob(methods?: string[]): Promise<number> {
  try {
    return await invoke<number>("cancel_sidecar_job", { methods });
  } catch (e) {
    console.warn("cancel_sidecar_job failed", e);
    return 0;
  }
}

/** Open a file/folder via Tauri opener only (H3 — no shell|open, no file:// fallback). */
export async function openPath(path: string): Promise<void> {
  if (!path || !path.trim()) return;
  const p = path.trim();
  await invoke("plugin:opener|open_path", { path: p });
}

/** Reveal a file (or folder) in the system file manager. Best UX for "Open folder". */
export async function revealPath(path: string): Promise<void> {
  if (!path || !path.trim()) return;
  await invoke("plugin:opener|reveal_item_in_dir", { paths: [path.trim()] });
}

/**
 * Settings store helpers — mirrors `core/config.py:DEFAULT_STORE` via JSON-RPC.
 * AD-10 single source `store.json` via `core/config.py:load_store`/`save_store`.
 * Use `getStore` on mount to prefill Settings form, `setStore` on blur to persist.
 *
 * Valid patch keys (canonical, kebab/snake normalized by Core):
 * - `voice` string ≤100 trimmed (e.g. "pl-PL-ZofiaNeural")
 * - `rate` string pattern `^[+-]?\d+%$` clamped -100..+100 with `%` (e.g. "+0%")
 * - `parallel` int 1-6 (UI shows 2-3, clamped 1-6)
 * - `chunk-size` / `chunk_size` int 500-5000
 * - `retries` int 1-10
 * - `scrapeDelay` / `scrape_delay` int 0-20000 (preset 3000/4000/5000/custom)
 * - `safeMode` / `safe_mode` bool
 * - `keepEPUB` / `keepMP3` / `keepM4B` bool
 * - `outputDir` / `output_dir` string ≤260 ("" = backend default; no `..`/NUL)
 * - `engine` "auto" | "edge" | "local" (auto = local Piper on fast CPUs once downloaded)
 * - `localVoice` curated Piper voice id ("" = default voice)
 * - `dialogueVoice` Edge voice id quoted dialogue is read with ("" = single voice)
 * - `normalizeAudio` bool — loudnorm -16 LUFS podcast level per finished chapter
 * - `trimSilence` bool — trim leading/trailing ≥-60 dB silence per chapter
 * Persist via atomic `.tmp` replace — no polling, no direct frontend file write.
 */
export async function getStore(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("getStore", {}, opts);
}

export async function setStore(
  patch: Record<string, unknown>,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  return callSidecar("setStore", patch, opts);
}

/** Local (Piper) TTS status: curated voices, download state, models dir. */
export async function localVoices(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("localVoices", {}, opts);
}

/** Kokoro TTS status: curated voices, model download state, models dir. */
export async function kokoroVoices(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("kokoroVoices", {}, opts);
}

/**
 * The Edge voice catalogue (hundreds of voices) — used by the searchable
 * voice picker in Settings. The sidecar fetches it from edge-tts.
 */
export async function listVoices(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("listVoices", {}, opts);
}

/** The recent searches (per user, kept by the backend). */
export async function getSearchHistory(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("getSearchHistory", {}, opts);
}

/** Remember a search — the most recent one first. */
export async function addSearchHistory(
  query: string,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  return callSidecar("addSearchHistory", { query: String(query ?? "") }, opts);
}

/** Forget every remembered search. */
export async function clearSearchHistory(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("clearSearchHistory", {}, opts);
}

/** The audiobooks that were produced (the per-user library). */
export async function getLibrary(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("getLibrary", {}, opts);
}

/** Add (or replace) a library entry — the same path is replaced. */
export async function addLibraryEntry(
  entry: {
    path: string;
    title?: string;
    author?: string;
    cover?: string;
    format?: string;
    size?: number;
    chapters?: number;
    sourceUrl?: string;
  },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  return callSidecar("addLibraryEntry", { ...entry }, opts);
}

/** Drop a library entry (the file on disk is NOT deleted). */
export async function removeLibraryEntry(
  path: string,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  return callSidecar("removeLibraryEntry", { path: String(path ?? "") }, opts);
}

/** The pronunciation dictionary: how a word should be read. */
export async function getPronunciation(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("getPronunciation", {}, opts);
}

/** Replace the pronunciation dictionary. */
export async function setPronunciation(
  entries: Array<{ from: string; to: string }>,
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  return callSidecar("setPronunciation", { entries }, opts);
}

/**
 * Drop one chapter's audio artifacts so the next build regenerates just
 * that chapter (every other chapter is resumed from the existing parts).
 */
export async function rebuildChapter(
  params: { audioDir: string; chapter: number },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  return callSidecar(
    "rebuildChapter",
    { audioDir: String(params.audioDir ?? ""), chapter: Number(params.chapter) },
    opts
  );
}

/**
 * Download the optional local TTS engine (Piper + numpy + onnxruntime,
 * ~60 MB). The app tier ships without it — it is fetched the first time
 * the user wants the local engine. Idempotent: a cached engine returns
 * immediately.
 */
export async function ensureLocalEngine(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("ensureLocalEngine", {}, opts);
}

/**
 * Download the optional Kokoro engine packages (kokoro-onnx + onnxruntime
 * + phonemizer, ~65 MB). Idempotent: a cached engine returns immediately.
 */
export async function ensureKokoroEngine(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("ensureKokoroEngine", {}, opts);
}

/**
 * Detect the NVIDIA GPU and fetch the CUDA tier for Kokoro (onnxruntime-gpu
 * + CUDA/cuDNN wheels, ~1.2 GB). On a machine without a card this resolves
 * to { active: false } instead of downloading anything.
 */
export async function ensureKokoroGpu(opts?: { signal?: AbortSignal }): Promise<RpcResponse> {
  return callSidecar("ensureKokoroGpu", {}, opts);
}

/**
 * Download the Kokoro weights (`kokoro-v1.0.onnx` ~310 MB + the 27 MB voice
 * pack) into the models directory. `force` re-downloads a present-but-broken
 * model.
 */
export async function downloadKokoroModel(
  opts?: { signal?: AbortSignal; force?: boolean }
): Promise<RpcResponse> {
  const params: Record<string, unknown> = {};
  if (opts?.force) params.force = true;
  return callSidecar("downloadKokoroModel", params, opts);
}

/**
 * Synthesize a short sample of a voice so Settings can play it before a
 * full build. Backend writes `_preview/voice_sample.mp3` next to the
 * default output and returns { path, engine, durationMs }; the caller
 * plays `convertFileSrc(path)`.
 * - engine omitted → store fallback; "local" requires a downloaded Piper voice
 * - text ≤500 chars, non-empty (backend truncates)
 */
export async function previewVoice(
  params: {
    text: string;
    voice?: string | null;
    rate?: string | null;
    engine?: string | null;
    localVoice?: string | null;
    kokoroVoice?: string | null;
  },
  opts?: { signal?: AbortSignal }
): Promise<RpcResponse> {
  const payload: Record<string, unknown> = {};
  const text = String(params.text ?? "").trim();
  if (!text) throw new Error("text must be non-empty");
  payload.text = text.slice(0, 500);
  if (params.voice !== undefined && params.voice !== null) {
    const v = String(params.voice).trim().slice(0, 100);
    if (v) payload.voice = v;
  }
  if (params.rate !== undefined && params.rate !== null && String(params.rate).trim()) payload.rate = String(params.rate).trim();
  if (params.engine !== undefined && params.engine !== null) {
    const e = String(params.engine).trim().toLowerCase();
    if (e) payload.engine = e;
  }
  if (params.localVoice !== undefined) {
    // an empty string means "the default Piper voice" and must be sent as
    // such — dropping it made the backend fall back to the STORED voice, so
    // the sample could play a different voice than the one on screen
    const lv = String(params.localVoice ?? "").trim();
    payload.localVoice = lv;
  }
  if (params.kokoroVoice !== undefined) {
    // Kokoro ids are a separate namespace from Piper ids: sending a Kokoro
    // voice through `localVoice` made the backend reject it as an unknown
    // PIPER voice ("unknown local voice 'bm_daniel'").
    payload.kokoroVoice = String(params.kokoroVoice ?? "").trim();
  }
  return callSidecar("previewVoice", payload, opts);
}

/** Download a curated Piper voice (~63–115 MB) into the models directory. */
export async function downloadLocalVoice(
  voice: string,
  opts?: { signal?: AbortSignal; force?: boolean }
): Promise<RpcResponse> {
  const params: Record<string, unknown> = { voice };
  if (opts?.force) params.force = true;
  return callSidecar("downloadLocalVoice", params, opts);
}

// Type guards for fetchChapter(s) responses — strict shape
export function isFetchChapterResult(res: RpcResponse): boolean {
  if (!res.result || typeof res.result !== "object") return false;
  const r = res.result as Record<string, unknown>;
  return typeof r.html === "string" && typeof r.url === "string" && "text" in r;
}
export function isFetchChaptersResult(res: RpcResponse): boolean {
  if (!res.result || typeof res.result !== "object") return false;
  const r = res.result as Record<string, unknown>;
  return Array.isArray(r.chapters) && typeof r.total === "number" && typeof r.skipped === "number";
}
export function isPreviewResult(res: RpcResponse): boolean {
  if (!res.result || typeof res.result !== "object") return false;
  const r = res.result as Record<string, unknown>;
  return typeof r.html === "string" && typeof r.text === "string" && typeof r.originalHtml === "string";
}
export function isSelectorsResult(res: RpcResponse): boolean {
  if (!res.result || typeof res.result !== "object") return false;
  const r = res.result as Record<string, unknown>;
  return typeof r.site === "string" && "start" in r && "end" in r;
}
export function isFiltersResult(res: RpcResponse): boolean {
  if (!res.result || typeof res.result !== "object") return false;
  const r = res.result as Record<string, unknown>;
  return Array.isArray(r.filters);
}
export function isEpubResult(res: RpcResponse): boolean {  if (!res.result || typeof res.result !== "object") return false;
  const r = res.result as Record<string, unknown>;
  const hasPath = typeof r.path === "string";
  const hasSize = typeof r.size === "number";
  const hasEpubCheck =
    typeof r.epubcheck_ok === "boolean" ||
    typeof (r as Record<string, unknown>).epubcheckOk === "boolean";
  const hasCount =
    typeof (r as Record<string, unknown>).chapter_count === "number" ||
    typeof (r as Record<string, unknown>).chapterCount === "number";
  const hasMessages = Array.isArray(r.messages);
  return hasPath && hasSize && hasEpubCheck && hasCount && hasMessages;
}
export function isAudioResult(res: RpcResponse): boolean {
  if (!res.result || typeof res.result !== "object") return false;
  const r = res.result as Record<string, unknown>;
  return (
    typeof r.audio_dir === "string" &&
    typeof r.chapter_count === "number" &&
    Array.isArray(r.chapters) &&
    typeof r.format === "string"
  );
}

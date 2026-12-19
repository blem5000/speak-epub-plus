import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";

const mockCallSidecar = vi.fn();

vi.mock("@/lib/sidecar", async () => {
  const actual = await vi.importActual<typeof import("@/lib/sidecar")>("@/lib/sidecar");
  return {
    ...actual,
    callSidecar: (...args: unknown[]) => mockCallSidecar(...args),
    getStore: vi.fn().mockResolvedValue({ id: "1", result: {} }),
    buildEpub: vi.fn().mockResolvedValue({ id: "1", result: { path: "x.epub", size: 1 } }),
  };
});

const results = [
  {
    site: "novelphoenix",
    title: "Pierwsza książka",
    url: "https://www.novelphoenix.com/a",
    link: "https://www.novelphoenix.com/a",
    chapters: 3,
  },
  {
    site: "novelphoenix",
    title: "Druga książka",
    url: "https://www.novelphoenix.com/b",
    link: "https://www.novelphoenix.com/b",
    chapters: 2,
  },
];

vi.mock("@/hooks/useDebouncedSearch", () => ({
  useDebouncedSearch: () => ({ searching: false, results, error: null }),
}));
// the list is configurable per test; default empty (no selection)
let chapterListMock: Array<{ index: number; title: string; url: string }> = [];
vi.mock("@/hooks/useChapterList", () => ({
  useChapterList: () => ({ loading: false, list: chapterListMock, error: null, cover: null }),
}));
let fetchingMock = false;
vi.mock("@/hooks/useFetcher", () => ({
  useFetcher: () => ({
    fetching: fetchingMock,
    logs: [],
    throttle: { tier: "polite", delay: 4000 },
    statuses: {},
    partStatuses: {},
    progress: { done: 0, total: 0 },
    elapsedSec: 0,
    badge: null,
    error: null,
    start: vi.fn(),
    abort: vi.fn(),
    appendLogs: vi.fn(),
    setStatuses: vi.fn(),
    setPartStatuses: vi.fn(),
  }),
}));

import App from "./App";

describe("App — batch queue", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    chapterListMock = [];
    fetchingMock = false;
    // the App asks for the saved selection on mount
    mockCallSidecar.mockResolvedValue({ id: "1", result: {} });
  });

  it("adds a novel from the results table to the queue", async () => {
    const user = userEvent.setup();
    render(<App />);
    await waitFor(() => expect(screen.getByTestId("queue-add-0")).toBeInTheDocument());
    await user.click(screen.getByTestId("queue-add-0"));
    // the queue lives on its own page: the tab is enabled once it has items
    await user.click(screen.getByTestId("sidebar-nav-queue"));
    await waitFor(() => expect(screen.getByTestId("queue-panel")).toBeInTheDocument());
    expect(screen.getByTestId("queue-item-https://www.novelphoenix.com/a")).toBeInTheDocument();
  });

  it("converts the queued novels one after another", async () => {
    const user = userEvent.setup();
    mockCallSidecar.mockImplementation(async (method: string) => {
      if (method === "listChapters") {
        return {
          id: "1",
          result: {
            chapters: [
              { index: 1, title: "Rozdział 1", url: "https://x.test/c1" },
              { index: 2, title: "Rozdział 2", url: "https://x.test/c2" },
            ],
            cover_url: "https://x.test/cover.jpg",
          },
        };
      }
      if (method === "fetchChapters") return { id: "1", result: { ok: true } };
      if (method === "buildAudio") {
        return {
          id: "1",
          result: {
            audio_dir: "out/dir",
            chapter_count: 2,
            part_count: 2,
            chapters: [],
            format: "m4b",
            audiobook: { path: "out/book.m4b", size: 10, format: "m4b" },
          },
        };
      }
      return { id: "1", result: {} };
    });

    render(<App />);
    await waitFor(() => expect(screen.getByTestId("queue-add-0")).toBeInTheDocument());
    await user.click(screen.getByTestId("queue-add-0"));
    await user.click(screen.getByTestId("sidebar-nav-queue"));
    await waitFor(() => expect(screen.getByTestId("queue-panel")).toBeInTheDocument());
    await user.click(screen.getByTestId("queue-convert"));

    await waitFor(() => {
      const methods = mockCallSidecar.mock.calls.map((c) => c[0]);
      expect(methods).toContain("listChapters");
      expect(methods).toContain("fetchChapters");
      expect(methods).toContain("buildAudio");
    });
    const buildCall = mockCallSidecar.mock.calls.find((c) => c[0] === "buildAudio");
    expect(buildCall?.[1]).toMatchObject({
      novelUrl: "https://www.novelphoenix.com/a",
      from: 1,
      to: 2,
      coverUrl: "https://x.test/cover.jpg",
    });
    await waitFor(() =>
      expect(screen.getByTestId("queue-status-https://www.novelphoenix.com/a").textContent).toMatch(
        /Gotowe|Done/
      )
    );
  });

  it("records a failing book and continues with the next one", async () => {
    const user = userEvent.setup();
    let listCalls = 0;
    mockCallSidecar.mockImplementation(async (method: string) => {
      if (method === "listChapters") {
        listCalls += 1;
        if (listCalls === 1) throw new Error("list failed");
        return { id: "1", result: { chapters: [{ index: 1, title: "Rozdział 1", url: "https://x.test/c1" }] } };
      }
      if (method === "fetchChapters") return { id: "1", result: { ok: true } };
      if (method === "buildAudio") return { id: "1", result: { audio_dir: "out", chapter_count: 1, part_count: 1, chapters: [], format: "m4b", audiobook: null } };
      return { id: "1", result: {} };
    });

    render(<App />);
    await waitFor(() => expect(screen.getByTestId("queue-add-0")).toBeInTheDocument());
    await user.click(screen.getByTestId("queue-add-0"));
    await user.click(screen.getByTestId("sidebar-nav-queue"));
    await waitFor(() => expect(screen.getByTestId("queue-panel")).toBeInTheDocument());
    await user.click(screen.getByTestId("queue-convert"));

    await waitFor(() =>
      expect(screen.getByTestId("queue-status-https://www.novelphoenix.com/a").textContent).toContain(
        "list failed"
      )
    );
  });
  it("shows a Stop button while the batch runs and stops after the current book", async () => {
    const user = userEvent.setup();
    let buildCalls = 0;
    const gate: { release: null | (() => void) } = { release: null };

    mockCallSidecar.mockImplementation(async (method: string) => {
      if (method === "listChapters") {
        return {
          id: "1",
          result: { chapters: [{ index: 1, title: "Rozdział 1", url: "https://x.test/c1" }] },
        };
      }
      if (method === "fetchChapters") return { id: "1", result: { ok: true } };
      if (method === "buildAudio") {
        buildCalls += 1;
        if (buildCalls === 1) {
          // hold the first book open so the Stop button is observable
          await new Promise<void>((resolve) => {
            gate.release = resolve;
          });
        }
        return {
          id: "1",
          result: { audio_dir: "out", chapter_count: 1, part_count: 1, chapters: [], format: "m4b", audiobook: null },
        };
      }
      if (method === "cancelSidecarJob") return { id: "1", result: 1 };
      return { id: "1", result: {} };
    });

    render(<App />);
    await waitFor(() => expect(screen.getByTestId("queue-add-0")).toBeInTheDocument());
    // two books queued: the stop must prevent the second one from starting
    await user.click(screen.getByTestId("queue-add-0"));
    await user.click(screen.getByTestId("queue-add-1"));
    await user.click(screen.getByTestId("sidebar-nav-queue"));
    await waitFor(() => expect(screen.getByTestId("queue-panel")).toBeInTheDocument());

    await user.click(screen.getByTestId("queue-convert"));
    // regression: the batch had no Stop at all
    await waitFor(() => expect(screen.getByTestId("queue-stop")).toBeInTheDocument());
    await user.click(screen.getByTestId("queue-stop"));

    gate.release?.();
    await waitFor(() => expect(screen.queryByTestId("queue-stop")).toBeNull());
    // the second book must never be requested
    const listed = mockCallSidecar.mock.calls.filter((c) => c[0] === "listChapters");
    expect(listed.length).toBe(1);
  });
});

describe("App — queue page hosts the running job", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    fetchingMock = false;
    chapterListMock = [
      { index: 1, title: "Chapter 1", url: "https://www.novelphoenix.com/a/1" },
      { index: 2, title: "Chapter 2", url: "https://www.novelphoenix.com/a/2" },
    ];
    mockCallSidecar.mockImplementation(async (method: string) => {
      if (method === "getSelection")
        return { id: "0", result: { selection: [], from: 1, to: 2, url: "https://www.novelphoenix.com/a" } };
      return { id: "0", result: {} };
    });
  });

  it("starting the wizard flips to the queue page and offers Stop there", async () => {
    const user = userEvent.setup();
    // hold listChapters open so the job stays running (getSelection must
    // still answer or the wizard has nothing selected to start)
    mockCallSidecar.mockImplementation(async (method: string) => {
      if (method === "getSelection")
        return { id: "0", result: { selection: [], from: 1, to: 2, url: "https://www.novelphoenix.com/a" } };
      if (method === "listChapters") return await new Promise(() => {});
      return { id: "1", result: {} };
    });
    render(<App />);
    await waitFor(() => expect(screen.getByTestId("queue-add-0")).toBeInTheDocument());
    // the wizard is on the Convert page
    await user.click(screen.getByTestId("sidebar-nav-convert"));
    await waitFor(() => expect(screen.getByTestId("wizard-options")).toBeInTheDocument());
    // the fetcher reports "in progress" while listChapters hangs
    fetchingMock = true;
    await user.click(screen.getByTestId("range-start"));
    // the app switches to the Queue page, where progress lives
    await waitFor(() => expect(screen.getByTestId("page-queue")).not.toHaveAttribute("hidden"));
    expect(screen.getByTestId("sidebar-nav-queue")).toHaveAttribute("aria-current", "page");
    // and Stop is reachable there without going back
    expect(await screen.findByTestId("page-queue-stop")).toBeInTheDocument();
  });

  it("switching pages never scrolls the document", async () => {
    const user = userEvent.setup();
    const spy = vi.fn();
    window.HTMLElement.prototype.scrollIntoView = spy;
    render(<App />);
    await user.click(screen.getByTestId("sidebar-nav-advanced"));
    await user.click(screen.getByTestId("sidebar-settings"));
    await user.click(screen.getByTestId("sidebar-nav-convert"));
    expect(spy).not.toHaveBeenCalled();
  });
});

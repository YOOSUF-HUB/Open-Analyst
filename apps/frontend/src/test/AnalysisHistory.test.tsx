import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import {
  AnalysisHistory,
  DELETE_CONFIRM_MS,
} from "@/components/analysis/AnalysisHistory";
import { formatTimestamp } from "@/lib/analysis";
import { ApiError, deleteAnalysis, listAnalyses } from "@/services/api";
import type {
  AnalysisListResponse,
  AnalysisOperation,
  AnalysisRecordSummary,
  ListAnalysesOptions,
} from "@/types/analysis";

// Keep the real ApiError so error mapping runs exactly as in the app.
vi.mock("@/services/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/services/api")>()),
  listAnalyses: vi.fn(),
  deleteAnalysis: vi.fn(),
}));

const mockList = vi.mocked(listAnalyses);
const mockDelete = vi.mocked(deleteAnalysis);

const DATASET_ID = "15642839-a27c-43fc-9c3c-1455266ffb65";
const OPERATIONS: AnalysisOperation[] = ["filter", "sort", "aggregate", "describe", "correlate"];

function summary(index: number, overrides: Partial<AnalysisRecordSummary> = {}): AnalysisRecordSummary {
  return {
    record_id: `rec-${index}`,
    operation: OPERATIONS[index % OPERATIONS.length],
    status: "completed",
    error_message: null,
    created_at: `2026-12-05T13:${String(59 - (index % 60)).padStart(2, "0")}:00Z`,
    completed_at: `2026-12-05T13:${String(59 - (index % 60)).padStart(2, "0")}:01Z`,
    ...overrides,
  };
}

/** A tiny in-memory backend: newest first, paged like the real endpoint. */
let store: AnalysisRecordSummary[] = [];

function page(datasetId: string, options: ListAnalysesOptions = {}): AnalysisListResponse {
  const limit = options.limit ?? 50;
  const offset = options.offset ?? 0;
  return {
    dataset_id: datasetId,
    records: store.slice(offset, offset + limit),
    total: store.length,
    limit,
    offset,
  };
}

function seed(count: number) {
  store = Array.from({ length: count }, (_, i) => summary(i));
}

const callbacks = {
  onSelect: vi.fn<(id: string) => void>(),
  onDeleted: vi.fn<(id: string) => void>(),
  onDatasetNotFound: vi.fn<() => void>(),
};

function renderHistory(props: { refreshKey?: number; selectedRecordId?: string | null; datasetId?: string } = {}) {
  const element = (p: typeof props) => (
    <AnalysisHistory
      datasetId={p.datasetId ?? DATASET_ID}
      refreshKey={p.refreshKey ?? 0}
      selectedRecordId={p.selectedRecordId ?? null}
      {...callbacks}
    />
  );
  const utils = render(element(props));
  return { ...utils, rerenderWith: (next: typeof props) => utils.rerender(element(next)) };
}

const entries = () => within(screen.getByRole("list")).getAllByRole("listitem");
const lastListOptions = () => mockList.mock.calls[mockList.mock.calls.length - 1][1];

beforeEach(() => {
  vi.clearAllMocks();
  seed(3);
  mockList.mockImplementation(async (datasetId, options) => page(datasetId, options));
  mockDelete.mockImplementation(async (id) => {
    store = store.filter((record) => record.record_id !== id);
    return { message: "Analysis record deleted.", record_id: id };
  });
});

afterEach(() => {
  vi.useRealTimers();
});

// ---------------------------------------------------------------------------

describe("listing", () => {
  it("loads the first page of summaries", async () => {
    renderHistory();
    expect(screen.getByText("Loading history…")).toBeInTheDocument();
    expect(await screen.findAllByRole("listitem")).toHaveLength(3);
    expect(mockList).toHaveBeenCalledWith(DATASET_ID, { limit: 10, offset: 0 });
  });

  it("shows operation, status, local time and a failed entry's error", async () => {
    store = [
      summary(0, {
        operation: "describe",
        status: "failed",
        error_message: "The dataset's stored file could not be found.",
        completed_at: null,
      }),
      summary(1, { operation: "correlate", status: "running", completed_at: null }),
    ];
    renderHistory();
    const [failed, running] = await screen.findAllByRole("listitem");
    expect(within(failed).getByText("Describe")).toBeInTheDocument();
    expect(within(failed).getByText("Failed")).toBeInTheDocument();
    expect(within(failed).getByText(formatTimestamp(store[0].created_at))).toBeInTheDocument();
    expect(within(failed).getByText("The dataset's stored file could not be found.")).toBeInTheDocument();
    expect(within(running).getByText("Correlate")).toBeInTheDocument();
    expect(within(running).getByText("Running")).toBeInTheDocument();
  });

  it("shows an empty state", async () => {
    seed(0);
    renderHistory();
    expect(await screen.findByText("No analyses yet — run one to see it here.")).toBeInTheDocument();
    expect(screen.queryByRole("list")).not.toBeInTheDocument();
  });

  it("marks the selected entry and reports clicks", async () => {
    const user = userEvent.setup();
    renderHistory({ selectedRecordId: "rec-1" });
    await screen.findAllByRole("listitem");
    const [first, second] = entries();
    expect(within(second).getByRole("button", { name: /^Sort/ })).toHaveAttribute("aria-current", "true");
    expect(within(first).getByRole("button", { name: /^Filter/ })).not.toHaveAttribute("aria-current");

    await user.click(within(first).getByRole("button", { name: /^Filter/ }));
    expect(callbacks.onSelect).toHaveBeenCalledWith("rec-0");
  });
});

describe("pagination", () => {
  it("pages through 10 entries at a time", async () => {
    const user = userEvent.setup();
    seed(23);
    renderHistory();
    expect(await screen.findByText("1–10 of 23")).toBeInTheDocument();
    const previous = screen.getByRole("button", { name: "Previous" });
    const next = screen.getByRole("button", { name: "Next" });
    expect(previous).toBeDisabled();

    await user.click(next);
    expect(await screen.findByText("11–20 of 23")).toBeInTheDocument();
    expect(lastListOptions()).toEqual({ limit: 10, offset: 10 });

    await user.click(next);
    expect(await screen.findByText("21–23 of 23")).toBeInTheDocument();
    expect(entries()).toHaveLength(3);
    expect(next).toBeDisabled();

    await user.click(previous);
    expect(await screen.findByText("11–20 of 23")).toBeInTheDocument();
  });

  it("has no pager for 10 entries or fewer", async () => {
    seed(10);
    renderHistory();
    expect(await screen.findAllByRole("listitem")).toHaveLength(10);
    expect(screen.queryByRole("button", { name: "Next" })).not.toBeInTheDocument();
  });

  it("goes back to the first page and reloads when refreshKey changes", async () => {
    const user = userEvent.setup();
    seed(15);
    const { rerenderWith } = renderHistory({ refreshKey: 0 });
    await screen.findByText("1–10 of 15");
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByText("11–15 of 15");

    store = [summary(99, { operation: "aggregate" }), ...store];
    rerenderWith({ refreshKey: 1 });
    expect(await screen.findByText("1–10 of 16")).toBeInTheDocument();
    expect(within(entries()[0]).getByText("Aggregate")).toBeInTheDocument();
    expect(lastListOptions()).toEqual({ limit: 10, offset: 0 });
  });

  it("reloads the current page on Refresh", async () => {
    const user = userEvent.setup();
    seed(15);
    renderHistory();
    await screen.findByText("1–10 of 15");
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByText("11–15 of 15");
    const calls = mockList.mock.calls.length;

    await user.click(screen.getByRole("button", { name: "Refresh history" }));
    await waitFor(() => expect(mockList.mock.calls.length).toBe(calls + 1));
    expect(lastListOptions()).toEqual({ limit: 10, offset: 10 });
    expect(await screen.findByText("11–15 of 15")).toBeInTheDocument();
  });

  it("ignores a response that arrives after the dataset changed", async () => {
    let resolveFirst: (value: AnalysisListResponse) => void = () => {};
    mockList.mockImplementationOnce(
      () => new Promise<AnalysisListResponse>((resolve) => (resolveFirst = resolve)),
    );
    const { rerenderWith } = renderHistory({ datasetId: "dataset-a" });
    rerenderWith({ datasetId: "dataset-b" });
    expect(await screen.findAllByRole("listitem")).toHaveLength(3);

    await act(async () => {
      resolveFirst({ dataset_id: "dataset-a", records: [summary(50)], total: 1, limit: 10, offset: 0 });
    });
    expect(entries()).toHaveLength(3);
    expect(mockList).toHaveBeenLastCalledWith("dataset-b", { limit: 10, offset: 0 });
  });
});

describe("delete", () => {
  it("needs a second click to confirm, then deletes and reloads", async () => {
    const user = userEvent.setup();
    renderHistory();
    await screen.findAllByRole("listitem");

    await user.click(screen.getByRole("button", { name: "Delete Sort analysis" }));
    expect(mockDelete).not.toHaveBeenCalled();
    const confirm = screen.getByRole("button", { name: "Confirm delete Sort analysis" });
    expect(confirm).toHaveTextContent("Confirm?");

    await user.click(confirm);
    expect(mockDelete).toHaveBeenCalledWith("rec-1");
    await waitFor(() => expect(entries()).toHaveLength(2));
    expect(callbacks.onDeleted).toHaveBeenCalledWith("rec-1");
    expect(screen.queryByText("Sort")).not.toBeInTheDocument();
  });

  it("disarms the confirmation after a few seconds", async () => {
    renderHistory();
    await screen.findAllByRole("listitem");
    vi.useFakeTimers();

    fireEvent.click(screen.getByRole("button", { name: "Delete Filter analysis" }));
    expect(screen.getByRole("button", { name: "Confirm delete Filter analysis" })).toBeInTheDocument();
    act(() => vi.advanceTimersByTime(DELETE_CONFIRM_MS));
    expect(screen.getByRole("button", { name: "Delete Filter analysis" })).toBeInTheDocument();
    expect(mockDelete).not.toHaveBeenCalled();
  });

  it("steps back a page when the last entry of the last page is deleted", async () => {
    const user = userEvent.setup();
    seed(11);
    renderHistory();
    await screen.findByText("1–10 of 11");
    await user.click(screen.getByRole("button", { name: "Next" }));
    await screen.findByText("11–11 of 11");

    await user.click(screen.getByRole("button", { name: /^Delete/ }));
    await user.click(screen.getByRole("button", { name: /^Confirm delete/ }));
    await waitFor(() => expect(entries()).toHaveLength(10));
    expect(lastListOptions()).toEqual({ limit: 10, offset: 0 });
    expect(screen.queryByRole("button", { name: "Next" })).not.toBeInTheDocument();
  });

  it("treats a 404 as already deleted and reloads", async () => {
    const user = userEvent.setup();
    mockDelete.mockImplementationOnce(async (id) => {
      store = store.filter((record) => record.record_id !== id);
      throw new ApiError(404, `Analysis ${id} not found.`);
    });
    renderHistory();
    await screen.findAllByRole("listitem");
    await user.click(screen.getByRole("button", { name: "Delete Filter analysis" }));
    await user.click(screen.getByRole("button", { name: "Confirm delete Filter analysis" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("This analysis was already deleted.");
    expect(callbacks.onDeleted).toHaveBeenCalledWith("rec-0");
    await waitFor(() => expect(entries()).toHaveLength(2));
  });

  it("keeps the entry and shows the error when delete fails", async () => {
    const user = userEvent.setup();
    mockDelete.mockRejectedValueOnce(new ApiError(0, "Cannot reach the server. Check that the backend is running."));
    renderHistory();
    await screen.findAllByRole("listitem");
    await user.click(screen.getByRole("button", { name: "Delete Filter analysis" }));
    await user.click(screen.getByRole("button", { name: "Confirm delete Filter analysis" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Cannot reach the server.");
    expect(callbacks.onDeleted).not.toHaveBeenCalled();
    expect(entries()).toHaveLength(3);
  });
});

describe("errors", () => {
  it("shows a load error with Retry", async () => {
    const user = userEvent.setup();
    mockList.mockRejectedValueOnce(new ApiError(500, "Internal server error"));
    renderHistory();
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("Internal server error");

    await user.click(within(alert).getByRole("button", { name: "Retry" }));
    expect(await screen.findAllByRole("listitem")).toHaveLength(3);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("reports a missing dataset", async () => {
    mockList.mockRejectedValueOnce(new ApiError(404, `Dataset ${DATASET_ID} not found.`));
    renderHistory();
    expect(await screen.findByRole("alert")).toHaveTextContent("This dataset no longer exists.");
    expect(callbacks.onDatasetNotFound).toHaveBeenCalledTimes(1);
  });

  it("keeps the last loaded page visible when a reload fails", async () => {
    const user = userEvent.setup();
    renderHistory();
    await screen.findAllByRole("listitem");
    mockList.mockRejectedValueOnce(new ApiError(0, "Cannot reach the server. Check that the backend is running."));

    await user.click(screen.getByRole("button", { name: "Refresh history" }));
    expect(await screen.findByRole("alert")).toHaveTextContent("Cannot reach the server.");
    expect(entries()).toHaveLength(3);
  });
});

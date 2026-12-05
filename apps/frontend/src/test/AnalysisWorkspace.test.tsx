import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { afterEach, beforeEach, describe, it, expect, vi } from "vitest";
import { AnalysisWorkspace } from "@/components/analysis/AnalysisWorkspace";
import {
  ApiError,
  deleteAnalysis,
  getAnalysis,
  listAnalyses,
  submitAnalysis,
} from "@/services/api";
import type {
  AnalysisListResponse,
  AnalysisRecordResponse,
  AnalysisRecordSummary,
} from "@/types/analysis";
import type { ColumnProfile } from "@/types/dataset";

// Keep the real ApiError so error mapping runs exactly as in the app.
vi.mock("@/services/api", async (importOriginal) => ({
  ...(await importOriginal<typeof import("@/services/api")>()),
  submitAnalysis: vi.fn(),
  getAnalysis: vi.fn(),
  listAnalyses: vi.fn(),
  deleteAnalysis: vi.fn(),
}));
vi.mock("echarts-for-react", () => ({ default: () => <div data-testid="echarts" /> }));

const mockSubmit = vi.mocked(submitAnalysis);
const mockGet = vi.mocked(getAnalysis);
const mockList = vi.mocked(listAnalyses);
const mockDelete = vi.mocked(deleteAnalysis);

const DATASET_ID = "15642839-a27c-43fc-9c3c-1455266ffb65";

function column(name: string, logical_type: ColumnProfile["logical_type"]): ColumnProfile {
  return {
    name,
    logical_type,
    row_count: 4,
    non_null_count: 4,
    missing_count: 0,
    missing_percentage: 0,
    unique_count: 4,
    unique_percentage: 100,
  };
}

const COLUMNS = [column("region", "categorical"), column("revenue", "numeric"), column("units", "numeric")];

function describeRecord(id: string): AnalysisRecordResponse {
  return {
    record_id: id,
    dataset_id: DATASET_ID,
    operation: "describe",
    parameters: { operation: "describe", columns: null },
    status: "completed",
    result: {
      operation: "describe",
      columns: ["column", "count", "mean", "median", "std", "min", "max", "q1", "q3"],
      rows: [["revenue", 4, 25.1875, 20.25, 12.69, 10.0, 40.5, 18.0, 27.4375]],
      row_count: 1,
      truncated: false,
      truncation_reason: null,
      result_limit: null,
      execution_ms: 8.1,
    },
    error_message: null,
    created_at: "2026-12-05T13:34:49.359689Z",
    updated_at: "2026-12-05T13:34:49.386233Z",
    completed_at: "2026-12-05T13:34:49.386233Z",
  };
}

function failedRecord(id: string, message: string): AnalysisRecordResponse {
  return {
    ...describeRecord(id),
    status: "failed",
    result: null,
    error_message: message,
    completed_at: null,
  };
}

function toSummary(record: AnalysisRecordResponse): AnalysisRecordSummary {
  return {
    record_id: record.record_id,
    operation: record.operation,
    status: record.status,
    error_message: record.error_message,
    created_at: record.created_at,
    completed_at: record.completed_at,
  };
}

/** In-memory backend, newest first. */
let store: AnalysisRecordResponse[] = [];

function deferred<T>() {
  let resolve: (value: T) => void = () => {};
  let reject: (reason: unknown) => void = () => {};
  const promise = new Promise<T>((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const onDatasetGone = vi.fn();

async function renderWorkspace() {
  render(<AnalysisWorkspace datasetId={DATASET_ID} columns={COLUMNS} onDatasetGone={onDatasetGone} />);
  await waitFor(() => expect(mockList).toHaveBeenCalled());
  await screen.findByRole("region", { name: "Analysis history" });
}

const runButton = () => screen.getByRole("button", { name: /Run analysis|Running…/ });
const history = () => screen.getByRole("region", { name: "Analysis history" });

async function chooseDescribe(user: ReturnType<typeof userEvent.setup>) {
  await user.click(screen.getByRole("button", { name: "Describe" }));
}

beforeEach(() => {
  vi.clearAllMocks();
  store = [describeRecord("rec-old")];
  mockList.mockImplementation(async (datasetId, options = {}): Promise<AnalysisListResponse> => {
    const limit = options.limit ?? 50;
    const offset = options.offset ?? 0;
    return {
      dataset_id: datasetId,
      records: store.slice(offset, offset + limit).map(toSummary),
      total: store.length,
      limit,
      offset,
    };
  });
  mockGet.mockImplementation(async (id) => {
    const record = store.find((item) => item.record_id === id);
    if (!record) throw new ApiError(404, `Analysis ${id} not found.`);
    return record;
  });
  mockDelete.mockImplementation(async (id) => {
    store = store.filter((item) => item.record_id !== id);
    return { message: "Analysis record deleted.", record_id: id };
  });
});

afterEach(() => {
  vi.useRealTimers();
});

// ---------------------------------------------------------------------------

describe("builder", () => {
  it("starts on filter with Run disabled and says what is missing", async () => {
    const user = userEvent.setup();
    await renderWorkspace();
    expect(screen.getByRole("button", { name: "Filter" })).toHaveAttribute("aria-pressed", "true");
    expect(runButton()).toBeDisabled();
    expect(within(screen.getByRole("list", { name: "Before running" })).getByText(
      "Condition 1: choose a column.",
    )).toBeInTheDocument();
    expect(screen.getByText(/Run an analysis, or choose one from the history/)).toBeInTheDocument();

    await chooseDescribe(user);
    expect(runButton()).toBeEnabled();
    expect(screen.queryByRole("list", { name: "Before running" })).not.toBeInTheDocument();
  });
});

describe("submit", () => {
  it("shows progress, then the result, and reloads the history", async () => {
    const user = userEvent.setup();
    const pending = deferred<AnalysisRecordResponse>();
    mockSubmit.mockReturnValueOnce(pending.promise);
    await renderWorkspace();
    await chooseDescribe(user);
    const listCalls = mockList.mock.calls.length;

    await user.click(runButton());
    expect(mockSubmit).toHaveBeenCalledWith(DATASET_ID, { operation: "describe", columns: null });
    expect(runButton()).toHaveTextContent("Running…");
    expect(runButton()).toBeDisabled();
    expect(screen.getByRole("button", { name: "Sort" })).toBeDisabled();

    const record = describeRecord("rec-new");
    store = [record, ...store];
    await act(async () => pending.resolve(record));

    const result = screen.getByRole("region", { name: "Analysis result" });
    expect(within(result).getByRole("heading", { name: "Describe" })).toBeInTheDocument();
    expect(within(result).getByRole("rowheader", { name: "revenue" })).toBeInTheDocument();
    expect(runButton()).toHaveTextContent("Run analysis");
    expect(runButton()).toBeEnabled();

    await waitFor(() => expect(mockList.mock.calls.length).toBe(listCalls + 1));
    expect(mockList).toHaveBeenLastCalledWith(DATASET_ID, { limit: 10, offset: 0 });
    await waitFor(() => expect(within(history()).getAllByRole("listitem")).toHaveLength(2));
    expect(within(history()).getAllByRole("button", { current: true })).toHaveLength(1);
  });

  it("shows a validation error inline without reloading the history", async () => {
    const user = userEvent.setup();
    mockSubmit.mockRejectedValueOnce(
      new ApiError(400, "Column 'revenue' has type 'categorical', but 'describe' only supports numeric columns."),
    );
    await renderWorkspace();
    await chooseDescribe(user);
    const listCalls = mockList.mock.calls.length;

    await user.click(runButton());
    expect(await screen.findByRole("alert")).toHaveTextContent("only supports numeric columns");
    expect(mockList.mock.calls.length).toBe(listCalls);
    expect(mockGet).not.toHaveBeenCalled();
    expect(runButton()).toBeEnabled();
  });

  it("disables Run for the Retry-After period after a 503", async () => {
    const user = userEvent.setup();
    mockSubmit.mockRejectedValueOnce(
      new ApiError(503, "The server is already running the maximum number of analyses. Please retry shortly.", {
        retryAfterSeconds: 5,
      }),
    );
    await renderWorkspace();
    await chooseDescribe(user);

    vi.useFakeTimers();
    fireEvent.click(runButton());
    await act(async () => {});
    expect(screen.getByRole("alert")).toHaveTextContent(
      "The server is busy running other analyses. Try again in 5 seconds.",
    );
    expect(runButton()).toBeDisabled();

    act(() => vi.advanceTimersByTime(4999));
    expect(runButton()).toBeDisabled();
    act(() => vi.advanceTimersByTime(1));
    expect(runButton()).toBeEnabled();
  });

  it("selects the failed record after a 504 and reloads the history", async () => {
    const user = userEvent.setup();
    const timeoutMessage = "The analysis exceeded the time limit of 30 seconds.";
    mockSubmit.mockImplementationOnce(async () => {
      store = [failedRecord("rec-timeout", timeoutMessage), ...store];
      throw new ApiError(504, timeoutMessage, { analysisRecordId: "rec-timeout" });
    });
    await renderWorkspace();
    await chooseDescribe(user);

    await user.click(runButton());
    const builder = screen.getByRole("region", { name: "Analysis builder" });
    expect(await within(builder).findByRole("alert")).toHaveTextContent(
      `${timeoutMessage} Try narrowing it with filters or fewer columns.`,
    );
    expect(mockGet).toHaveBeenCalledWith("rec-timeout");

    const result = await screen.findByRole("region", { name: "Analysis result" });
    expect(within(result).getByRole("alert")).toHaveTextContent(timeoutMessage);
    await waitFor(() => expect(within(history()).getAllByRole("listitem")).toHaveLength(2));
    expect(within(history()).getByRole("button", { current: true })).toHaveTextContent("Failed");
  });

  it("offers a way back to upload when the dataset is gone", async () => {
    const user = userEvent.setup();
    mockSubmit.mockRejectedValueOnce(new ApiError(404, `Dataset ${DATASET_ID} not found.`));
    await renderWorkspace();
    await chooseDescribe(user);

    await user.click(runButton());
    expect(await screen.findByRole("alert")).toHaveTextContent("This dataset no longer exists.");
    expect(screen.queryByRole("region", { name: "Analysis builder" })).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Upload a dataset" }));
    expect(onDatasetGone).toHaveBeenCalledTimes(1);
  });

  it("reports an analysis deleted while it ran (409) and reloads the history", async () => {
    const user = userEvent.setup();
    mockSubmit.mockRejectedValueOnce(
      new ApiError(409, "Analysis record was deleted before it completed.", { analysisRecordId: "rec-gone" }),
    );
    await renderWorkspace();
    await chooseDescribe(user);
    const listCalls = mockList.mock.calls.length;

    await user.click(runButton());
    const builder = screen.getByRole("region", { name: "Analysis builder" });
    expect(await within(builder).findByRole("alert")).toHaveTextContent(
      "The analysis was deleted before it completed.",
    );
    await waitFor(() => expect(mockList.mock.calls.length).toBe(listCalls + 1));
    // The 409's record id names a deleted record: it is not opened.
    expect(mockGet).not.toHaveBeenCalled();
  });

  it("shows the network message when the backend is unreachable", async () => {
    const user = userEvent.setup();
    mockSubmit.mockRejectedValueOnce(new ApiError(0, "Cannot reach the server. Check that the backend is running."));
    await renderWorkspace();
    await chooseDescribe(user);
    await user.click(runButton());
    expect(await screen.findByRole("alert")).toHaveTextContent("Cannot reach the server.");
  });
});

describe("history selection", () => {
  it("opens a past analysis", async () => {
    const user = userEvent.setup();
    await renderWorkspace();
    await user.click(await within(history()).findByRole("button", { name: /^Describe/ }));

    expect(mockGet).toHaveBeenCalledWith("rec-old");
    const result = await screen.findByRole("region", { name: "Analysis result" });
    expect(within(result).getByRole("rowheader", { name: "revenue" })).toBeInTheDocument();
    expect(within(history()).getByRole("button", { current: true })).toHaveTextContent("Describe");
  });

  it("explains when the chosen analysis was deleted elsewhere", async () => {
    const user = userEvent.setup();
    await renderWorkspace();
    store = [];
    await user.click(await within(history()).findByRole("button", { name: /^Describe/ }));
    expect(await screen.findByText("This analysis has been deleted.")).toBeInTheDocument();
    await waitFor(() => expect(within(history()).queryAllByRole("listitem")).toHaveLength(0));
  });

  it("shows only the latest selection when responses arrive out of order", async () => {
    const user = userEvent.setup();
    store = [failedRecord("rec-b", "Second record failed."), describeRecord("rec-a")];
    const slow = deferred<AnalysisRecordResponse>();
    mockGet.mockImplementationOnce(() => slow.promise);
    await renderWorkspace();
    const [entryB, entryA] = await within(history()).findAllByRole("listitem");

    await user.click(within(entryA).getByRole("button", { name: /^Describe/ }));
    await user.click(within(entryB).getByRole("button", { name: /^Describe/ }));
    const result = await screen.findByRole("region", { name: "Analysis result" });
    expect(within(result).getByRole("alert")).toHaveTextContent("Second record failed.");

    await act(async () => slow.resolve(describeRecord("rec-a")));
    expect(within(result).getByRole("alert")).toHaveTextContent("Second record failed.");
    expect(screen.queryByRole("rowheader", { name: "revenue" })).not.toBeInTheDocument();
  });

  it("clears the result when the shown analysis is deleted", async () => {
    const user = userEvent.setup();
    await renderWorkspace();
    await user.click(await within(history()).findByRole("button", { name: /^Describe/ }));
    await screen.findByRole("region", { name: "Analysis result" });

    await user.click(within(history()).getByRole("button", { name: "Delete Describe analysis" }));
    await user.click(within(history()).getByRole("button", { name: "Confirm delete Describe analysis" }));
    await waitFor(() =>
      expect(screen.queryByRole("region", { name: "Analysis result" })).not.toBeInTheDocument(),
    );
    expect(screen.getByText(/Run an analysis, or choose one from the history/)).toBeInTheDocument();
  });

  it("treats a 404 from the history list as a missing dataset", async () => {
    mockList.mockRejectedValueOnce(new ApiError(404, `Dataset ${DATASET_ID} not found.`));
    render(<AnalysisWorkspace datasetId={DATASET_ID} columns={COLUMNS} onDatasetGone={onDatasetGone} />);
    expect(await screen.findByText("This dataset no longer exists.")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Upload a dataset" })).toBeInTheDocument();
  });
});

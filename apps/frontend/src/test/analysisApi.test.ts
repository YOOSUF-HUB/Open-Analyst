import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  ApiError,
  deleteAnalysis,
  getAnalysis,
  listAnalyses,
  submitAnalysis,
} from "@/services/api";
import type {
  AnalysisDeleteResponse,
  AnalysisListResponse,
  AnalysisRecordResponse,
  AnalysisRequest,
} from "@/types/analysis";

const mockFetch = vi.fn();
globalThis.fetch = mockFetch;

function mockResponse(
  body: unknown,
  ok = true,
  status = 200,
  headers: Record<string, string> = {},
): Response {
  return {
    ok,
    status,
    headers: new Headers(headers),
    json: () => Promise.resolve(body),
  } as Response;
}

function lastCall(): [string, RequestInit | undefined] {
  return mockFetch.mock.calls[mockFetch.mock.calls.length - 1] as [string, RequestInit | undefined];
}

const DATASET_ID = "15642839-a27c-43fc-9c3c-1455266ffb65";
const RECORD_ID = "aeeab835-2462-4372-a13e-b78bc1858926";

// Shapes captured from the running M5 API (aggregate over a 4-row sales CSV).
const AGGREGATE_RECORD: AnalysisRecordResponse = {
  record_id: RECORD_ID,
  dataset_id: DATASET_ID,
  operation: "aggregate",
  parameters: {
    operation: "aggregate",
    group_by: ["region"],
    aggregations: [{ function: "SUM", column: "revenue", alias: "total" }],
  },
  status: "completed",
  result: {
    operation: "aggregate",
    columns: ["region", "total"],
    rows: [
      ["East", 40.25],
      ["North", 40.5],
      ["South", 20.0],
    ],
    row_count: 3,
    truncated: false,
    truncation_reason: null,
    result_limit: 10000,
    execution_ms: 12.4,
  },
  error_message: null,
  created_at: "2026-12-05T13:34:49.359689Z",
  updated_at: "2026-12-05T13:34:49.386233Z",
  completed_at: "2026-12-05T13:34:49.386233Z",
};

const FAILED_RECORD: AnalysisRecordResponse = {
  record_id: "53a38e03-3312-4489-8e93-dde52e80703f",
  dataset_id: DATASET_ID,
  operation: "describe",
  parameters: { operation: "describe", columns: null },
  status: "failed",
  result: null,
  error_message: "The dataset's stored file could not be found.",
  created_at: "2026-12-05T13:34:49.446268Z",
  updated_at: "2026-12-05T13:34:49.479671Z",
  completed_at: null,
};

const LIST_PAGE: AnalysisListResponse = {
  dataset_id: DATASET_ID,
  records: [
    {
      record_id: "67fd3dd5-9ad4-4635-bdd8-8b131accd411",
      operation: "correlate",
      status: "completed",
      error_message: null,
      created_at: "2026-12-05T13:34:49.540233Z",
      completed_at: "2026-12-05T13:34:49.555213Z",
    },
    {
      record_id: FAILED_RECORD.record_id,
      operation: "describe",
      status: "failed",
      error_message: FAILED_RECORD.error_message,
      created_at: FAILED_RECORD.created_at,
      completed_at: null,
    },
  ],
  total: 12,
  limit: 2,
  offset: 4,
};

beforeEach(() => {
  mockFetch.mockReset();
});

describe("submitAnalysis", () => {
  const body: AnalysisRequest = {
    operation: "aggregate",
    group_by: ["region"],
    aggregations: [{ function: "SUM", column: "revenue", alias: "total" }],
  };

  it("POSTs JSON to the dataset's analyses collection and returns the record", async () => {
    mockFetch.mockResolvedValueOnce(
      mockResponse(AGGREGATE_RECORD, true, 201, {
        Location: `/api/v1/analyses/${RECORD_ID}`,
      }),
    );

    const record = await submitAnalysis(DATASET_ID, body);

    const [url, init] = lastCall();
    expect(url).toMatch(new RegExp(`/api/v1/datasets/${DATASET_ID}/analyses$`));
    expect(init?.method).toBe("POST");
    expect(init?.headers).toEqual({ "Content-Type": "application/json" });
    expect(JSON.parse(init?.body as string)).toEqual(body);
    expect(record).toEqual(AGGREGATE_RECORD);
    expect(record.result?.rows[1]).toEqual(["North", 40.5]);
  });

  it.each<AnalysisRequest>([
    { operation: "filter", conditions: [{ column: "revenue", operator: "gte", value: 20 }] },
    { operation: "filter", conditions: [{ column: "note", operator: "is_null" }] },
    { operation: "sort", columns: [{ column: "revenue", direction: "desc" }, { column: "units" }] },
    { operation: "describe" },
    { operation: "describe", columns: ["revenue"] },
    { operation: "correlate", columns: null },
  ])("serialises a $operation request unchanged", async (analysisRequest) => {
    mockFetch.mockResolvedValueOnce(mockResponse(AGGREGATE_RECORD, true, 201));
    await submitAnalysis(DATASET_ID, analysisRequest);
    expect(lastCall()[1]?.body).toBe(JSON.stringify(analysisRequest));
  });

  it("rejects with ApiError carrying the record id for a failed analysis", async () => {
    mockFetch.mockResolvedValueOnce(
      mockResponse({ detail: "The dataset's stored file could not be found." }, false, 404, {
        "X-Analysis-Record-Id": FAILED_RECORD.record_id,
      }),
    );
    const error = await submitAnalysis(DATASET_ID, { operation: "describe" }).catch((e: unknown) => e);
    expect(error).toBeInstanceOf(ApiError);
    expect(error).toMatchObject({
      status: 404,
      message: "The dataset's stored file could not be found.",
      analysisRecordId: FAILED_RECORD.record_id,
      retryAfterSeconds: undefined,
    });
  });

  it("rejects with retryAfterSeconds when the concurrency limit is reached", async () => {
    mockFetch.mockResolvedValueOnce(
      mockResponse(
        {
          detail: "The server is already running the maximum number of analyses. Please retry shortly.",
        },
        false,
        503,
        { "Retry-After": "5" },
      ),
    );
    const error = await submitAnalysis(DATASET_ID, { operation: "describe" }).catch((e: unknown) => e);
    expect(error).toMatchObject({ status: 503, retryAfterSeconds: 5, analysisRecordId: undefined });
  });
});

describe("listAnalyses", () => {
  it("GETs a page with limit and offset and returns the summaries", async () => {
    mockFetch.mockResolvedValueOnce(mockResponse(LIST_PAGE));

    const page = await listAnalyses(DATASET_ID, { limit: 2, offset: 4 });

    const [url, init] = lastCall();
    const parsed = new URL(url);
    expect(parsed.pathname).toBe(`/api/v1/datasets/${DATASET_ID}/analyses`);
    expect(parsed.searchParams.get("limit")).toBe("2");
    expect(parsed.searchParams.get("offset")).toBe("4");
    expect(init?.method ?? "GET").toBe("GET");
    expect(page).toEqual(LIST_PAGE);
    expect(page.records[1].status).toBe("failed");
    expect(page.records[0]).not.toHaveProperty("result");
    expect(page.records[0]).not.toHaveProperty("parameters");
  });

  it("keeps offset 0 and omits options that are not given", async () => {
    mockFetch.mockResolvedValue(mockResponse({ ...LIST_PAGE, limit: 50, offset: 0 }));

    await listAnalyses(DATASET_ID, { offset: 0 });
    expect(new URL(lastCall()[0]).search).toBe("?offset=0");

    await listAnalyses(DATASET_ID);
    expect(new URL(lastCall()[0]).search).toBe("");
  });
});

describe("getAnalysis", () => {
  it("GETs one record by id", async () => {
    mockFetch.mockResolvedValueOnce(mockResponse(FAILED_RECORD));

    const record = await getAnalysis(FAILED_RECORD.record_id);

    const [url, init] = lastCall();
    expect(url).toMatch(new RegExp(`/api/v1/analyses/${FAILED_RECORD.record_id}$`));
    expect(init?.method ?? "GET").toBe("GET");
    expect(record.status).toBe("failed");
    expect(record.result).toBeNull();
    expect(record.completed_at).toBeNull();
    expect(record.error_message).toBe("The dataset's stored file could not be found.");
  });

  it("rejects with a 404 ApiError for a deleted analysis", async () => {
    mockFetch.mockResolvedValueOnce(
      mockResponse({ detail: `Analysis ${RECORD_ID} not found.` }, false, 404),
    );
    await expect(getAnalysis(RECORD_ID)).rejects.toMatchObject({
      status: 404,
      message: `Analysis ${RECORD_ID} not found.`,
    });
  });
});

describe("deleteAnalysis", () => {
  it("sends DELETE and returns the confirmation", async () => {
    const confirmation: AnalysisDeleteResponse = {
      message: "Analysis record deleted.",
      record_id: RECORD_ID,
    };
    mockFetch.mockResolvedValueOnce(mockResponse(confirmation));

    const result = await deleteAnalysis(RECORD_ID);

    const [url, init] = lastCall();
    expect(url).toMatch(new RegExp(`/api/v1/analyses/${RECORD_ID}$`));
    expect(init?.method).toBe("DELETE");
    expect(result).toEqual(confirmation);
  });

  it("URL-encodes identifiers", async () => {
    mockFetch.mockResolvedValueOnce(mockResponse({ message: "x", record_id: "a/b" }));
    await deleteAnalysis("a/b?c");
    expect(lastCall()[0]).toMatch(/\/api\/v1\/analyses\/a%2Fb%3Fc$/);
  });
});

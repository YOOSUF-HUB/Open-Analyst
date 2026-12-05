import { describe, it, expect, vi, beforeEach } from "vitest";
import {
  fetchHealth,
  uploadDataset,
  selectSheet,
  deleteDataset,
  getDatasetPreview,
  ApiError,
  NETWORK_ERROR_STATUS,
  formatErrorDetail,
  parseRetryAfter,
} from "@/services/api";

const mockFetch = vi.fn();
globalThis.fetch = mockFetch;

function mockResponse(body: unknown, ok = true, status = 200): Response {
  return {
    ok,
    status,
    json: () => Promise.resolve(body),
  } as Response;
}

beforeEach(() => {
  mockFetch.mockReset();
});

describe("fetchHealth", () => {
  it("returns health data on success", async () => {
    const data = { status: "ok", version: "0.1.0", timestamp: "2024-01-01T00:00:00Z" };
    mockFetch.mockResolvedValueOnce(mockResponse(data));
    const result = await fetchHealth();
    expect(result.status).toBe("ok");
    expect(result.version).toBe("0.1.0");
  });

  it("throws ApiError on non-ok response", async () => {
    mockFetch.mockResolvedValueOnce(mockResponse({ detail: "Not found" }, false, 404));
    await expect(fetchHealth()).rejects.toBeInstanceOf(ApiError);
  });
});

describe("uploadDataset", () => {
  it("sends POST with FormData", async () => {
    const data = {
      dataset_id: "abc-123",
      original_filename: "test.csv",
      file_type: "csv",
      file_size: 100,
      status: "PROFILED",
      created_at: "2024-01-01T00:00:00Z",
    };
    mockFetch.mockResolvedValueOnce(mockResponse(data, true, 201));
    const file = new File(["a,b\n1,2"], "test.csv", { type: "text/csv" });
    const result = await uploadDataset(file);
    expect(result.dataset_id).toBe("abc-123");
    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining("/api/v1/datasets/upload"),
      expect.objectContaining({ method: "POST" }),
    );
  });

  it("throws ApiError on 413", async () => {
    mockFetch.mockResolvedValueOnce(mockResponse({ detail: "File too large" }, false, 413));
    const file = new File(["x"], "big.csv");
    await expect(uploadDataset(file)).rejects.toBeInstanceOf(ApiError);
  });
});

describe("selectSheet", () => {
  it("sends POST with sheet_name", async () => {
    const data = {
      dataset_id: "abc-123",
      original_filename: "book.xlsx",
      file_type: "xlsx",
      file_size: 100,
      status: "PROFILED",
      created_at: "2024-01-01T00:00:00Z",
    };
    mockFetch.mockResolvedValueOnce(mockResponse(data));
    await selectSheet("abc-123", "Sheet1");
    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining("/api/v1/datasets/abc-123/profile"),
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ sheet_name: "Sheet1" }),
      }),
    );
  });
});

describe("deleteDataset", () => {
  it("sends DELETE request", async () => {
    mockFetch.mockResolvedValueOnce(mockResponse({ message: "Deleted.", dataset_id: "abc-123" }));
    await deleteDataset("abc-123");
    expect(mockFetch).toHaveBeenCalledWith(
      expect.stringContaining("/api/v1/datasets/abc-123"),
      expect.objectContaining({ method: "DELETE" }),
    );
  });
});

describe("ApiError", () => {
  it("carries the HTTP status", async () => {
    mockFetch.mockResolvedValueOnce(mockResponse({ detail: "Not found" }, false, 404));
    try {
      await fetchHealth();
    } catch (e) {
      expect(e).toBeInstanceOf(ApiError);
      expect((e as ApiError).status).toBe(404);
    }
  });
});

// ---------------------------------------------------------------------------
// ApiError extensions (Phase 2, M6.1)
// ---------------------------------------------------------------------------

function mockErrorResponse(
  body: unknown,
  status: number,
  headers: Record<string, string> = {},
): Response {
  return {
    ok: false,
    status,
    headers: new Headers(headers),
    json: () => Promise.resolve(body),
  } as Response;
}

async function captureError(promise: Promise<unknown>): Promise<ApiError> {
  const error = await promise.then(
    () => {
      throw new Error("expected the request to fail");
    },
    (e: unknown) => e,
  );
  expect(error).toBeInstanceOf(ApiError);
  return error as ApiError;
}

describe("ApiError — compatibility", () => {
  it("keeps the (status, message) constructor and Error identity", () => {
    const error = new ApiError(500, "boom");
    expect(error).toBeInstanceOf(Error);
    expect(error.name).toBe("ApiError");
    expect(error.status).toBe(500);
    expect(error.message).toBe("boom");
    expect(error.retryAfterSeconds).toBeUndefined();
    expect(error.analysisRecordId).toBeUndefined();
  });

  it("still works when a response has no headers object", async () => {
    // The original fixtures (mockResponse above) have no `headers`.
    mockFetch.mockResolvedValueOnce(mockResponse({ detail: "Dataset is not yet profiled (status: UPLOADED)." }, false, 400));
    const error = await captureError(getDatasetPreview("abc-123"));
    expect(error.status).toBe(400);
    expect(error.message).toBe("Dataset is not yet profiled (status: UPLOADED).");
    expect(error.retryAfterSeconds).toBeUndefined();
    expect(error.analysisRecordId).toBeUndefined();
  });

  it("falls back to 'HTTP <status>' when the body is not JSON", async () => {
    mockFetch.mockResolvedValueOnce({
      ok: false,
      status: 502,
      headers: new Headers(),
      json: () => Promise.reject(new SyntaxError("Unexpected token <")),
    } as Response);
    const error = await captureError(fetchHealth());
    expect(error.status).toBe(502);
    expect(error.message).toBe("HTTP 502");
  });

  it("keeps string details from existing endpoints", async () => {
    mockFetch.mockResolvedValueOnce(
      mockErrorResponse({ detail: "File exceeds maximum size of 25 MB." }, 413),
    );
    const error = await captureError(uploadDataset(new File(["x"], "big.csv")));
    expect(error.status).toBe(413);
    expect(error.message).toBe("File exceeds maximum size of 25 MB.");
  });
});

describe("ApiError — headers", () => {
  it("parses Retry-After seconds", async () => {
    mockFetch.mockResolvedValueOnce(
      mockErrorResponse({ detail: "Busy." }, 503, { "Retry-After": "5" }),
    );
    const error = await captureError(fetchHealth());
    expect(error.retryAfterSeconds).toBe(5);
  });

  it("leaves retryAfterSeconds undefined when Retry-After is missing", async () => {
    mockFetch.mockResolvedValueOnce(mockErrorResponse({ detail: "Busy." }, 503));
    expect((await captureError(fetchHealth())).retryAfterSeconds).toBeUndefined();
  });

  it.each(["soon", "-5", "1.5", "5s", "", "   ", "99999999999999999999"])(
    "leaves retryAfterSeconds undefined for invalid Retry-After %j",
    async (value) => {
      mockFetch.mockResolvedValueOnce(
        mockErrorResponse({ detail: "Busy." }, 503, { "Retry-After": value }),
      );
      expect((await captureError(fetchHealth())).retryAfterSeconds).toBeUndefined();
    },
  );

  it("parses X-Analysis-Record-Id", async () => {
    const recordId = "53a38e03-3312-4489-8e93-dde52e80703f";
    mockFetch.mockResolvedValueOnce(
      mockErrorResponse(
        { detail: "The analysis exceeded the time limit of 30 seconds." },
        504,
        { "X-Analysis-Record-Id": recordId },
      ),
    );
    const error = await captureError(fetchHealth());
    expect(error.status).toBe(504);
    expect(error.analysisRecordId).toBe(recordId);
  });

  it("leaves analysisRecordId undefined when the header is missing", async () => {
    mockFetch.mockResolvedValueOnce(mockErrorResponse({ detail: "Dataset x not found." }, 404));
    expect((await captureError(fetchHealth())).analysisRecordId).toBeUndefined();
  });

  it("does not throw when reading headers throws", async () => {
    mockFetch.mockResolvedValueOnce({
      ok: false,
      status: 503,
      headers: {
        get: () => {
          throw new TypeError("bad headers");
        },
      },
      json: () => Promise.resolve({ detail: "Busy." }),
    } as unknown as Response);
    const error = await captureError(fetchHealth());
    expect(error.message).toBe("Busy.");
    expect(error.retryAfterSeconds).toBeUndefined();
    expect(error.analysisRecordId).toBeUndefined();
  });
});

describe("parseRetryAfter", () => {
  const now = Date.parse("2026-12-05T10:00:00Z");

  it("accepts delta-seconds", () => {
    expect(parseRetryAfter("0", now)).toBe(0);
    expect(parseRetryAfter("120", now)).toBe(120);
  });

  it("accepts an HTTP date, clamped at 0", () => {
    expect(parseRetryAfter("Sat, 05 Dec 2026 10:00:30 GMT", now)).toBe(30);
    expect(parseRetryAfter("Sat, 05 Dec 2026 09:00:00 GMT", now)).toBe(0);
  });

  it("returns undefined for missing or malformed values", () => {
    expect(parseRetryAfter(undefined, now)).toBeUndefined();
    expect(parseRetryAfter("later", now)).toBeUndefined();
    expect(parseRetryAfter("2026-13-45", now)).toBeUndefined();
  });
});

describe("validation error formatting", () => {
  // Bodies captured from the M5 API (FastAPI 422 responses).
  const missingOperator = {
    detail: [
      {
        type: "missing",
        loc: ["body", "filter", "conditions", 0, "operator"],
        msg: "Field required",
        input: { column: "a" },
      },
    ],
  };

  it("formats a Pydantic array as 'field.path: message'", async () => {
    mockFetch.mockResolvedValueOnce(mockErrorResponse(missingOperator, 422));
    const error = await captureError(fetchHealth());
    expect(error.status).toBe(422);
    expect(error.message).toBe("conditions.0.operator: Field required");
  });

  it("strips the 'Value error, ' prefix and joins multiple errors", () => {
    expect(
      formatErrorDetail([
        {
          type: "value_error",
          loc: ["body", "filter", "conditions", 0, "value"],
          msg: "Value error, String filter values may be at most 1000 characters.",
          input: "x",
        },
        {
          type: "too_long",
          loc: ["body", "filter", "conditions"],
          msg: "List should have at most 20 items after validation, not 21",
          input: [],
        },
      ]),
    ).toBe(
      "conditions.0.value: String filter values may be at most 1000 characters.; " +
        "conditions: List should have at most 20 items after validation, not 21",
    );
  });

  it("keeps the message alone when the location is just the body", () => {
    expect(
      formatErrorDetail([
        {
          type: "union_tag_invalid",
          loc: ["body"],
          msg: "Input tag 'nope' found using 'operation' does not match any of the expected tags",
          input: { operation: "nope" },
        },
      ]),
    ).toBe("Input tag 'nope' found using 'operation' does not match any of the expected tags");
  });

  it("formats query and path parameter errors", () => {
    expect(
      formatErrorDetail([
        {
          type: "greater_than_equal",
          loc: ["query", "limit"],
          msg: "Input should be greater than or equal to 1",
          input: "0",
          ctx: { ge: 1 },
        },
        {
          type: "uuid_parsing",
          loc: ["path", "analysis_id"],
          msg: "Input should be a valid UUID, invalid character: found `n` at 0",
          input: "not-a-uuid",
        },
      ]),
    ).toBe(
      "limit: Input should be greater than or equal to 1; " +
        "analysis_id: Input should be a valid UUID, invalid character: found `n` at 0",
    );
  });

  it("does not strip a body field that merely looks like an operation name", () => {
    // Only a tag followed by more path segments is treated as the union tag.
    expect(formatErrorDetail([{ loc: ["body", "sort"], msg: "Field required" }])).toBe(
      "sort: Field required",
    );
  });

  it("keeps string details unchanged", () => {
    expect(formatErrorDetail("Column 'nope' does not exist in this dataset.")).toBe(
      "Column 'nope' does not exist in this dataset.",
    );
  });

  it("handles unexpected detail structures without throwing", () => {
    expect(formatErrorDetail(undefined)).toBeUndefined();
    expect(formatErrorDetail(null)).toBeUndefined();
    expect(formatErrorDetail("")).toBeUndefined();
    expect(formatErrorDetail([])).toBeUndefined();
    expect(formatErrorDetail({ code: "E1", reason: "odd" })).toBe('{"code":"E1","reason":"odd"}');
    expect(formatErrorDetail(42)).toBe("42");
    expect(formatErrorDetail(["plain text", { no: "msg" }, { msg: "only message" }])).toBe(
      'plain text; {"no":"msg"}; only message',
    );
    expect(formatErrorDetail([{ loc: "not-a-list", msg: "weird loc" }])).toBe("weird loc");
  });

  it("falls back to 'HTTP <status>' when detail is missing or empty", async () => {
    mockFetch.mockResolvedValueOnce(mockErrorResponse({ error: "no detail key" }, 500));
    expect((await captureError(fetchHealth())).message).toBe("HTTP 500");
    mockFetch.mockResolvedValueOnce(mockErrorResponse({ detail: [] }, 422));
    expect((await captureError(fetchHealth())).message).toBe("HTTP 422");
  });
});

describe("network failures", () => {
  it("turns a rejected fetch into ApiError with status 0", async () => {
    mockFetch.mockRejectedValueOnce(new TypeError("Failed to fetch"));
    const error = await captureError(fetchHealth());
    expect(error.status).toBe(NETWORK_ERROR_STATUS);
    expect(error.status).toBe(0);
    expect(error.message).toBe("Cannot reach the server. Check that the backend is running.");
  });

  it("applies to existing endpoints too", async () => {
    mockFetch.mockRejectedValueOnce(new TypeError("NetworkError when attempting to fetch resource."));
    const error = await captureError(deleteDataset("abc-123"));
    expect(error.status).toBe(0);
  });

  it("does not turn an HTTP error into a network error", async () => {
    mockFetch.mockResolvedValueOnce(mockErrorResponse({ detail: "Not found" }, 404));
    const error = await captureError(fetchHealth());
    expect(error.status).toBe(404);
    expect(error.message).toBe("Not found");
  });

  it("rethrows a caller abort unchanged", async () => {
    const abort = new DOMException("The operation was aborted.", "AbortError");
    mockFetch.mockRejectedValueOnce(abort);
    await expect(fetchHealth()).rejects.toBe(abort);
  });
});

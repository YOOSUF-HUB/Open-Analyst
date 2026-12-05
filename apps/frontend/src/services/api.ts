import {
  ANALYSIS_OPERATIONS,
  type AnalysisDeleteResponse,
  type AnalysisListResponse,
  type AnalysisRecordResponse,
  type AnalysisRequest,
  type ListAnalysesOptions,
} from "@/types/analysis";
import type {
  DatasetMetadataResponse,
  DatasetUploadResponse,
  PreviewResponse,
  ProfileSummary,
} from "@/types/dataset";

const API_BASE_URL = import.meta.env.VITE_API_BASE_URL ?? "http://localhost:8000";

export interface HealthResponse {
  status: string;
  version: string;
  timestamp: string;
}

export type ConnectionStatus = "loading" | "connected" | "disconnected";

export interface ApiErrorOptions {
  /** Seconds from `Retry-After` (e.g. on 503); undefined if absent or invalid. */
  retryAfterSeconds?: number;
  /** `X-Analysis-Record-Id`: the analysis record a failed submission created. */
  analysisRecordId?: string;
}

/** Status used for requests that never got an HTTP response. */
export const NETWORK_ERROR_STATUS = 0;
const NETWORK_ERROR_MESSAGE = "Cannot reach the server. Check that the backend is running.";

class ApiError extends Error {
  public readonly retryAfterSeconds?: number;
  public readonly analysisRecordId?: string;

  constructor(
    public readonly status: number,
    message: string,
    options: ApiErrorOptions = {},
  ) {
    super(message);
    this.name = "ApiError";
    this.retryAfterSeconds = options.retryAfterSeconds;
    this.analysisRecordId = options.analysisRecordId;
  }
}

/** Header lookup that never throws (test doubles may omit `headers`). */
function readHeader(response: Response, name: string): string | undefined {
  try {
    const value = response.headers?.get(name);
    return value === null || value === undefined ? undefined : value.trim() || undefined;
  } catch {
    return undefined;
  }
}

/**
 * `Retry-After` as whole seconds: delta-seconds ("5") or an HTTP date
 * (seconds until then, at least 0).  Anything else → undefined.
 */
export function parseRetryAfter(value: string | undefined, now: number = Date.now()): number | undefined {
  if (value === undefined) return undefined;
  if (/^\d+$/.test(value)) {
    const seconds = Number(value);
    return Number.isSafeInteger(seconds) ? seconds : undefined;
  }
  // Only attempt dates that look like an HTTP-date ("Wed, 21 Oct 2026 07:28:00 GMT").
  if (!/[a-z]/i.test(value)) return undefined;
  const date = Date.parse(value);
  if (Number.isNaN(date)) return undefined;
  return Math.max(0, Math.ceil((date - now) / 1000));
}

const LOCATION_ROOTS = new Set(["body", "query", "path", "header", "cookie"]);
const UNION_TAGS: ReadonlySet<string> = new Set(ANALYSIS_OPERATIONS);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

/**
 * One FastAPI/Pydantic validation error as "field.path: message".
 *
 * The request location ("body", "query", ...) is dropped.  For the analysis
 * request union, Pydantic inserts the discriminator tag after "body"
 * (["body","filter","conditions",0,"value"]); it is dropped too, giving
 * "conditions.0.value".  Pydantic's "Value error, " prefix is removed.
 */
function formatValidationItem(item: unknown): string {
  if (!isRecord(item) || typeof item.msg !== "string") {
    return typeof item === "string" ? item : JSON.stringify(item);
  }
  const message = item.msg.replace(/^Value error, /, "");
  const loc = Array.isArray(item.loc)
    ? item.loc.filter((part): part is string | number => typeof part === "string" || typeof part === "number")
    : [];
  let path = loc;
  if (path.length > 0 && typeof path[0] === "string" && LOCATION_ROOTS.has(path[0])) {
    const root = path[0];
    path = path.slice(1);
    if (root === "body" && path.length > 1 && typeof path[0] === "string" && UNION_TAGS.has(path[0])) {
      path = path.slice(1);
    }
  }
  return path.length > 0 ? `${path.join(".")}: ${message}` : message;
}

/**
 * Human-readable text for a FastAPI error `detail`: strings as-is,
 * validation-error arrays as "field: message" joined by "; ", anything else
 * as JSON so no information is lost.  Returns undefined for empty values.
 */
export function formatErrorDetail(detail: unknown): string | undefined {
  if (detail === null || detail === undefined) return undefined;
  if (typeof detail === "string") return detail || undefined;
  if (Array.isArray(detail)) {
    const parts = detail.map(formatValidationItem).filter((part) => part.length > 0);
    return parts.length > 0 ? parts.join("; ") : undefined;
  }
  return JSON.stringify(detail);
}

async function request<T>(path: string, init?: RequestInit): Promise<T> {
  let response: Response;
  try {
    response = await fetch(`${API_BASE_URL}${path}`, init);
  } catch (err) {
    // A caller-initiated abort is not a connectivity problem.
    if (err instanceof DOMException && err.name === "AbortError") throw err;
    throw new ApiError(NETWORK_ERROR_STATUS, NETWORK_ERROR_MESSAGE);
  }
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const body: unknown = await response.json();
      const formatted = isRecord(body) ? formatErrorDetail(body.detail) : undefined;
      if (formatted) detail = formatted;
    } catch {
      // ignore parse failure
    }
    throw new ApiError(response.status, detail, {
      retryAfterSeconds: parseRetryAfter(readHeader(response, "Retry-After")),
      analysisRecordId: readHeader(response, "X-Analysis-Record-Id"),
    });
  }
  return response.json() as Promise<T>;
}

async function get<T>(path: string): Promise<T> {
  return request<T>(path);
}

export async function fetchHealth(): Promise<HealthResponse> {
  return get<HealthResponse>("/api/v1/health");
}

export async function uploadDataset(file: File): Promise<DatasetUploadResponse> {
  const form = new FormData();
  form.append("file", file);
  return request<DatasetUploadResponse>("/api/v1/datasets/upload", {
    method: "POST",
    body: form,
  });
}

export async function selectSheet(
  datasetId: string,
  sheetName: string,
): Promise<DatasetUploadResponse> {
  return request<DatasetUploadResponse>(`/api/v1/datasets/${datasetId}/profile`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sheet_name: sheetName }),
  });
}

export async function getDatasetMetadata(datasetId: string): Promise<DatasetMetadataResponse> {
  return get<DatasetMetadataResponse>(`/api/v1/datasets/${datasetId}`);
}

export async function getDatasetProfile(datasetId: string): Promise<ProfileSummary> {
  return get<ProfileSummary>(`/api/v1/datasets/${datasetId}/profile`);
}

export async function getDatasetPreview(
  datasetId: string,
  limit = 100,
): Promise<PreviewResponse> {
  return get<PreviewResponse>(`/api/v1/datasets/${datasetId}/preview?limit=${limit}`);
}

export async function deleteDataset(datasetId: string): Promise<void> {
  await request(`/api/v1/datasets/${datasetId}`, { method: "DELETE" });
}

// ---------------------------------------------------------------------------
// Analyses (Phase 2)
// ---------------------------------------------------------------------------

/** Run an analysis synchronously; resolves with the completed record (201). */
export async function submitAnalysis(
  datasetId: string,
  analysisRequest: AnalysisRequest,
): Promise<AnalysisRecordResponse> {
  return request<AnalysisRecordResponse>(
    `/api/v1/datasets/${encodeURIComponent(datasetId)}/analyses`,
    {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(analysisRequest),
    },
  );
}

/** One page of a dataset's analysis history (summaries only), newest first. */
export async function listAnalyses(
  datasetId: string,
  options: ListAnalysesOptions = {},
): Promise<AnalysisListResponse> {
  const params = new URLSearchParams();
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined) params.set("offset", String(options.offset));
  const query = params.toString();
  return get<AnalysisListResponse>(
    `/api/v1/datasets/${encodeURIComponent(datasetId)}/analyses${query ? `?${query}` : ""}`,
  );
}

export async function getAnalysis(analysisId: string): Promise<AnalysisRecordResponse> {
  return get<AnalysisRecordResponse>(`/api/v1/analyses/${encodeURIComponent(analysisId)}`);
}

export async function deleteAnalysis(analysisId: string): Promise<AnalysisDeleteResponse> {
  return request<AnalysisDeleteResponse>(`/api/v1/analyses/${encodeURIComponent(analysisId)}`, {
    method: "DELETE",
  });
}

export { ApiError };

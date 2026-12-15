import type {
  AnalyticsResponse,
  AuditEvent,
  AuditStatus,
  AuditSummary,
  GuardResult,
  HealthResponse,
  QueryPayload,
  SchemaResponse,
  UploadSessionInfo,
} from "../types/api";

async function parseResponse<T>(response: Response): Promise<T> {
  if (!response.ok) {
    let message = `Request failed (${response.status})`;
    try {
      const payload = (await response.json()) as { detail?: string | Array<{ msg?: string }> };
      if (typeof payload.detail === "string") {
        message = payload.detail;
      } else if (Array.isArray(payload.detail) && payload.detail.length > 0) {
        message = payload.detail.map((item) => item.msg ?? JSON.stringify(item)).join("; ");
      }
    } catch {
      // Fall back to default status message
    }
    throw new Error(message);
  }
  return (await response.json()) as T;
}

export async function fetchHealth(): Promise<HealthResponse> {
  const res = await fetch("/health");
  return parseResponse<HealthResponse>(res);
}

export async function runQuery(payload: QueryPayload): Promise<AnalyticsResponse> {
  const res = await fetch("/api/v1/query", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
  return parseResponse<AnalyticsResponse>(res);
}

export async function validateSql(sql: string): Promise<GuardResult> {
  const res = await fetch("/api/v1/sql/validate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({ sql }),
  });
  return parseResponse<GuardResult>(res);
}

export async function fetchSchema(sessionId: string | null): Promise<SchemaResponse> {
  const query = sessionId ? `?session_id=${encodeURIComponent(sessionId)}` : "";
  const res = await fetch(`/api/v1/schema${query}`);
  return parseResponse<SchemaResponse>(res);
}

export async function uploadSessionFile(file: File): Promise<UploadSessionInfo> {
  const formData = new FormData();
  formData.append("file", file);
  const res = await fetch("/api/v1/sessions/upload", {
    method: "POST",
    body: formData,
  });
  return parseResponse<UploadSessionInfo>(res);
}

export async function fetchSessions(): Promise<UploadSessionInfo[]> {
  const res = await fetch("/api/v1/sessions");
  return parseResponse<UploadSessionInfo[]>(res);
}

export async function deleteSession(sessionId: string): Promise<{ deleted: boolean; session_id: string }> {
  const res = await fetch(`/api/v1/sessions/${encodeURIComponent(sessionId)}`, {
    method: "DELETE",
  });
  return parseResponse<{ deleted: boolean; session_id: string }>(res);
}

export async function fetchAuditEvents(params: {
  limit?: number;
  status?: AuditStatus | "all";
  session_id?: string | null;
}): Promise<AuditEvent[]> {
  const search = new URLSearchParams();
  if (params.limit) search.set("limit", String(params.limit));
  if (params.status && params.status !== "all") search.set("status", params.status);
  if (params.session_id) search.set("session_id", params.session_id);
  const qs = search.toString() ? `?${search.toString()}` : "";
  const res = await fetch(`/api/v1/audit${qs}`);
  return parseResponse<AuditEvent[]>(res);
}

export async function fetchAuditSummary(): Promise<AuditSummary> {
  const res = await fetch("/api/v1/audit/summary");
  return parseResponse<AuditSummary>(res);
}

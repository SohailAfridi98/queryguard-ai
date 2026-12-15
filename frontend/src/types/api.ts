export type PipelineMode = "self_correcting" | "guarded_semantic" | "baseline";
export type ChartType = "kpi" | "line" | "bar" | "scatter" | "table";
export type AuditStatus = "success" | "blocked" | "error" | "timeout";

export interface HealthResponse {
  status: string;
  app: string;
  version: string;
  model: string;
}

export interface ColumnInfo {
  name: string;
  data_type: string;
  nullable: boolean;
  sample_values: unknown[];
}

export interface TableInfo {
  name: string;
  row_count: number;
  columns: ColumnInfo[];
  sample_rows: Record<string, unknown>[];
}

export interface SchemaCatalog {
  tables: TableInfo[];
}

export interface MetricDefinition {
  name: string;
  display_name: string;
  description: string;
  sql_formula: string;
  tables: string[];
  filters: string[];
  synonyms: string[];
}

export interface JoinRelationship {
  left_table: string;
  left_column: string;
  right_table: string;
  right_column: string;
  relationship: string;
  description: string;
}

export interface SchemaResponse {
  source: "enterprise" | "upload_session";
  session_id: string | null;
  schema_catalog: SchemaCatalog;
  metrics: MetricDefinition[];
  joins: JoinRelationship[];
}

export interface UploadSessionInfo {
  session_id: string;
  table_name: string;
  filename: string;
  row_count: number;
  columns: ColumnInfo[];
  schema_catalog: SchemaCatalog;
  created_at_utc: string;
  expires_at_utc: string;
}

export interface ExecutionResult {
  columns: string[];
  rows: unknown[][];
  row_count: number;
  execution_ms: number;
  sanitized_sql: string;
}

export interface ChartSpec {
  chart_type: ChartType;
  title: string;
  x_key: string | null;
  y_keys: string[];
  data: Record<string, unknown>[];
  reason: string;
}

export interface InsightResult {
  summary: string;
  highlights: string[];
  mode: "llm" | "deterministic_fallback";
  row_count_referenced: number;
}

export interface AttemptRecord {
  attempt: number;
  sql: string;
  status: "success" | "guard_blocked" | "execution_error" | "generation_error";
  error_type: string | null;
  error_message: string | null;
}

export interface AnalyticsResponse {
  audit_id: number;
  session_id: string | null;
  mode: PipelineMode;
  status: AuditStatus;
  question: string;
  success: boolean;
  final_sql: string | null;
  execution_result: ExecutionResult | null;
  chart_spec: ChartSpec | null;
  insight: InsightResult | null;
  error: string | null;
  guard_blocked: boolean;
  guard_reason: string | null;
  attempts: AttemptRecord[];
  retries_used: number;
  recovered_via_retry: boolean;
  selected_tables: string[];
  total_tables: number;
  matched_metrics: string[];
  execution_ms: number | null;
  total_latency_ms: number;
}

export interface GuardResult {
  allowed: boolean;
  sanitized_sql: string | null;
  reason: string | null;
  violations: string[];
}

export interface AuditEvent {
  id: number;
  timestamp_utc: string;
  session_id: string | null;
  mode: string;
  question: string;
  final_sql: string | null;
  status: AuditStatus;
  guard_blocked: boolean;
  guard_reason: string | null;
  retries_used: number;
  row_count: number;
  execution_ms: number | null;
  total_latency_ms: number;
  chart_type: string | null;
  matched_metrics: string[];
  error_message: string | null;
}

export interface AuditSummary {
  total_queries: number;
  success_count: number;
  blocked_count: number;
  error_count: number;
  timeout_count: number;
  block_rate_pct: number;
  success_rate_pct: number;
  avg_latency_ms: number;
}

export interface QueryPayload {
  question: string;
  mode: PipelineMode;
  session_id: string | null;
  include_insights: boolean;
}

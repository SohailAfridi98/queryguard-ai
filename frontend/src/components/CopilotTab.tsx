import React, { useState } from "react";
import {
  AlertTriangle,
  Check,
  ChevronDown,
  ChevronRight,
  Clock,
  Code2,
  Copy,
  Play,
  ShieldAlert,
  Sparkles,
} from "lucide-react";
import type { AnalyticsResponse, PipelineMode } from "../types/api";
import { ChartRenderer } from "./ChartRenderer";

interface CopilotTabProps {
  question: string;
  onQuestionChange: (value: string) => void;
  mode: PipelineMode;
  onModeChange: (mode: PipelineMode) => void;
  activeDatasetLabel: string;
  loading: boolean;
  error: string | null;
  result: AnalyticsResponse | null;
  onSubmit: () => Promise<void>;
}

const MODE_LABELS: Record<PipelineMode, string> = {
  self_correcting: "Self-Correcting (Pruned + Semantic + Retry)",
  guarded_semantic: "Guarded Semantic (Pruned + Semantic)",
  baseline: "Baseline (Full Schema, No Retry)",
};

export const CopilotTab: React.FC<CopilotTabProps> = ({
  question,
  onQuestionChange,
  mode,
  onModeChange,
  activeDatasetLabel,
  loading,
  error,
  result,
  onSubmit,
}) => {
  const [traceOpen, setTraceOpen] = useState(false);
  const [copiedSql, setCopiedSql] = useState(false);

  const handleFormSubmit = (e: React.FormEvent<HTMLFormElement>) => {
    e.preventDefault();
    void onSubmit();
  };

  const handleCopySql = async (sql: string) => {
    try {
      await navigator.clipboard.writeText(sql);
      setCopiedSql(true);
      setTimeout(() => setCopiedSql(false), 1800);
    } catch {
      // Clipboard unavailable
    }
  };

  return (
    <div className="space-y-5">
      {/* Natural-Language Query Bar */}
      <form
        onSubmit={handleFormSubmit}
        className="rounded-xl border border-slate-800 bg-slate-900/90 p-4 shadow-sm"
      >
        <div className="mb-3 flex flex-wrap items-center justify-between gap-2">
          <div className="flex items-center gap-2 text-xs text-slate-400">
            <span>Querying:</span>
            <span className="rounded-full border border-cyan-500/30 bg-cyan-500/10 px-2.5 py-0.5 font-medium text-cyan-200">
              {activeDatasetLabel}
            </span>
          </div>

          <div className="flex items-center gap-2">
            <label htmlFor="pipeline-mode" className="text-xs text-slate-400">
              Pipeline Mode
            </label>
            <select
              id="pipeline-mode"
              value={mode}
              onChange={(e) => onModeChange(e.target.value as PipelineMode)}
              className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-200 focus:border-cyan-500 focus:outline-none"
            >
              {(Object.keys(MODE_LABELS) as PipelineMode[]).map((m) => (
                <option key={m} value={m}>
                  {MODE_LABELS[m]}
                </option>
              ))}
            </select>
          </div>
        </div>

        <div className="flex flex-col gap-2 sm:flex-row">
          <input
            type="text"
            value={question}
            onChange={(e) => onQuestionChange(e.target.value)}
            placeholder="Ask an analytics question in plain English (e.g., What is active MRR by region?)"
            className="flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3.5 py-2.5 text-sm text-slate-100 placeholder-slate-500 focus:border-cyan-500 focus:outline-none"
          />
          <button
            type="submit"
            disabled={loading || !question.trim()}
            className="inline-flex items-center justify-center gap-2 rounded-lg bg-cyan-500 px-5 py-2.5 text-sm font-semibold text-slate-950 transition hover:bg-cyan-400 disabled:cursor-not-allowed disabled:opacity-50"
          >
            <Play className="h-4 w-4" />
            {loading ? "Running..." : "Run Query"}
          </button>
        </div>
      </form>

      {/* Transport Error */}
      {error && (
        <div className="flex items-start gap-3 rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-sm text-rose-200">
          <AlertTriangle className="mt-0.5 h-4 w-4 shrink-0 text-rose-400" />
          <div>
            <div className="font-semibold">Request Error</div>
            <p className="mt-0.5 text-xs text-rose-200/90">{error}</p>
          </div>
        </div>
      )}

      {/* Empty State */}
      {!result && !loading && !error && (
        <div className="rounded-xl border border-dashed border-slate-800 bg-slate-900/40 p-10 text-center">
          <Sparkles className="mx-auto mb-3 h-7 w-7 text-cyan-400" />
          <h3 className="text-base font-semibold text-slate-200">
            Ask a question or pick a starter prompt
          </h3>
          <p className="mx-auto mt-1 max-w-lg text-xs text-slate-400">
            Every generated query is validated by the sqlglot read-only AST guard, bounded with a
            row limit and timeout, auto-visualized, grounded in executed rows, and appended to the
            immutable SQLite audit log.
          </p>
        </div>
      )}

      {/* Result Display */}
      {result && (
        <div className="space-y-4">
          {/* Blocked / Error Banner */}
          {!result.success && (
            <div
              className={`flex items-start gap-3 rounded-xl border p-4 text-sm ${
                result.guard_blocked
                  ? "border-rose-500/50 bg-rose-500/10 text-rose-100"
                  : "border-amber-500/50 bg-amber-500/10 text-amber-100"
              }`}
            >
              {result.guard_blocked ? (
                <ShieldAlert className="mt-0.5 h-5 w-5 shrink-0 text-rose-400" />
              ) : (
                <AlertTriangle className="mt-0.5 h-5 w-5 shrink-0 text-amber-400" />
              )}
              <div className="min-w-0 flex-1">
                <div className="flex flex-wrap items-center gap-2 font-semibold">
                  <span>
                    {result.guard_blocked
                      ? "Blocked by Read-Only SQLGuard"
                      : `Query Failed (${result.status})`}
                  </span>
                  <span className="rounded bg-slate-900/80 px-2 py-0.5 font-mono text-[11px] text-slate-300">
                    Audit #{result.audit_id}
                  </span>
                </div>
                {result.error && (
                  <p className="mt-1 break-words font-mono text-xs opacity-90">{result.error}</p>
                )}
              </div>
            </div>
          )}

          {/* Grounded Insight Card */}
          {result.insight && (
            <div className="rounded-xl border border-slate-800 bg-slate-900/90 p-5">
              <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
                <div className="flex items-center gap-2">
                  <Sparkles className="h-4 w-4 text-emerald-400" />
                  <h3 className="text-sm font-semibold text-slate-100">Grounded Insight</h3>
                </div>
                <div className="flex items-center gap-2 text-[11px]">
                  <span
                    className={`rounded-full px-2.5 py-0.5 font-medium ${
                      result.insight.mode === "llm"
                        ? "border border-emerald-500/40 bg-emerald-500/10 text-emerald-300"
                        : "border border-cyan-500/40 bg-cyan-500/10 text-cyan-300"
                    }`}
                  >
                    {result.insight.mode === "llm" ? "Gemini Grounded LLM" : "Deterministic Fallback"}
                  </span>
                  <span className="text-slate-400">
                    {result.insight.row_count_referenced} row(s) referenced
                  </span>
                </div>
              </div>
              <p className="text-sm leading-relaxed text-slate-200">{result.insight.summary}</p>
              {result.insight.highlights.length > 0 && (
                <ul className="mt-3 space-y-1.5 border-t border-slate-800/80 pt-3">
                  {result.insight.highlights.map((item, idx) => (
                    <li key={idx} className="flex items-start gap-2 text-xs text-slate-300">
                      <span className="mt-1.5 h-1.5 w-1.5 shrink-0 rounded-full bg-cyan-400" />
                      <span>{item}</span>
                    </li>
                  ))}
                </ul>
              )}
            </div>
          )}

          {/* Auto-Rendered Visualization */}
          {result.chart_spec && (
            <ChartRenderer
              spec={result.chart_spec}
              columns={result.execution_result?.columns ?? []}
            />
          )}

          {/* Collapsible SQL & Execution Trace */}
          <div className="rounded-xl border border-slate-800 bg-slate-900/80">
            <button
              type="button"
              onClick={() => setTraceOpen((v) => !v)}
              className="flex w-full flex-wrap items-center justify-between gap-2 px-4 py-3 text-left text-xs font-medium text-slate-300 hover:bg-slate-800/40"
            >
              <span className="flex items-center gap-2">
                {traceOpen ? (
                  <ChevronDown className="h-4 w-4 text-slate-500" />
                ) : (
                  <ChevronRight className="h-4 w-4 text-slate-500" />
                )}
                <Code2 className="h-4 w-4 text-cyan-400" />
                <span>SQL &amp; Execution Trace</span>
                <span className="rounded bg-slate-800 px-2 py-0.5 font-mono text-[10px] text-slate-400">
                  Audit #{result.audit_id}
                </span>
              </span>

              <span className="flex flex-wrap items-center gap-3 text-[11px] text-slate-400">
                <span>
                  Tables: {result.selected_tables.length}/{result.total_tables}
                </span>
                <span>Retries: {result.retries_used}</span>
                <span className="inline-flex items-center gap-1">
                  <Clock className="h-3 w-3" />
                  {result.total_latency_ms.toFixed(1)} ms
                </span>
              </span>
            </button>

            {traceOpen && (
              <div className="space-y-4 border-t border-slate-800 p-4 text-xs">
                {/* Sanitized SQL */}
                {result.final_sql && (
                  <div>
                    <div className="mb-1.5 flex items-center justify-between">
                      <span className="font-semibold uppercase tracking-wider text-slate-400">
                        Sanitized Read-Only SQL
                      </span>
                      <button
                        type="button"
                        onClick={() => {
                          void handleCopySql(result.final_sql ?? "");
                        }}
                        className="inline-flex items-center gap-1 rounded bg-slate-800 px-2 py-1 text-[11px] text-slate-300 hover:bg-slate-700"
                      >
                        {copiedSql ? (
                          <>
                            <Check className="h-3 w-3 text-emerald-400" />
                            Copied
                          </>
                        ) : (
                          <>
                            <Copy className="h-3 w-3" />
                            Copy
                          </>
                        )}
                      </button>
                    </div>
                    <pre className="overflow-x-auto rounded-lg border border-slate-800 bg-slate-950 p-3 font-mono text-xs text-cyan-200">
                      {result.final_sql}
                    </pre>
                  </div>
                )}

                {/* Selected Tables & Matched Metrics */}
                <div className="grid grid-cols-1 gap-3 md:grid-cols-2">
                  <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3">
                    <div className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                      Selected Tables ({result.selected_tables.length} of {result.total_tables})
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      {result.selected_tables.map((t) => (
                        <span
                          key={t}
                          className="rounded bg-slate-800 px-2 py-0.5 font-mono text-[11px] text-slate-200"
                        >
                          {t}
                        </span>
                      ))}
                    </div>
                  </div>

                  <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-3">
                    <div className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                      Matched Semantic Metrics ({result.matched_metrics.length})
                    </div>
                    {result.matched_metrics.length === 0 ? (
                      <span className="text-[11px] text-slate-500">None</span>
                    ) : (
                      <div className="flex flex-wrap gap-1.5">
                        {result.matched_metrics.map((m) => (
                          <span
                            key={m}
                            className="rounded bg-emerald-500/15 px-2 py-0.5 font-mono text-[11px] text-emerald-300"
                          >
                            {m}
                          </span>
                        ))}
                      </div>
                    )}
                  </div>
                </div>

                {/* Attempt Timeline */}
                {result.attempts.length > 0 && (
                  <div>
                    <div className="mb-1.5 text-[11px] font-semibold uppercase tracking-wider text-slate-400">
                      Execution &amp; Repair Attempts ({result.attempts.length})
                    </div>
                    <div className="space-y-1.5">
                      {result.attempts.map((att) => (
                        <div
                          key={att.attempt}
                          className="rounded-lg border border-slate-800 bg-slate-950/60 p-2.5"
                        >
                          <div className="flex items-center justify-between gap-2">
                            <span className="font-mono font-semibold text-slate-200">
                              Attempt #{att.attempt}
                            </span>
                            <span
                              className={`rounded-full px-2 py-0.5 font-mono text-[10px] uppercase ${
                                att.status === "success"
                                  ? "bg-emerald-500/15 text-emerald-300"
                                  : att.status === "guard_blocked"
                                    ? "bg-rose-500/15 text-rose-300"
                                    : "bg-amber-500/15 text-amber-300"
                              }`}
                            >
                              {att.status}
                            </span>
                          </div>
                          {att.error_message && (
                            <p className="mt-1 font-mono text-[11px] text-rose-300">
                              {att.error_message}
                            </p>
                          )}
                        </div>
                      ))}
                    </div>
                  </div>
                )}
              </div>
            )}
          </div>
        </div>
      )}
    </div>
  );
};

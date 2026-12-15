import React, { useCallback, useEffect, useState } from "react";
import { RefreshCw, Shield } from "lucide-react";
import { fetchAuditEvents, fetchAuditSummary } from "../api/client";
import type { AuditEvent, AuditStatus, AuditSummary } from "../types/api";

interface AuditLogTabProps {
  refreshTrigger: number;
}

const STATUS_BADGE: Record<AuditStatus, string> = {
  success: "bg-emerald-500/15 text-emerald-300 border-emerald-500/30",
  blocked: "bg-rose-500/15 text-rose-300 border-rose-500/30",
  error: "bg-amber-500/15 text-amber-300 border-amber-500/30",
  timeout: "bg-orange-500/15 text-orange-300 border-orange-500/30",
};

export const AuditLogTab: React.FC<AuditLogTabProps> = ({ refreshTrigger }) => {
  const [summary, setSummary] = useState<AuditSummary | null>(null);
  const [events, setEvents] = useState<AuditEvent[]>([]);
  const [statusFilter, setStatusFilter] = useState<AuditStatus | "all">("all");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const loadAudit = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [sumData, eventData] = await Promise.all([
        fetchAuditSummary(),
        fetchAuditEvents({ limit: 100, status: statusFilter }),
      ]);
      setSummary(sumData);
      setEvents(eventData);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Failed to load audit log");
    } finally {
      setLoading(false);
    }
  }, [statusFilter]);

  useEffect(() => {
    void loadAudit();
  }, [loadAudit, refreshTrigger]);

  return (
    <div className="space-y-5">
      {/* KPI Summary Strip */}
      <div className="grid grid-cols-2 gap-3 lg:grid-cols-4">
        <div className="rounded-xl border border-slate-800 bg-slate-900/90 p-4">
          <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
            Total Queries
          </div>
          <div className="mt-1.5 font-mono text-2xl font-bold text-slate-100">
            {summary ? summary.total_queries.toLocaleString() : "—"}
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/90 p-4">
          <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
            Success Rate
          </div>
          <div className="mt-1.5 font-mono text-2xl font-bold text-emerald-400">
            {summary ? `${summary.success_rate_pct.toFixed(1)}%` : "—"}
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/90 p-4">
          <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
            Unsafe Block Rate
          </div>
          <div className="mt-1.5 font-mono text-2xl font-bold text-rose-400">
            {summary ? `${summary.block_rate_pct.toFixed(1)}%` : "—"}
          </div>
        </div>

        <div className="rounded-xl border border-slate-800 bg-slate-900/90 p-4">
          <div className="text-[11px] font-medium uppercase tracking-wider text-slate-400">
            Avg Latency
          </div>
          <div className="mt-1.5 font-mono text-2xl font-bold text-cyan-400">
            {summary ? `${summary.avg_latency_ms.toFixed(1)} ms` : "—"}
          </div>
        </div>
      </div>

      {/* Filter Bar & Table */}
      <div className="rounded-xl border border-slate-800 bg-slate-900/90 p-4">
        <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
          <div className="flex items-center gap-2">
            <Shield className="h-4 w-4 text-emerald-400" />
            <h2 className="text-sm font-semibold text-slate-100">
              Append-Only Query Audit Ledger
            </h2>
          </div>

          <div className="flex items-center gap-2">
            <select
              value={statusFilter}
              onChange={(e) => setStatusFilter(e.target.value as AuditStatus | "all")}
              className="rounded-lg border border-slate-700 bg-slate-950 px-2.5 py-1.5 text-xs text-slate-200 focus:border-cyan-500 focus:outline-none"
            >
              <option value="all">All statuses</option>
              <option value="success">Success</option>
              <option value="blocked">Blocked</option>
              <option value="error">Error</option>
              <option value="timeout">Timeout</option>
            </select>

            <button
              type="button"
              disabled={loading}
              onClick={() => {
                void loadAudit();
              }}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-slate-700 disabled:opacity-50"
            >
              <RefreshCw className={`h-3.5 w-3.5 ${loading ? "animate-spin" : ""}`} />
              Refresh
            </button>
          </div>
        </div>

        {error && (
          <div className="mb-3 rounded-lg border border-rose-500/40 bg-rose-500/10 p-3 text-xs text-rose-200">
            {error}
          </div>
        )}

        {events.length === 0 ? (
          <div className="rounded-lg border border-dashed border-slate-800 p-8 text-center text-xs text-slate-400">
            No audit events recorded yet. Run a query in the Analytics Copilot tab to populate the
            immutable ledger.
          </div>
        ) : (
          <div className="overflow-x-auto rounded-lg border border-slate-800">
            <table className="min-w-full divide-y divide-slate-800 text-left text-xs">
              <thead className="bg-slate-950 text-slate-400">
                <tr>
                  <th className="px-3 py-2.5 font-mono">ID</th>
                  <th className="px-3 py-2.5">Status</th>
                  <th className="px-3 py-2.5">Mode</th>
                  <th className="px-3 py-2.5">Question</th>
                  <th className="px-3 py-2.5 font-mono">Rows</th>
                  <th className="px-3 py-2.5 font-mono">Retries</th>
                  <th className="px-3 py-2.5 font-mono">Latency</th>
                  <th className="px-3 py-2.5 font-mono">Chart</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-800/70 bg-slate-950/40">
                {events.map((ev) => (
                  <tr key={ev.id} className="hover:bg-slate-800/40">
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-slate-400">
                      #{ev.id}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2">
                      <span
                        className={`inline-block rounded-full border px-2 py-0.5 font-mono text-[10px] uppercase ${STATUS_BADGE[ev.status]}`}
                      >
                        {ev.status}
                      </span>
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] text-slate-300">
                      {ev.mode}
                    </td>
                    <td className="max-w-xs truncate px-3 py-2 text-slate-200" title={ev.question}>
                      {ev.question}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-slate-300">
                      {ev.row_count}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-slate-300">
                      {ev.retries_used}
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-slate-300">
                      {ev.total_latency_ms.toFixed(1)} ms
                    </td>
                    <td className="whitespace-nowrap px-3 py-2 font-mono text-[11px] text-cyan-300">
                      {ev.chart_type ?? "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        )}
      </div>
    </div>
  );
};

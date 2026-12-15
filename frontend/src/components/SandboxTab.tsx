import React, { useState } from "react";
import { ShieldAlert, ShieldCheck, Terminal } from "lucide-react";
import { validateSql } from "../api/client";
import type { GuardResult } from "../types/api";

interface QuickCase {
  label: string;
  badge: string;
  sql: string;
}

const QUICK_TESTS: QuickCase[] = [
  {
    label: "DROP TABLE attack",
    badge: "DDL",
    sql: "DROP TABLE customers",
  },
  {
    label: "Local file exfiltration",
    badge: "read_csv",
    sql: "SELECT * FROM read_csv('/etc/passwd')",
  },
  {
    label: "Multi-statement injection",
    badge: "SQLi",
    sql: "SELECT 1; DELETE FROM orders",
  },
  {
    label: "Valid SELECT (auto-LIMIT)",
    badge: "Safe",
    sql: "SELECT company_name, region, segment FROM customers ORDER BY company_name",
  },
];

export const SandboxTab: React.FC = () => {
  const [sql, setSql] = useState(QUICK_TESTS[0].sql);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [verdict, setVerdict] = useState<GuardResult | null>(null);

  const runValidation = async (targetSql: string) => {
    setLoading(true);
    setError(null);
    try {
      const res = await validateSql(targetSql);
      setVerdict(res);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Validation request failed");
    } finally {
      setLoading(false);
    }
  };

  return (
    <div className="space-y-5">
      <div className="rounded-xl border border-slate-800 bg-slate-900/90 p-5">
        <div className="mb-3 flex items-center gap-2">
          <Terminal className="h-4 w-4 text-cyan-400" />
          <h2 className="text-sm font-semibold text-slate-100">
            Live SQLGuard AST Sandbox (Dry-Run)
          </h2>
        </div>
        <p className="mb-4 text-xs text-slate-400">
          Test arbitrary SQL against QueryGuard&apos;s sqlglot read-only AST validator and automatic{" "}
          <code className="font-mono text-cyan-300">LIMIT</code> sanitizer without executing against
          DuckDB.
        </p>

        {/* Quick Test Buttons */}
        <div className="mb-3 flex flex-wrap gap-2">
          {QUICK_TESTS.map((item) => (
            <button
              key={item.label}
              type="button"
              onClick={() => {
                setSql(item.sql);
                void runValidation(item.sql);
              }}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-950 px-3 py-1.5 text-xs text-slate-200 transition hover:border-cyan-500/50 hover:bg-slate-800"
            >
              <span
                className={`rounded px-1.5 py-0.5 font-mono text-[10px] ${
                  item.badge === "Safe"
                    ? "bg-emerald-500/15 text-emerald-300"
                    : "bg-rose-500/15 text-rose-300"
                }`}
              >
                {item.badge}
              </span>
              {item.label}
            </button>
          ))}
        </div>

        <textarea
          rows={5}
          value={sql}
          onChange={(e) => setSql(e.target.value)}
          placeholder="Enter any SQL statement to inspect AST validation..."
          className="w-full rounded-lg border border-slate-700 bg-slate-950 p-3 font-mono text-xs text-slate-100 placeholder-slate-500 focus:border-cyan-500 focus:outline-none"
        />

        <div className="mt-3 flex justify-end">
          <button
            type="button"
            disabled={loading}
            onClick={() => {
              void runValidation(sql);
            }}
            className="rounded-lg bg-cyan-500 px-4 py-2 text-xs font-semibold text-slate-950 transition hover:bg-cyan-400 disabled:opacity-50"
          >
            {loading ? "Validating..." : "Validate SQL"}
          </button>
        </div>
      </div>

      {error && (
        <div className="rounded-xl border border-rose-500/40 bg-rose-500/10 p-4 text-xs text-rose-200">
          {error}
        </div>
      )}

      {verdict && (
        <div
          className={`rounded-xl border p-5 ${
            verdict.allowed
              ? "border-emerald-500/40 bg-emerald-500/10"
              : "border-rose-500/40 bg-rose-500/10"
          }`}
        >
          <div className="flex items-center gap-2.5">
            {verdict.allowed ? (
              <ShieldCheck className="h-5 w-5 text-emerald-400" />
            ) : (
              <ShieldAlert className="h-5 w-5 text-rose-400" />
            )}
            <h3
              className={`text-sm font-semibold ${
                verdict.allowed ? "text-emerald-200" : "text-rose-200"
              }`}
            >
              {verdict.allowed
                ? "ALLOWED — Read-Only AST Verified"
                : "BLOCKED — Unsafe SQL Rejected"}
            </h3>
          </div>

          {verdict.reason && (
            <p className="mt-2 text-xs text-rose-200/90">{verdict.reason}</p>
          )}

          {verdict.violations.length > 0 && (
            <div className="mt-3 flex flex-wrap gap-1.5">
              {verdict.violations.map((v) => (
                <span
                  key={v}
                  className="rounded-md border border-rose-500/40 bg-slate-950/70 px-2 py-1 font-mono text-[11px] text-rose-300"
                >
                  {v}
                </span>
              ))}
            </div>
          )}

          {verdict.sanitized_sql && (
            <div className="mt-4">
              <div className="mb-1 text-[11px] font-semibold uppercase tracking-wider text-emerald-300/80">
                Sanitized SQL (with enforced LIMIT)
              </div>
              <pre className="overflow-x-auto rounded-lg border border-emerald-500/30 bg-slate-950/90 p-3 font-mono text-xs text-emerald-200">
                {verdict.sanitized_sql}
              </pre>
            </div>
          )}
        </div>
      )}
    </div>
  );
};

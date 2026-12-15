import React, { useState } from "react";
import {
  Bar,
  BarChart,
  CartesianGrid,
  Legend,
  Line,
  LineChart,
  ResponsiveContainer,
  Scatter,
  ScatterChart,
  Tooltip,
  XAxis,
  YAxis,
} from "recharts";
import { BarChart3, Download, Table2 } from "lucide-react";
import type { ChartSpec } from "../types/api";

interface ChartRendererProps {
  spec: ChartSpec;
  columns: string[];
}

const SERIES_COLORS = ["#22d3ee", "#34d399", "#fbbf24", "#a78bfa", "#fb7185"];

function formatCell(val: unknown): string {
  if (val === null || val === undefined) return "—";
  if (typeof val === "number") {
    if (Number.isInteger(val)) return val.toLocaleString();
    return val.toLocaleString(undefined, { maximumFractionDigits: 2 });
  }
  return String(val);
}

function humanize(key: string): string {
  return key.replace(/_/g, " ").replace(/\b\w/g, (ch) => ch.toUpperCase());
}

function exportCsv(spec: ChartSpec, columns: string[]): void {
  const headers = columns.length > 0 ? columns : Object.keys(spec.data[0] ?? {});
  if (headers.length === 0) return;

  const escapeCsv = (val: unknown): string => {
    const raw = val === null || val === undefined ? "" : String(val);
    if (raw.includes(",") || raw.includes('"') || raw.includes("\n")) {
      return `"${raw.replace(/"/g, '""')}"`;
    }
    return raw;
  };

  const lines = [
    headers.map(escapeCsv).join(","),
    ...spec.data.map((row) => headers.map((h) => escapeCsv(row[h])).join(",")),
  ];
  const blob = new Blob([lines.join("\n")], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = "queryguard_results.csv";
  anchor.click();
  URL.revokeObjectURL(url);
}

export const ChartRenderer: React.FC<ChartRendererProps> = ({ spec, columns }) => {
  const [viewMode, setViewMode] = useState<"chart" | "table">(
    spec.chart_type === "table" ? "table" : "chart"
  );

  const tableColumns =
    columns.length > 0 ? columns : spec.data.length > 0 ? Object.keys(spec.data[0]) : [];

  const showTable = spec.chart_type === "table" || viewMode === "table";

  const renderDataTable = () => {
    if (spec.data.length === 0 || tableColumns.length === 0) {
      return (
        <div className="rounded-lg border border-slate-800 bg-slate-950/60 p-8 text-center text-sm text-slate-400">
          Query executed cleanly and returned 0 rows.
        </div>
      );
    }

    return (
      <div className="max-h-96 overflow-auto rounded-lg border border-slate-800">
        <table className="min-w-full divide-y divide-slate-800 text-left text-xs">
          <thead className="sticky top-0 bg-slate-900 text-slate-400">
            <tr>
              {tableColumns.map((col) => (
                <th key={col} className="whitespace-nowrap px-3 py-2.5 font-mono font-semibold">
                  {col}
                </th>
              ))}
            </tr>
          </thead>
          <tbody className="divide-y divide-slate-800/70 bg-slate-950/40">
            {spec.data.map((row, idx) => (
              <tr key={idx} className="hover:bg-slate-800/40">
                {tableColumns.map((col) => (
                  <td
                    key={col}
                    className="whitespace-nowrap px-3 py-2 font-mono text-slate-200"
                  >
                    {formatCell(row[col])}
                  </td>
                ))}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    );
  };

  const renderChart = () => {
    if (spec.chart_type === "kpi") {
      const row = spec.data[0] ?? {};
      return (
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {spec.y_keys.map((key, idx) => (
            <div
              key={key}
              className="rounded-xl border border-slate-800 bg-slate-950/80 p-5 shadow-sm"
            >
              <div className="text-xs font-medium uppercase tracking-wider text-slate-400">
                {humanize(key)}
              </div>
              <div
                className="mt-2 font-mono text-3xl font-bold"
                style={{ color: SERIES_COLORS[idx % SERIES_COLORS.length] }}
              >
                {formatCell(row[key])}
              </div>
              {spec.x_key && row[spec.x_key] !== undefined && (
                <div className="mt-2 text-xs text-slate-400">
                  {humanize(spec.x_key)}: <span className="text-slate-200">{formatCell(row[spec.x_key])}</span>
                </div>
              )}
            </div>
          ))}
        </div>
      );
    }

    if (spec.chart_type === "line" && spec.x_key) {
      return (
        <div className="h-80 w-full">
          <ResponsiveContainer width="100%" height="100%">
            <LineChart data={spec.data} margin={{ top: 10, right: 20, left: 10, bottom: 10 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
              <XAxis dataKey={spec.x_key} stroke="#94a3b8" tick={{ fontSize: 11 }} />
              <YAxis stroke="#94a3b8" tick={{ fontSize: 11 }} />
              <Tooltip
                contentStyle={{
                  backgroundColor: "#0f172a",
                  border: "1px solid #334155",
                  borderRadius: "8px",
                  fontSize: "12px",
                }}
              />
              <Legend wrapperStyle={{ fontSize: "12px" }} />
              {spec.y_keys.map((yKey, idx) => (
                <Line
                  key={yKey}
                  type="monotone"
                  dataKey={yKey}
                  name={humanize(yKey)}
                  stroke={SERIES_COLORS[idx % SERIES_COLORS.length]}
                  strokeWidth={2.5}
                  dot={{ r: 3 }}
                  activeDot={{ r: 5 }}
                />
              ))}
            </LineChart>
          </ResponsiveContainer>
        </div>
      );
    }

    if (spec.chart_type === "bar" && spec.x_key) {
      return (
        <div className="h-80 w-full">
          <ResponsiveContainer width="100%" height="100%">
            <BarChart data={spec.data} margin={{ top: 10, right: 20, left: 10, bottom: 10 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
              <XAxis dataKey={spec.x_key} stroke="#94a3b8" tick={{ fontSize: 11 }} />
              <YAxis stroke="#94a3b8" tick={{ fontSize: 11 }} />
              <Tooltip
                contentStyle={{
                  backgroundColor: "#0f172a",
                  border: "1px solid #334155",
                  borderRadius: "8px",
                  fontSize: "12px",
                }}
              />
              <Legend wrapperStyle={{ fontSize: "12px" }} />
              {spec.y_keys.map((yKey, idx) => (
                <Bar
                  key={yKey}
                  dataKey={yKey}
                  name={humanize(yKey)}
                  fill={SERIES_COLORS[idx % SERIES_COLORS.length]}
                  radius={[4, 4, 0, 0]}
                />
              ))}
            </BarChart>
          </ResponsiveContainer>
        </div>
      );
    }

    if (spec.chart_type === "scatter" && spec.x_key && spec.y_keys.length > 0) {
      const yKey = spec.y_keys[0];
      return (
        <div className="h-80 w-full">
          <ResponsiveContainer width="100%" height="100%">
            <ScatterChart margin={{ top: 10, right: 20, left: 10, bottom: 10 }}>
              <CartesianGrid strokeDasharray="3 3" stroke="#1e293b" />
              <XAxis
                type="number"
                dataKey={spec.x_key}
                name={humanize(spec.x_key)}
                stroke="#94a3b8"
                tick={{ fontSize: 11 }}
              />
              <YAxis
                type="number"
                dataKey={yKey}
                name={humanize(yKey)}
                stroke="#94a3b8"
                tick={{ fontSize: 11 }}
              />
              <Tooltip
                cursor={{ strokeDasharray: "3 3" }}
                contentStyle={{
                  backgroundColor: "#0f172a",
                  border: "1px solid #334155",
                  borderRadius: "8px",
                  fontSize: "12px",
                }}
              />
              <Scatter
                name={`${humanize(yKey)} vs ${humanize(spec.x_key)}`}
                data={spec.data}
                fill={SERIES_COLORS[0]}
              />
            </ScatterChart>
          </ResponsiveContainer>
        </div>
      );
    }

    return renderDataTable();
  };

  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/80 p-5">
      <div className="mb-4 flex flex-wrap items-center justify-between gap-3">
        <div>
          <div className="flex items-center gap-2">
            <h3 className="text-sm font-semibold text-slate-100">{spec.title}</h3>
            <span className="rounded-full border border-cyan-500/30 bg-cyan-500/10 px-2 py-0.5 font-mono text-[10px] uppercase text-cyan-300">
              {spec.chart_type}
            </span>
          </div>
          <p className="mt-0.5 text-xs text-slate-400">{spec.reason}</p>
        </div>

        <div className="flex items-center gap-2">
          {spec.chart_type !== "table" && (
            <div className="inline-flex rounded-lg border border-slate-800 bg-slate-950 p-0.5">
              <button
                type="button"
                onClick={() => setViewMode("chart")}
                className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-xs font-medium transition ${
                  viewMode === "chart"
                    ? "bg-slate-800 text-cyan-300"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <BarChart3 className="h-3.5 w-3.5" />
                Chart
              </button>
              <button
                type="button"
                onClick={() => setViewMode("table")}
                className={`inline-flex items-center gap-1 rounded-md px-2.5 py-1 text-xs font-medium transition ${
                  viewMode === "table"
                    ? "bg-slate-800 text-cyan-300"
                    : "text-slate-400 hover:text-slate-200"
                }`}
              >
                <Table2 className="h-3.5 w-3.5" />
                Table
              </button>
            </div>
          )}

          {spec.data.length > 0 && (
            <button
              type="button"
              onClick={() => exportCsv(spec, tableColumns)}
              className="inline-flex items-center gap-1.5 rounded-lg border border-slate-700 bg-slate-800 px-2.5 py-1.5 text-xs font-medium text-slate-200 transition hover:bg-slate-700"
            >
              <Download className="h-3.5 w-3.5" />
              Export CSV
            </button>
          )}
        </div>
      </div>

      {showTable ? renderDataTable() : renderChart()}
    </div>
  );
};

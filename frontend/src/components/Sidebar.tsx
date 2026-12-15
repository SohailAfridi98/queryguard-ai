import React, { useRef, useState } from "react";
import {
  ChevronDown,
  ChevronRight,
  Database,
  FileSpreadsheet,
  Sparkles,
  Table2,
  Trash2,
  Upload,
} from "lucide-react";
import type { SchemaResponse, UploadSessionInfo } from "../types/api";

interface SidebarProps {
  activeSessionId: string | null;
  sessions: UploadSessionInfo[];
  schema: SchemaResponse | null;
  schemaLoading: boolean;
  uploading: boolean;
  uploadError: string | null;
  onSelectSession: (sessionId: string | null) => void;
  onUploadFile: (file: File) => Promise<void>;
  onDeleteSession: (sessionId: string) => Promise<void>;
  onSelectStarterQuestion: (question: string) => void;
}

const ENTERPRISE_STARTERS: string[] = [
  "What is total active MRR by region?",
  "Show monthly net revenue trend for completed orders",
  "Compare average CSAT score and resolution hours by ticket priority",
  "Which top 10 customers generate the highest active ARR?",
  "What is gross margin by product category?",
];

export const Sidebar: React.FC<SidebarProps> = ({
  activeSessionId,
  sessions,
  schema,
  schemaLoading,
  uploading,
  uploadError,
  onSelectSession,
  onUploadFile,
  onDeleteSession,
  onSelectStarterQuestion,
}) => {
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const [dragOver, setDragOver] = useState(false);
  const [schemaOpen, setSchemaOpen] = useState(true);
  const [metricsOpen, setMetricsOpen] = useState(true);
  const [expandedTables, setExpandedTables] = useState<Record<string, boolean>>({});

  const activeSession = sessions.find((s) => s.session_id === activeSessionId) ?? null;

  const starterQuestions = activeSession
    ? [
        `How many rows are in ${activeSession.table_name}?`,
        `Show the first 10 rows of ${activeSession.table_name}`,
        `Summarize numeric columns in ${activeSession.table_name}`,
      ]
    : ENTERPRISE_STARTERS;

  const handleFileChange = async (file: File | undefined) => {
    if (!file) return;
    await onUploadFile(file);
  };

  const handleDrop = async (event: React.DragEvent<HTMLDivElement>) => {
    event.preventDefault();
    setDragOver(false);
    const file = event.dataTransfer.files[0];
    await handleFileChange(file);
  };

  const toggleTable = (name: string) => {
    setExpandedTables((prev) => ({ ...prev, [name]: !prev[name] }));
  };

  return (
    <aside className="flex h-full w-full flex-col gap-4 overflow-y-auto border-r border-slate-800 bg-slate-900/70 p-4 lg:w-80 lg:shrink-0">
      {/* Dataset Switcher */}
      <section className="space-y-2.5">
        <div className="flex items-center justify-between">
          <h2 className="text-xs font-semibold uppercase tracking-wider text-slate-400">
            Data Source
          </h2>
          <span className="rounded-full bg-slate-800 px-2 py-0.5 text-[11px] font-medium text-slate-300">
            {activeSession ? "Isolated DuckDB" : "Enterprise DB"}
          </span>
        </div>

        <button
          type="button"
          onClick={() => onSelectSession(null)}
          className={`flex w-full items-center gap-2.5 rounded-lg border px-3 py-2 text-left text-sm transition ${
            activeSessionId === null
              ? "border-cyan-500/60 bg-cyan-500/10 text-cyan-200"
              : "border-slate-800 bg-slate-900 text-slate-300 hover:border-slate-700 hover:bg-slate-800/60"
          }`}
        >
          <Database className="h-4 w-4 shrink-0 text-cyan-400" />
          <div className="min-w-0 flex-1">
            <div className="truncate font-medium">Enterprise SaaS DB</div>
            <div className="text-[11px] text-slate-400">5 tables · 10 canonical metrics</div>
          </div>
        </button>

        {/* Drag-and-Drop CSV / Parquet Uploader */}
        <div
          onDragOver={(e) => {
            e.preventDefault();
            setDragOver(true);
          }}
          onDragLeave={() => setDragOver(false)}
          onDrop={(e) => {
            void handleDrop(e);
          }}
          className={`rounded-lg border border-dashed p-3 text-center transition ${
            dragOver
              ? "border-cyan-400 bg-cyan-500/10"
              : "border-slate-700 bg-slate-950/60 hover:border-slate-600"
          }`}
        >
          <input
            ref={fileInputRef}
            type="file"
            accept=".csv,.parquet"
            className="hidden"
            onChange={(e) => {
              void handleFileChange(e.target.files?.[0]);
              e.target.value = "";
            }}
          />
          <Upload className="mx-auto mb-1.5 h-4 w-4 text-slate-400" />
          <p className="text-xs text-slate-300">Upload CSV or Parquet</p>
          <p className="mb-2 text-[11px] text-slate-500">Isolated in-memory DuckDB session</p>
          <button
            type="button"
            disabled={uploading}
            onClick={() => fileInputRef.current?.click()}
            className="inline-flex items-center gap-1.5 rounded-md bg-slate-800 px-2.5 py-1 text-xs font-medium text-slate-200 transition hover:bg-slate-700 disabled:opacity-50"
          >
            {uploading ? "Uploading..." : "Choose File"}
          </button>
          {uploadError && (
            <p className="mt-2 rounded bg-rose-500/10 px-2 py-1 text-left text-[11px] text-rose-300">
              {uploadError}
            </p>
          )}
        </div>

        {/* Active Isolated Upload Sessions */}
        {sessions.length > 0 && (
          <div className="space-y-1.5 pt-1">
            <div className="text-[11px] font-medium uppercase tracking-wider text-slate-500">
              Active Upload Sessions ({sessions.length})
            </div>
            {sessions.map((sess) => {
              const isSelected = sess.session_id === activeSessionId;
              return (
                <div
                  key={sess.session_id}
                  className={`flex items-center gap-2 rounded-lg border px-2.5 py-2 text-xs transition ${
                    isSelected
                      ? "border-emerald-500/60 bg-emerald-500/10 text-emerald-100"
                      : "border-slate-800 bg-slate-900/90 text-slate-300 hover:border-slate-700"
                  }`}
                >
                  <button
                    type="button"
                    onClick={() => onSelectSession(sess.session_id)}
                    className="flex min-w-0 flex-1 items-center gap-2 text-left"
                  >
                    <FileSpreadsheet className="h-3.5 w-3.5 shrink-0 text-emerald-400" />
                    <div className="min-w-0 flex-1">
                      <div className="truncate font-medium">{sess.filename}</div>
                      <div className="truncate font-mono text-[10px] text-slate-400">
                        {sess.table_name} · {sess.row_count.toLocaleString()} rows
                      </div>
                    </div>
                  </button>
                  <button
                    type="button"
                    title="Delete isolated session"
                    onClick={() => {
                      void onDeleteSession(sess.session_id);
                    }}
                    className="rounded p-1 text-slate-400 transition hover:bg-rose-500/15 hover:text-rose-300"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              );
            })}
          </div>
        )}
      </section>

      {/* Schema Explorer */}
      <section className="border-t border-slate-800 pt-3">
        <button
          type="button"
          onClick={() => setSchemaOpen((v) => !v)}
          className="flex w-full items-center justify-between text-xs font-semibold uppercase tracking-wider text-slate-400 hover:text-slate-200"
        >
          <span className="flex items-center gap-1.5">
            <Table2 className="h-3.5 w-3.5 text-cyan-400" />
            Schema Explorer ({schema?.schema_catalog.tables.length ?? 0})
          </span>
          {schemaOpen ? <ChevronDown className="h-3.5 w-3.5" /> : <ChevronRight className="h-3.5 w-3.5" />}
        </button>

        {schemaOpen && (
          <div className="mt-2 space-y-1.5">
            {schemaLoading ? (
              <p className="text-xs text-slate-500">Loading schema...</p>
            ) : !schema || schema.schema_catalog.tables.length === 0 ? (
              <p className="text-xs text-slate-500">No tables available.</p>
            ) : (
              schema.schema_catalog.tables.map((table) => {
                const isExpanded = !!expandedTables[table.name];
                return (
                  <div
                    key={table.name}
                    className="rounded-md border border-slate-800 bg-slate-950/60"
                  >
                    <button
                      type="button"
                      onClick={() => toggleTable(table.name)}
                      className="flex w-full items-center justify-between px-2.5 py-1.5 text-left text-xs hover:bg-slate-800/40"
                    >
                      <span className="flex items-center gap-1.5 font-mono font-medium text-slate-200">
                        {isExpanded ? (
                          <ChevronDown className="h-3 w-3 text-slate-500" />
                        ) : (
                          <ChevronRight className="h-3 w-3 text-slate-500" />
                        )}
                        {table.name}
                      </span>
                      <span className="text-[10px] text-slate-500">
                        {table.row_count.toLocaleString()} rows
                      </span>
                    </button>
                    {isExpanded && (
                      <div className="border-t border-slate-800/80 px-2.5 py-1.5">
                        <ul className="space-y-1">
                          {table.columns.map((col) => (
                            <li
                              key={col.name}
                              className="flex items-center justify-between gap-2 text-[11px]"
                            >
                              <span className="truncate font-mono text-slate-300">{col.name}</span>
                              <span className="shrink-0 font-mono text-[10px] text-slate-500">
                                {col.data_type}
                              </span>
                            </li>
                          ))}
                        </ul>
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        )}
      </section>

      {/* Semantic Metrics */}
      {schema && schema.metrics.length > 0 && (
        <section className="border-t border-slate-800 pt-3">
          <button
            type="button"
            onClick={() => setMetricsOpen((v) => !v)}
            className="flex w-full items-center justify-between text-xs font-semibold uppercase tracking-wider text-slate-400 hover:text-slate-200"
          >
            <span>Semantic Metrics ({schema.metrics.length})</span>
            {metricsOpen ? (
              <ChevronDown className="h-3.5 w-3.5" />
            ) : (
              <ChevronRight className="h-3.5 w-3.5" />
            )}
          </button>

          {metricsOpen && (
            <div className="mt-2 max-h-56 space-y-2 overflow-y-auto pr-1">
              {schema.metrics.map((metric) => (
                <div
                  key={metric.name}
                  className="rounded-md border border-slate-800 bg-slate-950/60 p-2 text-xs"
                >
                  <div className="flex items-center justify-between gap-1">
                    <span className="font-medium text-cyan-300">{metric.display_name}</span>
                    <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-slate-400">
                      {metric.name}
                    </span>
                  </div>
                  <p className="mt-1 text-[11px] text-slate-400">{metric.description}</p>
                  <code className="mt-1.5 block overflow-x-auto rounded bg-slate-900 px-1.5 py-1 font-mono text-[10px] text-emerald-300">
                    {metric.sql_formula}
                  </code>
                </div>
              ))}
            </div>
          )}
        </section>
      )}

      {/* Starter Questions */}
      <section className="border-t border-slate-800 pt-3">
        <h2 className="mb-2 flex items-center gap-1.5 text-xs font-semibold uppercase tracking-wider text-slate-400">
          <Sparkles className="h-3.5 w-3.5 text-amber-400" />
          Starter Questions
        </h2>
        <div className="space-y-1.5">
          {starterQuestions.map((q) => (
            <button
              key={q}
              type="button"
              onClick={() => onSelectStarterQuestion(q)}
              className="block w-full rounded-md border border-slate-800 bg-slate-950/60 px-2.5 py-2 text-left text-xs text-slate-300 transition hover:border-cyan-500/40 hover:bg-slate-800/80 hover:text-white"
            >
              {q}
            </button>
          ))}
        </div>
      </section>
    </aside>
  );
};

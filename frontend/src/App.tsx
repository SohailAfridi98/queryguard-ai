import React, { useCallback, useEffect, useState } from "react";
import { ClipboardList, ShieldCheck, Sparkles, Terminal } from "lucide-react";
import {
  deleteSession,
  fetchHealth,
  fetchSchema,
  fetchSessions,
  runQuery,
  uploadSessionFile,
} from "./api/client";
import { AuditLogTab } from "./components/AuditLogTab";
import { CopilotTab } from "./components/CopilotTab";
import { SandboxTab } from "./components/SandboxTab";
import { Sidebar } from "./components/Sidebar";
import type {
  AnalyticsResponse,
  HealthResponse,
  PipelineMode,
  SchemaResponse,
  UploadSessionInfo,
} from "./types/api";

type ActiveTab = "copilot" | "sandbox" | "audit";

export const App: React.FC = () => {
  const [activeTab, setActiveTab] = useState<ActiveTab>("copilot");
  const [health, setHealth] = useState<HealthResponse | null>(null);

  const [sessions, setSessions] = useState<UploadSessionInfo[]>([]);
  const [activeSessionId, setActiveSessionId] = useState<string | null>(null);
  const [schema, setSchema] = useState<SchemaResponse | null>(null);
  const [schemaLoading, setSchemaLoading] = useState(false);

  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState<string | null>(null);

  const [question, setQuestion] = useState("");
  const [mode, setMode] = useState<PipelineMode>("self_correcting");
  const [queryLoading, setQueryLoading] = useState(false);
  const [queryError, setQueryError] = useState<string | null>(null);
  const [queryResult, setQueryResult] = useState<AnalyticsResponse | null>(null);
  const [auditRefreshCount, setAuditRefreshCount] = useState(0);

  const loadSchema = useCallback(async (sessionId: string | null) => {
    setSchemaLoading(true);
    try {
      const data = await fetchSchema(sessionId);
      setSchema(data);
    } catch {
      setSchema(null);
    } finally {
      setSchemaLoading(false);
    }
  }, []);

  useEffect(() => {
    void fetchHealth()
      .then(setHealth)
      .catch(() => setHealth(null));
    void fetchSessions()
      .then(setSessions)
      .catch(() => setSessions([]));
  }, []);

  useEffect(() => {
    void loadSchema(activeSessionId);
  }, [activeSessionId, loadSchema]);

  const handleUploadFile = async (file: File) => {
    setUploading(true);
    setUploadError(null);
    try {
      const created = await uploadSessionFile(file);
      const updated = await fetchSessions();
      setSessions(updated);
      setActiveSessionId(created.session_id);
      setActiveTab("copilot");
      setQueryResult(null);
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "Upload failed");
    } finally {
      setUploading(false);
    }
  };

  const handleDeleteSession = async (sessionId: string) => {
    try {
      await deleteSession(sessionId);
      setSessions((prev) => prev.filter((s) => s.session_id !== sessionId));
      if (activeSessionId === sessionId) {
        setActiveSessionId(null);
      }
    } catch (err) {
      setUploadError(err instanceof Error ? err.message : "Failed to delete session");
    }
  };

  const executeQuestion = async (overrideQuestion?: string) => {
    const q = (overrideQuestion ?? question).trim();
    if (!q) return;

    setQueryLoading(true);
    setQueryError(null);
    try {
      const res = await runQuery({
        question: q,
        mode,
        session_id: activeSessionId,
        include_insights: true,
      });
      setQueryResult(res);
      setAuditRefreshCount((n) => n + 1);
    } catch (err) {
      setQueryError(err instanceof Error ? err.message : "Query failed");
    } finally {
      setQueryLoading(false);
    }
  };

  const handleSelectStarter = (starter: string) => {
    setQuestion(starter);
    setActiveTab("copilot");
    void executeQuestion(starter);
  };

  const activeSession = sessions.find((s) => s.session_id === activeSessionId) ?? null;
  const activeDatasetLabel = activeSession
    ? `${activeSession.filename} (${activeSession.table_name})`
    : "Enterprise SaaS DB";

  return (
    <div className="flex min-h-screen flex-col bg-slate-950 text-slate-100">
      {/* Top Header */}
      <header className="sticky top-0 z-20 border-b border-slate-800 bg-slate-950/90 backdrop-blur">
        <div className="flex flex-wrap items-center justify-between gap-4 px-5 py-3">
          <div className="flex items-center gap-3">
            <div className="flex h-9 w-9 items-center justify-center rounded-lg border border-cyan-500/40 bg-cyan-500/10">
              <ShieldCheck className="h-5 w-5 text-cyan-400" />
            </div>
            <div>
              <div className="flex items-center gap-2">
                <h1 className="text-base font-bold tracking-tight text-white">QueryGuard AI</h1>
                <span className="rounded bg-slate-800 px-1.5 py-0.5 font-mono text-[10px] text-cyan-300">
                  v{health?.version ?? "0.1.0"}
                </span>
              </div>
              <p className="text-[11px] text-slate-400">
                Safe Text-to-SQL · Auto-Charting · Immutable Audit Governance
              </p>
            </div>
          </div>

          {/* Navigation Tabs */}
          <nav className="flex items-center gap-1 rounded-xl border border-slate-800 bg-slate-900 p-1">
            <button
              type="button"
              onClick={() => setActiveTab("copilot")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                activeTab === "copilot"
                  ? "bg-cyan-500 text-slate-950"
                  : "text-slate-300 hover:bg-slate-800 hover:text-white"
              }`}
            >
              <Sparkles className="h-3.5 w-3.5" />
              Analytics Copilot
            </button>

            <button
              type="button"
              onClick={() => setActiveTab("sandbox")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                activeTab === "sandbox"
                  ? "bg-cyan-500 text-slate-950"
                  : "text-slate-300 hover:bg-slate-800 hover:text-white"
              }`}
            >
              <Terminal className="h-3.5 w-3.5" />
              SQL Guardrail Sandbox
            </button>

            <button
              type="button"
              onClick={() => setActiveTab("audit")}
              className={`inline-flex items-center gap-1.5 rounded-lg px-3 py-1.5 text-xs font-medium transition ${
                activeTab === "audit"
                  ? "bg-cyan-500 text-slate-950"
                  : "text-slate-300 hover:bg-slate-800 hover:text-white"
              }`}
            >
              <ClipboardList className="h-3.5 w-3.5" />
              Audit Log
            </button>
          </nav>

          {/* Runtime Model Pill */}
          <div className="hidden items-center gap-2 text-xs xl:flex">
            <span
              className={`h-2 w-2 rounded-full ${health ? "bg-emerald-400" : "bg-amber-400"}`}
            />
            <span className="font-mono text-[11px] text-slate-400">
              {health ? health.model : "API offline"}
            </span>
          </div>
        </div>
      </header>

      {/* Main Split Workspace */}
      <div className="flex flex-1 flex-col lg:flex-row">
        <Sidebar
          activeSessionId={activeSessionId}
          sessions={sessions}
          schema={schema}
          schemaLoading={schemaLoading}
          uploading={uploading}
          uploadError={uploadError}
          onSelectSession={(id) => {
            setActiveSessionId(id);
            setQueryResult(null);
            setQueryError(null);
          }}
          onUploadFile={handleUploadFile}
          onDeleteSession={handleDeleteSession}
          onSelectStarterQuestion={handleSelectStarter}
        />

        <main className="flex-1 overflow-y-auto p-5 lg:p-6">
          <div className="mx-auto max-w-6xl">
            {activeTab === "copilot" && (
              <CopilotTab
                question={question}
                onQuestionChange={setQuestion}
                mode={mode}
                onModeChange={setMode}
                activeDatasetLabel={activeDatasetLabel}
                loading={queryLoading}
                error={queryError}
                result={queryResult}
                onSubmit={() => executeQuestion()}
              />
            )}

            {activeTab === "sandbox" && <SandboxTab />}

            {activeTab === "audit" && <AuditLogTab refreshTrigger={auditRefreshCount} />}
          </div>
        </main>
      </div>
    </div>
  );
};

export default App;

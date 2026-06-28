import { useEffect, useRef, useState } from "react";
import { useNavigate } from "react-router-dom";
import { api, ApiError, progressSocketUrl } from "../api";
import type { ProgressMessage, ResourceGroup } from "../types";
import ProgressTracker from "../components/ProgressTracker";

export default function Dashboard() {
  const navigate = useNavigate();

  const [groups, setGroups] = useState<ResourceGroup[]>([]);
  const [selected, setSelected] = useState("");
  const [loadingGroups, setLoadingGroups] = useState(true);
  const [groupsError, setGroupsError] = useState<string | null>(null);

  const [running, setRunning] = useState(false);
  const [messages, setMessages] = useState<ProgressMessage[]>([]);
  const [analysisError, setAnalysisError] = useState<string | null>(null);

  const socketRef = useRef<WebSocket | null>(null);

  useEffect(() => {
    let cancelled = false;
    (async () => {
      try {
        const data = await api.getResourceGroups();
        if (cancelled) return;
        setGroups(data);
        if (data.length > 0) setSelected(data[0].name);
      } catch (err) {
        if (cancelled) return;
        setGroupsError(
          err instanceof ApiError
            ? err.message
            : "Failed to load resource groups.",
        );
      } finally {
        if (!cancelled) setLoadingGroups(false);
      }
    })();
    return () => {
      cancelled = true;
    };
  }, []);

  // Clean up any open socket on unmount.
  useEffect(() => {
    return () => {
      socketRef.current?.close();
    };
  }, []);

  const runAnalysis = async () => {
    if (!selected || running) return;

    setRunning(true);
    setAnalysisError(null);
    setMessages([]);

    const analysisId = crypto.randomUUID();

    // Open the progress socket before starting the analysis so we don't miss
    // any early messages.
    const socket = new WebSocket(progressSocketUrl(analysisId));
    socketRef.current = socket;
    socket.onmessage = (event) => {
      try {
        const msg = JSON.parse(event.data) as ProgressMessage;
        setMessages((prev) => [...prev, msg]);
      } catch {
        /* ignore malformed frames */
      }
    };

    // Give the socket a brief moment to connect (best-effort).
    await new Promise<void>((resolve) => {
      if (socket.readyState === WebSocket.OPEN) return resolve();
      socket.onopen = () => resolve();
      setTimeout(resolve, 600);
    });

    try {
      const result = await api.analyze(selected, analysisId);
      socket.close();
      navigate("/report", { state: { result } });
    } catch (err) {
      socket.close();
      setAnalysisError(
        err instanceof ApiError ? err.message : "Analysis failed. Try again.",
      );
    } finally {
      setRunning(false);
    }
  };

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-white">Run a cost analysis</h1>
        <p className="mt-1 text-sm text-slate-400">
          Pick an Azure resource group and let the AI hunt for savings.
        </p>
      </div>

      <div className="rounded-2xl border border-slate-800 bg-slate-900/50 p-6">
        <label className="mb-2 block text-sm font-medium text-slate-300">
          Resource group
        </label>

        {groupsError ? (
          <p className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-300">
            {groupsError}
          </p>
        ) : (
          <div className="flex flex-col gap-3 sm:flex-row">
            <select
              value={selected}
              disabled={loadingGroups || groups.length === 0 || running}
              onChange={(e) => setSelected(e.target.value)}
              className="w-full flex-1 rounded-lg border border-slate-700 bg-slate-950 px-3 py-2.5 text-sm text-white outline-none transition focus:border-brand-500 focus:ring-1 focus:ring-brand-500 disabled:opacity-60"
            >
              {loadingGroups && <option>Loading resource groups…</option>}
              {!loadingGroups && groups.length === 0 && (
                <option>No resource groups found</option>
              )}
              {groups.map((g) => (
                <option key={g.name} value={g.name}>
                  {g.name}
                  {g.location ? ` — ${g.location}` : ""}
                </option>
              ))}
            </select>

            <button
              onClick={runAnalysis}
              disabled={running || loadingGroups || !selected}
              className="rounded-lg bg-brand-600 px-5 py-2.5 text-sm font-semibold text-white transition hover:bg-brand-500 disabled:cursor-not-allowed disabled:opacity-60"
            >
              {running ? "Analyzing…" : "Run Analysis"}
            </button>
          </div>
        )}
      </div>

      <ProgressTracker
        messages={messages}
        running={running}
        error={analysisError}
      />
    </div>
  );
}

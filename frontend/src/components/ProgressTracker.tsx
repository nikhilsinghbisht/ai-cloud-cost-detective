import type { ProgressMessage } from "../types";

interface ProgressTrackerProps {
  messages: ProgressMessage[];
  running: boolean;
  error?: string | null;
}

function statusDot(message: ProgressMessage, isLast: boolean, running: boolean) {
  if (message.status === "error") return "bg-rose-500";
  if (message.status === "complete") return "bg-emerald-500";
  if (isLast && running) return "bg-brand-400 animate-pulse";
  return "bg-slate-500";
}

export default function ProgressTracker({
  messages,
  running,
  error,
}: ProgressTrackerProps) {
  if (messages.length === 0 && !running && !error) {
    return null;
  }

  return (
    <div className="rounded-2xl border border-slate-800 bg-slate-900/50 p-5">
      <div className="mb-4 flex items-center gap-2">
        <h3 className="text-sm font-semibold uppercase tracking-wide text-slate-400">
          Progress
        </h3>
        {running && (
          <span className="inline-flex h-2 w-2 animate-ping rounded-full bg-brand-400" />
        )}
      </div>

      <ol className="space-y-3">
        {messages.map((msg, idx) => {
          const isLast = idx === messages.length - 1;
          return (
            <li key={`${msg.timestamp}-${idx}`} className="flex items-start gap-3">
              <span
                className={`mt-1.5 h-2.5 w-2.5 flex-shrink-0 rounded-full ${statusDot(
                  msg,
                  isLast,
                  running,
                )}`}
              />
              <div className="flex-1">
                <p
                  className={`text-sm ${
                    msg.status === "error"
                      ? "text-rose-300"
                      : msg.status === "complete"
                        ? "text-emerald-300"
                        : "text-slate-200"
                  }`}
                >
                  {msg.message}
                </p>
              </div>
            </li>
          );
        })}
      </ol>

      {error && (
        <p className="mt-4 rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-sm text-rose-300">
          {error}
        </p>
      )}
    </div>
  );
}

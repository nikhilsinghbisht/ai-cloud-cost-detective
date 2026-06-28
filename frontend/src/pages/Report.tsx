import { useState } from "react";
import { Link, useLocation } from "react-router-dom";
import type {
  AdvisorRecommendation,
  Analysis,
  AnalyzeResponse,
  HistoryItem,
  Issue,
  Severity,
} from "../types";

interface ReportState {
  result?: AnalyzeResponse;
  history?: HistoryItem;
}

const severityStyles: Record<Severity, string> = {
  high: "bg-rose-500/15 text-rose-300 border-rose-500/40",
  medium: "bg-amber-500/15 text-amber-300 border-amber-500/40",
  low: "bg-emerald-500/15 text-emerald-300 border-emerald-500/40",
};

function SeverityBadge({ severity }: { severity: Severity }) {
  const style = severityStyles[severity] ?? severityStyles.low;
  return (
    <span
      className={`inline-flex items-center rounded-full border px-2.5 py-0.5 text-xs font-semibold uppercase tracking-wide ${style}`}
    >
      {severity}
    </span>
  );
}

function CopyButton({ text }: { text: string }) {
  const [copied, setCopied] = useState(false);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(true);
      setTimeout(() => setCopied(false), 1500);
    } catch {
      /* clipboard may be unavailable */
    }
  };
  return (
    <button
      onClick={copy}
      className="rounded-md border border-slate-700 px-2 py-1 text-xs font-medium text-slate-300 transition hover:border-slate-500 hover:text-white"
    >
      {copied ? "Copied" : "Copy"}
    </button>
  );
}

function CodeBlock({ command }: { command: string }) {
  return (
    <div className="flex items-center justify-between gap-3 rounded-lg border border-slate-800 bg-slate-950 px-3 py-2">
      <code className="overflow-x-auto whitespace-pre text-xs text-emerald-300">
        {command}
      </code>
      <CopyButton text={command} />
    </div>
  );
}

function usd(value: number): string {
  return value.toLocaleString("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 0,
  });
}

function IssueCard({ issue }: { issue: Issue }) {
  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/50 p-5">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <SeverityBadge severity={issue.severity} />
          <span className="text-xs uppercase tracking-wide text-slate-500">
            {issue.category}
          </span>
          {issue.action && issue.action !== "none" && (
            <span className="inline-flex items-center rounded-full border border-sky-500/40 bg-sky-500/10 px-2 py-0.5 text-xs font-medium text-sky-300">
              {issue.action}
              {issue.recommended_sku ? ` → ${issue.recommended_sku}` : ""}
            </span>
          )}
        </div>
        {issue.estimated_monthly_savings_usd > 0 ? (
          <span className="text-sm font-semibold text-emerald-400">
            {usd(issue.estimated_monthly_savings_usd)}/mo
          </span>
        ) : (
          ["delete", "resize", "downgrade", "deallocate"].includes(
            issue.action ?? "",
          ) && (
            <span
              className="text-xs text-slate-500"
              title="The action saves money, but the exact amount depends on actual usage (e.g. stored GB, traffic) which isn't available from resource metadata."
            >
              savings depends on usage
            </span>
          )
        )}
      </div>

      <div className="mb-2 text-sm font-medium text-slate-200">
        {issue.resource_name}
      </div>

      <p className="text-sm text-slate-300">{issue.description}</p>

      {issue.recommendation && (
        <p className="mt-2 text-sm text-slate-400">
          <span className="font-medium text-slate-300">Recommendation: </span>
          {issue.recommendation}
        </p>
      )}

      {issue.fix_command && (
        <div className="mt-3">
          <CodeBlock command={issue.fix_command} />
        </div>
      )}
    </div>
  );
}

function AdvisorCard({ rec }: { rec: AdvisorRecommendation }) {
  return (
    <div className="rounded-xl border border-indigo-500/30 bg-indigo-500/5 p-5">
      <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2">
          <span className="inline-flex items-center rounded-full border border-indigo-500/40 bg-indigo-500/10 px-2 py-0.5 text-xs font-medium text-indigo-300">
            Azure Advisor
          </span>
          {rec.impact && (
            <span className="text-xs uppercase tracking-wide text-slate-500">
              {rec.impact} impact
            </span>
          )}
        </div>
        {typeof rec.savings_usd === "number" && rec.savings_usd > 0 && (
          <span className="text-sm font-semibold text-emerald-400">
            {usd(rec.savings_usd)}/mo
          </span>
        )}
      </div>

      <div className="mb-2 text-sm font-medium text-slate-200">
        {rec.resource_name}
      </div>

      {rec.problem && <p className="text-sm text-slate-300">{rec.problem}</p>}
      {rec.solution && (
        <p className="mt-2 text-sm text-slate-400">
          <span className="font-medium text-slate-300">Solution: </span>
          {rec.solution}
          {rec.recommended_sku ? ` (→ ${rec.recommended_sku})` : ""}
        </p>
      )}
    </div>
  );
}

function ReportBody({
  analysis,
  resourceGroup,
  resourceCount,
}: {
  analysis: Analysis;
  resourceGroup: string;
  resourceCount: number | null;
}) {
  const severityCounts = analysis.issues.reduce(
    (acc, i) => {
      acc[i.severity] = (acc[i.severity] ?? 0) + 1;
      return acc;
    },
    {} as Record<string, number>,
  );

  return (
    <div className="space-y-8">
      <div className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <p className="text-sm text-slate-400">Analysis report</p>
          <h1 className="text-2xl font-bold text-white">{resourceGroup}</h1>
        </div>
        <Link
          to="/"
          className="rounded-lg border border-slate-700 px-4 py-2 text-sm font-medium text-slate-300 transition hover:border-slate-500 hover:text-white"
        >
          New analysis
        </Link>
      </div>

      <div className="grid grid-cols-2 gap-4 sm:grid-cols-3 lg:grid-cols-5">
        <StatCard
          label="Actual monthly cost"
          value={
            analysis.real_monthly_cost_usd
              ? usd(analysis.real_monthly_cost_usd)
              : "—"
          }
          accent="text-sky-400"
          hint="Azure retail prices"
        />
        <StatCard
          label="Est. monthly savings"
          value={usd(analysis.estimated_monthly_savings_usd)}
          accent="text-emerald-400"
        />
        <StatCard label="Issues found" value={String(analysis.issues.length)} />
        <StatCard
          label="Resources scanned"
          value={resourceCount !== null ? String(resourceCount) : "—"}
        />
        <StatCard
          label="High severity"
          value={String(severityCounts.high ?? 0)}
          accent="text-rose-400"
        />
      </div>

      <section className="rounded-2xl border border-slate-800 bg-slate-900/50 p-6">
        <h2 className="mb-2 text-sm font-semibold uppercase tracking-wide text-slate-400">
          Summary
        </h2>
        <p className="text-sm leading-relaxed text-slate-200">
          {analysis.summary}
        </p>
      </section>

      <section className="space-y-3">
        <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-400">
          Issues ({analysis.issues.length})
        </h2>
        {analysis.issues.length === 0 ? (
          <p className="rounded-xl border border-slate-800 bg-slate-900/50 p-5 text-sm text-slate-400">
            No cost issues were identified. Nice and lean!
          </p>
        ) : (
          analysis.issues.map((issue, idx) => (
            <IssueCard key={idx} issue={issue} />
          ))
        )}
      </section>

      {analysis.advisor_recommendations &&
        analysis.advisor_recommendations.length > 0 && (
          <section className="space-y-3">
            <h2 className="text-sm font-semibold uppercase tracking-wide text-slate-400">
              Azure Advisor ({analysis.advisor_recommendations.length})
            </h2>
            <p className="text-xs text-slate-500">
              Microsoft's own cost recommendations for this resource group.
            </p>
            {analysis.advisor_recommendations.map((rec, idx) => (
              <AdvisorCard key={idx} rec={rec} />
            ))}
          </section>
        )}
    </div>
  );
}

function StatCard({
  label,
  value,
  accent = "text-white",
  hint,
}: {
  label: string;
  value: string;
  accent?: string;
  hint?: string;
}) {
  return (
    <div className="rounded-xl border border-slate-800 bg-slate-900/50 p-4">
      <p className="text-xs uppercase tracking-wide text-slate-500">{label}</p>
      <p className={`mt-1 text-xl font-bold ${accent}`}>{value}</p>
      {hint && <p className="mt-0.5 text-[10px] text-slate-600">{hint}</p>}
    </div>
  );
}

export default function Report() {
  const location = useLocation();
  const state = (location.state ?? {}) as ReportState;

  const analysis: Analysis | null =
    state.result?.analysis ?? state.history?.analysis_result ?? null;
  const resourceGroup =
    state.result?.resource_group ?? state.history?.resource_group ?? "";
  const resourceCount =
    state.result?.resource_count ??
    state.history?.resources_scanned ??
    null;

  if (!analysis) {
    return (
      <div className="rounded-2xl border border-slate-800 bg-slate-900/50 p-8 text-center">
        <p className="text-slate-300">No report to display.</p>
        <Link
          to="/"
          className="mt-4 inline-block rounded-lg bg-brand-600 px-4 py-2 text-sm font-semibold text-white transition hover:bg-brand-500"
        >
          Go to dashboard
        </Link>
      </div>
    );
  }

  return (
    <ReportBody
      analysis={analysis}
      resourceGroup={resourceGroup}
      resourceCount={resourceCount}
    />
  );
}

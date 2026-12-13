import { useEffect, useState } from "react";
import { api, type AnalystReport, type Gap, type GapKind } from "../api";

const ORDER: GapKind[] = ["contradiction", "outdated", "incomplete", "undocumented"];
const TITLE: Record<GapKind, string> = {
  contradiction: "Docs contradict the code",
  outdated: "Docs describe what the code no longer does",
  incomplete: "Needs your input",
  undocumented: "Not in any document, now in the use cases",
};

/** The latest analysis of a task, or null while loading / when there is none. */
export function useAnalysis(taskId: string | null, refresh: unknown = null): AnalystReport | null {
  const [report, setReport] = useState<AnalystReport | null>(null);
  useEffect(() => {
    setReport(null);
    if (!taskId) return;
    api.get<AnalystReport>(`/tasks/${taskId}/artifact/analyst`).then(setReport).catch(() => setReport(null));
  }, [taskId, refresh]);
  return report;
}

export function Gaps({ report, onUseCase, compact = false }: {
  report: AnalystReport;
  onUseCase?: (id: string) => void;
  compact?: boolean;
}) {
  const gaps = report.gaps ?? [];
  const docs = report.docs_read ?? [];
  if (gaps.length === 0) {
    return (
      <p className="gaps-none">
        {docs.length > 0 ? `No gaps between the code and ${docs.length} document${docs.length === 1 ? "" : "s"}.` : "No documentation gaps reported."}
      </p>
    );
  }
  return (
    <div className={`gaps ${compact ? "is-compact" : ""}`}>
      {ORDER.map((kind) => {
        const group = gaps.filter((g) => g.kind === kind);
        if (group.length === 0) return null;
        return (
          <section key={kind} className={`gap-group gap-${kind}`}>
            <h3>{TITLE[kind]} <span className="gap-count">{group.length}</span></h3>
            <ul>
              {group.map((g: Gap, i) => (
                <li key={i}>
                  <code className="gap-where">{g.where}</code>
                  {g.uc_ref && (onUseCase
                    ? <button type="button" className="gap-uc" onClick={() => onUseCase(g.uc_ref!)}>{g.uc_ref}</button>
                    : <code className="gap-uc">{g.uc_ref}</code>)}
                  <p>{g.detail}</p>
                  {g.suggestion && <p className="muted">{g.suggestion}</p>}
                </li>
              ))}
            </ul>
          </section>
        );
      })}
      {docs.length > 0 && !compact && (
        <details className="gap-docs">
          <summary>Compared with {docs.length} document{docs.length === 1 ? "" : "s"}</summary>
          <ul>{docs.map((d) => <li key={d}><code>{d}</code></li>)}</ul>
        </details>
      )}
    </div>
  );
}

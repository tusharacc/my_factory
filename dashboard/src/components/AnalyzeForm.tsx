import { useState, type FormEvent } from "react";
import { api, type TaskSummary } from "../api";
import { navigate } from "../router";

/** Start a requirements analysis, optionally limited to one area of a large app. */
export function AnalyzeForm({ project, label, onCancel }: { project: string; label: string; onCancel?: () => void }) {
  const [focus, setFocus] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      const t = await api.post<TaskSummary>(`/projects/${project}/analyze`, { focus: focus.trim() || null });
      navigate(`/tasks/${t.id}`);
    } catch (err) {
      setError((err as Error).message);
      setBusy(false);
    }
  };
  return (
    <form className="analyze-form" onSubmit={submit}>
      <label>
        <span className="field-label">Area to cover (optional, for large apps)</span>
        <input value={focus} onChange={(e) => setFocus(e.target.value)} placeholder="e.g. billing and refunds" autoFocus />
      </label>
      <button className="button is-primary" disabled={busy}>{busy ? "Starting…" : label}</button>
      {onCancel && <button type="button" className="button is-quiet" onClick={onCancel}>Cancel</button>}
      <p className="analyze-note">Reads the code and the existing documents, updates the use cases and diagrams, and lists the gaps. Nothing is saved until you approve.</p>
      {error && <p className="form-error" role="alert">{error}</p>}
    </form>
  );
}

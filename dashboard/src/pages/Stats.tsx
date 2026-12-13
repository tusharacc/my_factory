import { useCallback, useEffect, useState } from "react";
import { api, type Stats, type UsageHistory } from "../api";
import { useLive } from "../live";

// Fixed categorical order (validated: dataviz palette slots 1-4). A backend keeps its color
// whatever the window or the data; unknown backends fall back to the last slot's neighbour.
const BACKENDS = ["claude", "codex", "gemini", "local"] as const;
const SERIES: Record<string, string> = {
  claude: "#257de0",
  codex: "#f47230",
  gemini: "#00b894",
  local: "#f2a600",
};
const WINDOWS = [7, 30, 90];

function seconds(s: number | null | undefined): string {
  if (s == null) return "–";
  if (s < 60) return `${s.toFixed(0)} s`;
  return `${(s / 60).toFixed(1)} min`;
}

function shortDay(iso: string): string {
  return new Date(`${iso}T00:00:00`).toLocaleDateString(undefined, { month: "short", day: "numeric" });
}

function niceMax(n: number): number {
  if (n <= 4) return 4;
  const step = 10 ** Math.floor(Math.log10(n));
  return Math.ceil(n / step) * step;
}

// A bar segment with a 4px rounded top (only the top of a stack is rounded).
function topRounded(x: number, y: number, w: number, h: number, r: number): string {
  const rr = Math.min(r, h, w / 2);
  return `M${x},${y + h}V${y + rr}Q${x},${y} ${x + rr},${y}H${x + w - rr}Q${x + w},${y} ${x + w},${y + rr}V${y + h}Z`;
}

// The chart is drawn at its real pixel width, so text and marks keep their size. A callback
// ref re-measures whenever the plot element appears (e.g. after "Show as table" is unticked).
function useWidth(): [(el: HTMLDivElement | null) => void, number] {
  const [el, setEl] = useState<HTMLDivElement | null>(null);
  const [width, setWidth] = useState(720);
  useEffect(() => {
    if (!el) return;
    const ro = new ResizeObserver(([entry]) => setWidth(Math.max(320, entry.contentRect.width)));
    ro.observe(el);
    return () => ro.disconnect();
  }, [el]);
  return [setEl, width];
}

function CallsChart({ data }: { data: UsageHistory }) {
  const [hover, setHover] = useState<number | null>(null);
  const [plotRef, W] = useWidth();
  const [asTable, setAsTable] = useState(false);
  const days = data.days;
  const present = BACKENDS.filter((b) => days.some((d) => (d.calls[b] ?? 0) > 0));
  const totals = days.map((d) => Object.values(d.calls).reduce((a, b) => a + b, 0));
  const max = niceMax(Math.max(0, ...totals));
  const H = 200, left = 32, bottom = 22, top = 8;
  const plotH = H - top - bottom;
  const slot = (W - left) / days.length;
  const barW = Math.max(2, Math.min(28, slot * 0.6));
  const y = (v: number) => top + plotH - (v / max) * plotH;
  const ticks = [0, max / 2, max];
  const labelAt = new Set([0, Math.floor((days.length - 1) / 2), days.length - 1]);

  if (totals.every((t) => t === 0)) {
    return <p className="empty">No agent calls in this window.</p>;
  }
  return (
    <figure className="chart">
      <div className="chart-head">
        <ul className="legend" aria-label="Backends">
          {present.map((b) => (
            <li key={b}>
              <span className="legend-swatch" style={{ background: SERIES[b] }} aria-hidden="true" />
              {b}
            </li>
          ))}
        </ul>
        <label className="toggle">
          <input type="checkbox" checked={asTable} onChange={(e) => setAsTable(e.target.checked)} />
          Show as table
        </label>
      </div>
      {asTable ? (
        <table className="table stats-table">
          <thead>
            <tr>
              <th>Day</th>
              {present.map((b) => <th key={b} className="num">{b}</th>)}
              <th className="num">Total</th>
            </tr>
          </thead>
          <tbody>
            {days.map((d, i) => (
              <tr key={d.day}>
                <td>{shortDay(d.day)}</td>
                {present.map((b) => <td key={b} className="num">{d.calls[b] ?? 0}</td>)}
                <td className="num">{totals[i]}</td>
              </tr>
            ))}
          </tbody>
        </table>
      ) : (
        <div className="chart-plot" ref={plotRef} onMouseLeave={() => setHover(null)}>
          <svg width={W} height={H} viewBox={`0 0 ${W} ${H}`} role="img" aria-label="Agent calls per day, stacked by backend">
            {ticks.map((t) => (
              <g key={t}>
                <line x1={left} x2={W} y1={y(t)} y2={y(t)} className="chart-grid" />
                <text x={left - 6} y={y(t) + 4} className="chart-tick" textAnchor="end">{t}</text>
              </g>
            ))}
            {days.map((d, i) => {
              const x = left + i * slot + (slot - barW) / 2;
              let acc = 0;
              const segs = present.filter((b) => (d.calls[b] ?? 0) > 0);
              return (
                <g key={d.day} className={hover !== null && hover !== i ? "is-dim" : ""}>
                  {segs.map((b, k) => {
                    const v = d.calls[b] ?? 0;
                    const y0 = y(acc + v);
                    const h = y(acc) - y0;
                    acc += v;
                    // a 2px surface gap separates a segment from the one below it
                    const hh = Math.max(1, h - (k > 0 ? 2 : 0));
                    return k === segs.length - 1 ? (
                      <path key={b} d={topRounded(x, y0, barW, hh, 4)} fill={SERIES[b]} />
                    ) : (
                      <rect key={b} x={x} y={y0} width={barW} height={hh} fill={SERIES[b]} />
                    );
                  })}
                  {labelAt.has(i) && (
                    <text
                      x={i === 0 ? left + i * slot : i === days.length - 1 ? W : x + barW / 2}
                      y={H - 6}
                      className="chart-tick"
                      textAnchor={i === 0 ? "start" : i === days.length - 1 ? "end" : "middle"}
                    >
                      {shortDay(d.day)}
                    </text>
                  )}
                  <rect
                    x={left + i * slot}
                    y={top}
                    width={slot}
                    height={plotH}
                    fill="transparent"
                    onMouseEnter={() => setHover(i)}
                  />
                </g>
              );
            })}
          </svg>
          {hover !== null && (
            <div
              className="chart-tip"
              role="status"
              style={{
                left: Math.min(Math.max(left + (hover + 0.5) * slot, 70), W - 70),
              }}
            >
              <strong>{shortDay(days[hover].day)}</strong>
              {present.map((b) => (
                <div key={b} className="chart-tip-row">
                  <span className="legend-swatch" style={{ background: SERIES[b] }} aria-hidden="true" />
                  <span>{b}</span>
                  <span className="num">{days[hover].calls[b] ?? 0}</span>
                </div>
              ))}
              <div className="chart-tip-row is-total">
                <span />
                <span>Total</span>
                <span className="num">{totals[hover]}</span>
              </div>
            </div>
          )}
        </div>
      )}
    </figure>
  );
}

export function StatsPage() {
  const [days, setDays] = useState(30);
  const [data, setData] = useState<UsageHistory | null>(null);
  const [today, setToday] = useState<Stats | null>(null);
  const [error, setError] = useState("");
  const load = useCallback(() => {
    Promise.all([api.get<UsageHistory>(`/stats/history?days=${days}`), api.get<Stats>("/stats")])
      .then(([h, s]) => {
        setData(h);
        setToday(s);
        setError("");
      })
      .catch((e: Error) => setError(e.message));
  }, [days]);
  useEffect(load, [load]);
  useLive(load, (e) => e.type === "task.done" || e.type === "task.failed" || e.type.startsWith("stage."));

  const calls = data?.backends.reduce((a, b) => a + b.calls, 0) ?? 0;
  const failed = data?.backends.reduce((a, b) => a + b.failed, 0) ?? 0;
  const fallback = data?.backends.reduce((a, b) => a + b.fallback, 0) ?? 0;
  const byName = new Map(data?.backends.map((b) => [b.name, b]) ?? []);

  return (
    <div className="stats-page">
      <header className="page-head">
        <h1>Stats</h1>
        <div className="segmented" role="group" aria-label="Window">
          {WINDOWS.map((w) => (
            <button key={w} type="button" className={w === days ? "is-active" : ""} aria-pressed={w === days} onClick={() => setDays(w)}>
              {w} days
            </button>
          ))}
        </div>
      </header>
      {error && <p className="form-error" role="alert">{error}</p>}
      {data && (
        <>
          <section className="tiles" aria-label="Totals">
            <div className="tile"><span className="tile-value">{calls}</span><span className="tile-label">agent calls</span></div>
            <div className="tile"><span className="tile-value">{failed}</span><span className="tile-label">failed calls</span></div>
            <div className="tile"><span className="tile-value">{fallback}</span><span className="tile-label">fallback calls</span></div>
            <div className="tile"><span className="tile-value">{data.tasks.total}</span><span className="tile-label">tasks created</span></div>
          </section>

          <section className="stats-section">
            <h2>Agent calls per day</h2>
            <CallsChart data={data} />
          </section>

          <section className="stats-section">
            <h2>Backends</h2>
            <table className="table stats-table">
              <thead>
                <tr>
                  <th>Backend</th>
                  <th className="num">Today / daily cap</th>
                  <th className="num">Calls</th>
                  <th className="num">Failed</th>
                  <th className="num">As fallback</th>
                  <th className="num">Avg time</th>
                </tr>
              </thead>
              <tbody>
                {(today?.backends ?? []).map((b) => {
                  const h = byName.get(b.name);
                  return (
                    <tr key={b.name}>
                      <td>
                        <span className="legend-swatch" style={{ background: SERIES[b.name] ?? "var(--retired)" }} aria-hidden="true" />
                        {b.name}
                        {b.model && <span className="muted"> · {b.model}</span>}
                      </td>
                      <td className="num">{b.used} / {b.cap}</td>
                      <td className="num">{h?.calls ?? 0}</td>
                      <td className="num">{h?.failed ?? 0}</td>
                      <td className="num">{h?.fallback ?? 0}</td>
                      <td className="num">{seconds(h?.avg_seconds)}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </section>

          <section className="stats-section">
            <h2>Stages</h2>
            {data.stages.length === 0 ? (
              <p className="empty">No stages ran in this window.</p>
            ) : (
              <table className="table stats-table">
                <thead>
                  <tr>
                    <th>Stage</th>
                    <th className="num">Runs</th>
                    <th className="num">Succeeded</th>
                    <th className="num">Failed</th>
                    <th className="num">Avg time (succeeded)</th>
                  </tr>
                </thead>
                <tbody>
                  {data.stages.map((s) => (
                    <tr key={s.stage}>
                      <td>{s.stage}</td>
                      <td className="num">{s.runs}</td>
                      <td className="num">{s.succeeded}</td>
                      <td className="num">{s.failed}</td>
                      <td className="num">{seconds(s.avg_seconds)}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            )}
          </section>
          <p className="muted">
            {data.since} → {data.until}. Tasks by size:{" "}
            {Object.entries(data.tasks.by_size).map(([k, v]) => `${k} ${v}`).join(", ") || "none"}.
          </p>
        </>
      )}
    </div>
  );
}

import React, { useEffect, useMemo, useState } from "react";

const RECOMMENDATIONS = ["strong_match", "match", "possible_match", "weak_match", "reject", "reject_by_location"];
const DEFAULT_FILTER = ["match", "possible_match", "strong_match"];

const PAGE_LIMIT = 200; // API maximum
const STATS_POLL_MS = 30000;

const HOUR = 3600 * 1000;
const startOfToday = () => { const d = new Date(); d.setHours(0, 0, 0, 0); return d; };

// Each range returns [from, to) in the browser's local time; `to` is null for "until now".
const DATE_RANGES = {
  all: { label: "All dates", range: () => [null, null] },
  today: { label: "Today", range: () => [startOfToday(), null] },
  yesterday: {
    label: "Yesterday",
    range: () => { const t = startOfToday(); return [new Date(t.getTime() - 24 * HOUR), t]; },
  },
  "1h": { label: "1h ago", range: () => [new Date(Date.now() - HOUR), null] },
  "2h": { label: "2h ago", range: () => [new Date(Date.now() - 2 * HOUR), null] },
  "4h": { label: "4h ago", range: () => [new Date(Date.now() - 4 * HOUR), null] },
  "8h": { label: "8h ago", range: () => [new Date(Date.now() - 8 * HOUR), null] },
};
const DEFAULT_DATE_RANGE = "4h";

const REVIEWED_FILTERS = { all: "All", unreviewed: "Not reviewed", reviewed: "Reviewed" };
const DEFAULT_REVIEWED_FILTER = "unreviewed";

const escapeRegExp = (s) => s.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");

function Hl({ text, q }) {
  if (text === null || text === undefined || text === "") return text ?? null;
  const str = String(text);
  if (!q) return str;
  const parts = str.split(new RegExp(`(${escapeRegExp(q)})`, "gi"));
  return parts.map((p, i) => (i % 2 === 1 ? <mark key={i}>{p}</mark> : p));
}

// All text shown for a vacancy; used for searching.
function searchableText(v) {
  return [
    v.title, v.company, v.location, v.remote_type, v.seniority, v.recommendation, v.model_name,
    v.summary, v.description,
    ...(v.strengths || []),
    ...(v.weaknesses || []),
    ...(v.missing_skills || []).flatMap((m) => [m.skill, m.requirement_type, m.comment]),
    ...(v.findings || []).flatMap((f) => [f.requirement, f.finding_type, f.candidate_evidence]),
  ].filter(Boolean).join("\n").toLowerCase();
}

// Compact duration: 850 ms -> "0.9s", 95 s -> "1m 35s", 2 h 5 m -> "2h 5m".
function formatDuration(ms) {
  if (ms === null || ms === undefined || !Number.isFinite(ms)) return "n/a";
  const s = Math.round(ms / 1000);
  if (s < 10) return `${(ms / 1000).toFixed(1)}s`;
  if (s < 60) return `${s}s`;
  const m = Math.floor(s / 60);
  if (m < 60) return `${m}m ${s % 60}s`;
  const h = Math.floor(m / 60);
  return h < 48 ? `${h}h ${m % 60}m` : `${Math.floor(h / 24)}d ${h % 24}h`;
}

const timeAgo = (iso) => (iso ? `${formatDuration(Date.now() - new Date(iso).getTime())} ago` : "never");

function Stat({ label, value, hint }) {
  return (
    <div className="stat" title={hint}>
      <div className="stat-value">{value}</div>
      <div className="stat-label">{label}</div>
    </div>
  );
}

function Stats({ stats, shown, loaded }) {
  if (!stats) return null;
  const perHour = stats.evaluations_last_hour;
  const avg = stats.avg_processing_ms_last_hour ?? stats.avg_processing_ms;
  // Estimate the backlog from the observed per-evaluation time (sequential processing); fall back to hourly throughput.
  const etaMs = stats.vacancies_pending === 0 ? 0
    : avg ? stats.vacancies_pending * avg
    : perHour ? (stats.vacancies_pending / perHour) * HOUR : null;
  const coverage = stats.vacancies_with_description
    ? Math.round((stats.vacancies_evaluated / stats.vacancies_with_description) * 100) : 0;
  return (
    <section className="stats">
      <Stat label="Vacancies found" value={stats.vacancies_total} hint="All vacancies collected in the database" />
      <Stat label="Processed by AI" value={`${stats.vacancies_evaluated} (${coverage}%)`} hint="Vacancies with a completed AI evaluation, share of those with a description" />
      <Stat label="Waiting for AI" value={stats.vacancies_pending} hint="Active vacancies with a description and no evaluation yet" />
      <Stat label="Found 1h / 24h" value={`${stats.found_last_hour} / ${stats.found_last_24h}`} hint="New vacancies collected" />
      <Stat label="Evaluated 1h / 24h" value={`${stats.evaluations_last_hour} / ${stats.evaluations_last_24h}`} hint="Completed AI evaluations" />
      <Stat label="Avg AI time" value={formatDuration(avg)} hint="Average processing time per vacancy (last hour, or all-time when idle)" />
      <Stat label="Speed" value={`${perHour}/h`} hint="Evaluations completed in the last hour" />
      <Stat label="Backlog ETA" value={etaMs === null ? "n/a" : etaMs === 0 ? "done" : `~${formatDuration(etaMs)}`} hint="Estimated time to process the waiting vacancies" />
      <Stat label="Last evaluated" value={timeAgo(stats.last_evaluated_at)} hint="Time since the latest completed evaluation" />
      <Stat label="Shown in list" value={`${shown} / ${loaded}`} hint="Matching search / loaded with the current filters" />
    </section>
  );
}
function List({ title, items, q }) {
  if (!items?.length) return null;
  return (
    <>
      <h4>{title}</h4>
      <ul>{items.map((item, i) => <li key={i}><Hl text={item} q={q} /></li>)}</ul>
    </>
  );
}

function Vacancy({ v, onReviewedChange, q }) {
  return (
    <details className={`card${v.reviewed ? " reviewed" : ""}`} open={q ? true : undefined}>
      <summary>
        <input
          type="checkbox"
          title="Mark as reviewed"
          checked={!!v.reviewed}
          onClick={(e) => e.stopPropagation()}
          onChange={(e) => onReviewedChange(v, e.target.checked)}
        />{" "}
        <span className={`badge ${v.recommendation}`}>{v.recommendation}</span>
        <strong> {v.overall_score}</strong> — <Hl text={v.title} q={q} />
        {v.company && <> @ <Hl text={v.company} q={q} /></>}
      </summary>

      <p>
        {v.url ? <a href={v.url} target="_blank" rel="noreferrer">Open vacancy</a> : "No link"}
        {[v.location, v.remote_type, v.seniority].filter(Boolean).map((x, i) => <React.Fragment key={i}> · <Hl text={x} q={q} /></React.Fragment>)}
      </p>

      <h4>AI evaluation ({v.model_name}, {new Date(v.evaluated_at).toLocaleString()})</h4>
      <p>
        Overall {v.overall_score} · Technical {v.technical_score} · Experience {v.experience_score} ·
        Seniority {v.seniority_score} · Location {v.location_score}
      </p>
      {v.summary && <p><Hl text={v.summary} q={q} /></p>}
      <List title="Strengths" items={v.strengths} q={q} />
      <List title="Weaknesses" items={v.weaknesses} q={q} />

      {v.missing_skills?.length > 0 && (
        <>
          <h4>Missing skills</h4>
          <ul>
            {v.missing_skills.map((m, i) => (
              <li key={i}>
                <Hl text={m.skill} q={q} /> (<Hl text={m.requirement_type} q={q} />)
                {m.comment && <>: <Hl text={m.comment} q={q} /></>}
              </li>
            ))}
          </ul>
        </>
      )}

      {v.findings?.length > 0 && (
        <>
          <h4>Findings</h4>
          <table>
            <thead>
              <tr><th>Requirement</th><th>Type</th><th>Candidate evidence</th><th>Conf.</th></tr>
            </thead>
            <tbody>
              {v.findings.map((f, i) => (
                <tr key={i}>
                  <td><Hl text={f.requirement} q={q} /></td>
                  <td><Hl text={f.finding_type} q={q} /></td>
                  <td><Hl text={f.candidate_evidence} q={q} /></td>
                  <td>{f.confidence}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}

      <h4>Description</h4>
      <pre className="description">{v.description ? <Hl text={v.description} q={q} /> : "No description"}</pre>
    </details>
  );
}
export default function App() {
  const [filter, setFilter] = useState(DEFAULT_FILTER);
  const [dateRange, setDateRange] = useState(DEFAULT_DATE_RANGE);
  const [reviewedFilter, setReviewedFilter] = useState(DEFAULT_REVIEWED_FILTER);
  const [items, setItems] = useState([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [search, setSearch] = useState("");
  const [refreshKey, setRefreshKey] = useState(0);
  const [stats, setStats] = useState(null);

  useEffect(() => {
    const params = new URLSearchParams();
    filter.forEach((r) => params.append("recommendation", r));
    const [from, to] = DATE_RANGES[dateRange].range();
    if (from) params.set("evaluated_from", from.toISOString());
    if (to) params.set("evaluated_to", to.toISOString());
    if (reviewedFilter !== "all") params.set("reviewed", reviewedFilter === "reviewed");
    params.set("limit", String(PAGE_LIMIT));
    setLoading(true);
    const controller = new AbortController(); // drop responses of superseded requests
    fetch(`/api/v1/evaluated-vacancies?${params}`, { signal: controller.signal, cache: "no-store" })
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error(`HTTP ${res.status}`))))
      .then((data) => { setItems(data); setError(null); setLoading(false); })
      .catch((e) => {
        if (e.name === "AbortError") return;
        setError(`Failed to load: ${e.message}`);
        setLoading(false);
      });
    return () => controller.abort();
  }, [filter, dateRange, reviewedFilter, refreshKey]);

  useEffect(() => {
    const controller = new AbortController();
    const load = () =>
      fetch("/api/v1/evaluation-stats", { signal: controller.signal, cache: "no-store" })
        .then((res) => (res.ok ? res.json() : Promise.reject(new Error(`HTTP ${res.status}`))))
        .then(setStats)
        .catch(() => {}); // stats are informational; keep the last known values on failure
    load();
    const timer = setInterval(load, STATS_POLL_MS);
    return () => { controller.abort(); clearInterval(timer); };
  }, [refreshKey]);
  const q = search.trim().toLowerCase();
  const visible = useMemo(
    () => (q ? items.filter((v) => searchableText(v).includes(q)) : items),
    [items, q],
  );

  const toggle = (r) =>
    setFilter((cur) => (cur.includes(r) ? cur.filter((x) => x !== r) : [...cur, r]));

  const setReviewed = (v, reviewed) => {
    const apply = (value) =>
      setItems((cur) => cur.map((x) => (x.evaluation_id === v.evaluation_id ? { ...x, reviewed: value } : x)));
    apply(reviewed); // optimistic; rolled back if the server rejects the change
    fetch(`/api/v1/evaluations/${v.evaluation_id}/reviewed`, {
      method: "PATCH",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ reviewed }),
    })
      .then((res) => { if (!res.ok) throw new Error(`HTTP ${res.status}`); })
      .catch((e) => { apply(!reviewed); setError(`Failed to update reviewed flag: ${e.message}`); });
  };

  return (
    <main>
      <h1>Evaluated vacancies</h1>
      <Stats stats={stats} shown={visible.length} loaded={items.length} />
      <fieldset>
        <legend>Recommendation</legend>
        {RECOMMENDATIONS.map((r) => (
          <label key={r}>
            <input type="checkbox" checked={filter.includes(r)} onChange={() => toggle(r)} /> {r}
          </label>
        ))}
      </fieldset>
      <fieldset>
        <legend>Evaluated</legend>
        {Object.entries(DATE_RANGES).map(([key, { label }]) => (
          <label key={key}>
            <input type="radio" name="dateRange" checked={dateRange === key} onChange={() => setDateRange(key)} /> {label}
          </label>
        ))}
      </fieldset>
      <fieldset>
        <legend>Review status</legend>
        {Object.entries(REVIEWED_FILTERS).map(([key, label]) => (
          <label key={key}>
            <input type="radio" name="reviewedFilter" checked={reviewedFilter === key} onChange={() => setReviewedFilter(key)} /> {label}
          </label>
        ))}
      </fieldset>

      <div className="toolbar">
        <input
          type="search"
          className="search"
          placeholder="Search in title, description, evaluation…"
          value={search}
          onChange={(e) => setSearch(e.target.value)}
        />
        <button type="button" onClick={() => setRefreshKey((k) => k + 1)} disabled={loading}>
          {loading ? "Refreshing…" : "Refresh"}
        </button>
      </div>

      {loading && <p>Loading…</p>}
      {error && <p className="error">{error}</p>}
      {!loading && items.length >= PAGE_LIMIT && (
        <p className="error">
          Only the top {PAGE_LIMIT} vacancies by score are loaded; narrow the date range to see the rest.
        </p>
      )}
      {!loading && !error && (
        <p>{visible.length} vacancies{q && ` matching "${search.trim()}" (of ${items.length})`}</p>
      )}
      {visible.map((v) => <Vacancy key={v.evaluation_id} v={v} onReviewedChange={setReviewed} q={search.trim()} />)}
    </main>
  );
}

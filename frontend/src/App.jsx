import React, { useEffect, useState } from "react";

const RECOMMENDATIONS = ["strong_match", "match", "possible_match", "weak_match", "reject"];
const DEFAULT_FILTER = ["match", "possible_match", "strong_match"];

const HOUR = 3600 * 1000;
const startOfToday = () => { const d = new Date(); d.setHours(0, 0, 0, 0); return d; };

// Each range returns [from, to) in the browser's local time; `to` is null for "until now".
const DATE_RANGES = {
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

function List({ title, items }) {
  if (!items?.length) return null;
  return (
    <>
      <h4>{title}</h4>
      <ul>{items.map((item, i) => <li key={i}>{item}</li>)}</ul>
    </>
  );
}

function Vacancy({ v, onReviewedChange }) {
  return (
    <details className={`card${v.reviewed ? " reviewed" : ""}`}>
      <summary>
        <input
          type="checkbox"
          title="Mark as reviewed"
          checked={!!v.reviewed}
          onClick={(e) => e.stopPropagation()}
          onChange={(e) => onReviewedChange(v, e.target.checked)}
        />{" "}
        <span className={`badge ${v.recommendation}`}>{v.recommendation}</span>
        <strong> {v.overall_score}</strong> — {v.title}
        {v.company && <> @ {v.company}</>}
      </summary>

      <p>
        {v.url ? <a href={v.url} target="_blank" rel="noreferrer">Open vacancy</a> : "No link"}
        {[v.location, v.remote_type, v.seniority].filter(Boolean).map((x) => ` · ${x}`)}
      </p>

      <h4>AI evaluation ({v.model_name}, {new Date(v.evaluated_at).toLocaleString()})</h4>
      <p>
        Overall {v.overall_score} · Technical {v.technical_score} · Experience {v.experience_score} ·
        Seniority {v.seniority_score} · Location {v.location_score}
      </p>
      {v.summary && <p>{v.summary}</p>}
      <List title="Strengths" items={v.strengths} />
      <List title="Weaknesses" items={v.weaknesses} />

      {v.missing_skills?.length > 0 && (
        <>
          <h4>Missing skills</h4>
          <ul>
            {v.missing_skills.map((m, i) => (
              <li key={i}>{m.skill} ({m.requirement_type}){m.comment && `: ${m.comment}`}</li>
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
                  <td>{f.requirement}</td>
                  <td>{f.finding_type}</td>
                  <td>{f.candidate_evidence}</td>
                  <td>{f.confidence}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}

      <h4>Description</h4>
      <pre className="description">{v.description || "No description"}</pre>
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

  useEffect(() => {
    const params = new URLSearchParams();
    filter.forEach((r) => params.append("recommendation", r));
    const [from, to] = DATE_RANGES[dateRange].range();
    if (from) params.set("evaluated_from", from.toISOString());
    if (to) params.set("evaluated_to", to.toISOString());
    if (reviewedFilter !== "all") params.set("reviewed", reviewedFilter === "reviewed");
    setLoading(true);
    fetch(`/api/v1/evaluated-vacancies?${params}`)
      .then((res) => (res.ok ? res.json() : Promise.reject(new Error(`HTTP ${res.status}`))))
      .then((data) => { setItems(data); setError(null); })
      .catch((e) => setError(`Failed to load: ${e.message}`))
      .finally(() => setLoading(false));
  }, [filter, dateRange, reviewedFilter]);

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

      {loading && <p>Loading…</p>}
      {error && <p className="error">{error}</p>}
      {!loading && !error && <p>{items.length} vacancies</p>}
      {items.map((v) => <Vacancy key={v.evaluation_id} v={v} onReviewedChange={setReviewed} />)}
    </main>
  );
}

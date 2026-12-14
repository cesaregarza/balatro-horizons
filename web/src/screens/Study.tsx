import { useState } from "react";
import { studyPlan, studyPlans, type Study, type StudyListed, type StudyAttempt, type StudyCondition, type StudySlot, type StudySpend } from "../api/client";
import { usePolling } from "../usePolling";
import { money, when } from "./cloudFormat";
import { agentStyle } from "./benchmarkColor";
import { BenchmarkScores } from "./BenchmarkScores";
import "./study.css";

const REFRESH_MS = 10000;
const STATES = ["covered", "uncovered", "stopped", "incomplete", "unresolved", "open"];
const FAILURES: Record<string, string> = {
  STUDY_VIEW_MISSING: "This plan has no study view yet.",
  STUDY_VIEW_MALFORMED: "The study view on the server is malformed, so nothing is shown.",
  STUDY_VIEW_WRONG_VERSION: "The study view was written by another version, so nothing is shown.",
  STUDY_VIEW_WRONG_PLAN: "The study view names another plan, so nothing is shown.",
  CLOUD_LEDGER_UNREADABLE: "A cloud record could not be read, so no live status is shown.",
};
const usd = (value: number | null) => (value === null ? "—" : money(value));
const count = (value: number | null) => (value === null ? "—" : String(value));

const message = (caught: unknown) => (caught instanceof Error ? caught.message : String(caught));
const Failure = ({ code }: { code: string }) => <div role="alert" className="error"><p>{FAILURES[code] ?? "The study view could not be read."}</p><code>{code}</code></div>;

// The browser shows only the fields it names here; the server sends nothing else, and the
// page never works out a count itself. A failed read replaces the page: old data would read
// as current.
export function StudyTab() {
  const [plans, setPlans] = useState<StudyListed[] | null>(null);
  const [chosen, setChosen] = useState("");
  const [failure, setFailure] = useState("");
  usePolling(true, REFRESH_MS, studyPlans, (listed) => {
    setPlans(listed);
    setFailure("");
    if (!listed.some((row) => row.plan_id === chosen)) setChosen(listed[0]?.plan_id ?? "");
  }, (caught) => setFailure(message(caught)));
  const damaged = plans?.find((row) => row.plan_id === chosen)?.error ?? "";
  return <>
    <h1 className="study-title">Study &amp; scores</h1>
    {plans && plans.length > 1 && <label className="study-plan">Plan <select value={chosen} onChange={(event) => setChosen(event.target.value)}>{plans.map((row) => <option key={row.plan_id} value={row.plan_id}>{row.plan_id}</option>)}</select></label>}
    {plans || failure
      ? <PlanStudy key={failure || damaged || chosen} planId={chosen} listingError={failure || damaged} />
      : <p role="status">Loading scores…</p>}
  </>;
}

function PlanStudy({ planId, listingError }: { planId: string; listingError: string }) {
  const [study, setStudy] = useState<Study | null>(null);
  const [failure, setFailure] = useState("");
  usePolling(Boolean(planId && !listingError), REFRESH_MS, () => studyPlan(planId),
    (next) => { setStudy(next); setFailure(""); },
    (caught) => { setStudy(null); setFailure(message(caught)); });
  const error = listingError || failure;
  return <>
    <BenchmarkScores study={study} loadingStudy={Boolean(planId && !study && !error)} />
    {error ? <Failure code={error} /> : study ? <StudyView study={study} />
      : planId && <p role="status">Reading the study view…</p>}
  </>;
}

function StudyView({ study }: { study: Study }) {
  return <>
    <h2>Study reports</h2>
    <p className="muted">The official reporter's base count, as <code>bh results report</code> gives it. A replay is never promoted over the attempt it replays, and a signed-off supplement may differ.</p>
    <section className="panel" aria-label="Times">
      <p>Counts and states computed {when(study.computed_at)}, every {study.every_seconds} seconds.{study.stale && <b className="study-stale"> Stale: the view is {Math.round(study.age_seconds / 60)} minutes old.</b>}</p>
      <p className="muted">Live stage and spend read {when(study.live_read_at)}. Outcome, ante and rounds appear only after a game's import.</p>
      {study.unassignable_attempts > 0 && <p>{study.unassignable_attempts} attempt{study.unassignable_attempts === 1 ? "" : "s"} can't be placed in any slot.</p>}
    </section>
    {study.models.map((group) => {
      const label = `${group.model ?? "No model"} · ${group.reasoning_effort ?? "no"} reasoning`;
      return <section key={label} aria-label={`Model ${label}`} className="study-model"
        style={agentStyle({ model: group.model, effort: group.reasoning_effort })}>
        <h2>{label}</h2>
        <section className="panel" aria-label={`Spend for ${label}`}><h3>All its conditions</h3><SpendCharts spend={group.spend} /></section>
        {study.conditions.filter((condition) => group.conditions.includes(condition.name)).map((condition) => <Condition key={condition.name} condition={condition} slots={study.slots.filter((slot) => slot.condition === condition.name)} />)}
      </section>;
    })}
  </>;
}

function Condition({ condition, slots }: { condition: StudyCondition; slots: StudySlot[] }) {
  const range = condition.win_count_range;
  return <section className="panel" aria-label={`Condition ${condition.name}`}>
    <h3>{condition.name}</h3>
    <dl className="study-headline">
      <dt>Covered</dt><dd>{condition.covered} of {condition.planned}</dd>
      <dt>Wins</dt><dd>{condition.wins}</dd>
      <dt>Win range</dt><dd>{range.low}–{range.high} of {range.planned}</dd>
      <dt>Measured attempt spend (includes surplus; excludes unmeasured)</dt><dd>{usd(condition.measured_attempt_cost_usd)} · {condition.spend.priced} of {condition.spend.attempts} attempts priced</dd>
      <dt>Caps</dt><dd>{usd(condition.max_episode_cost_usd)} a game · {usd(condition.max_batch_cost_usd)} a batch</dd>
    </dl>
    <ul className="study-states">{STATES.map((state) => <li key={state} className={`slot-${state}`}>{state} {condition.slots[state] ?? 0}</li>)}</ul>
    <div className="study-grid" role="list" aria-label={`Slots for ${condition.name}`}>{slots.map((slot) => <Slot key={`${slot.label}-${slot.replicate}`} slot={slot} />)}</div>
    <SpendCharts spend={condition.spend} />
    <div className="study-histograms"><Bars title="Ante reached" rows={Object.entries(condition.ante_reached)} /><Bars title="Rounds reached" rows={Object.entries(condition.rounds_reached)} /></div>
  </section>;
}

// Every figure here is the report's own; the page only scales the bars.
function SpendCharts({ spend }: { spend: StudySpend }) {
  const priced = (rows: [string, number | null][]) => rows.filter((row): row is [string, number] => row[1] !== null);
  return <div className="study-histograms">
    <Bars title={`Spend per priced attempt, ${spend.priced} of ${spend.attempts} attempts priced`} format={money} rows={priced([["Min", spend.min_usd], ["Median", spend.median_usd], ["Mean", spend.mean_usd], ["Max", spend.max_usd]])}
      note={spend.stdev_usd === null ? undefined : `Spread (standard deviation) ${money(spend.stdev_usd)}`} />
    <Bars title="Model and infrastructure spend, priced attempts" format={money} rows={priced([["Model", spend.model_usd], ["Infrastructure", spend.infrastructure_usd]])}
      note={spend.model_usd_per_action === null ? "No priced attempt recorded its actions." : `Model spend per committed action ${money(spend.model_usd_per_action)}, over ${spend.actions} actions`} />
  </div>;
}

function Slot({ slot }: { slot: StudySlot }) {
  return <details className={`study-slot slot-${slot.state}`} role="listitem">
    <summary>{slot.label}{slot.replicate > 1 ? ` · ${slot.replicate}` : ""} <small>{slot.deck ?? ""}</small> <span>{slot.state}</span></summary>
    {slot.attempts.length === 0 ? <p>No attempt yet.</p> : <ol>{slot.attempts.map((item) => <Attempt key={item.attempt} item={item} />)}</ol>}
  </details>;
}

function Attempt({ item }: { item: StudyAttempt }) {
  const live = item.live;
  return <li>
    <b>{item.category}</b>{item.closed && " · closed the slot"}{item.surplus && " · surplus"}
    <br />Ante {count(item.ante)} · rounds {count(item.rounds)} · cost {usd(item.cost_usd)} ({item.cost_status})
    <br />{!live.available ? "Live status unavailable." : <>Live: {live.run_state}{live.worker && ` · ${live.worker.stage} (${live.worker.state}), ${live.worker.actions} actions`} · model {usd(live.model_spend_usd)} of {usd(live.model_cap_usd)} · infrastructure {usd(live.infrastructure_usd)}</>}
  </li>;
}

function Bars({ title, rows, format = String, note }: { title: string; rows: [string, number][]; format?: (value: number) => string; note?: string }) {
  const top = Math.max(...rows.map(([, value]) => value), 0) || 1;
  return <figure className="study-histogram"><figcaption>{title}</figcaption>
    {rows.length === 0 ? <p className="muted">None yet.</p> : rows.map(([key, value]) => <div key={key} className="bar-row"><span>{key}</span><span className="bar" style={{ width: `${(value / top) * 100}%` }} /><span>{format(value)}</span></div>)}
    {note && <p className="muted">{note}</p>}
  </figure>;
}

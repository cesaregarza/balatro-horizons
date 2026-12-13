import { useState } from "react";
import { studyPlan, studyPlans, type Study, type StudyListed, type StudyAttempt, type StudyCondition, type StudySlot } from "../api/client";
import { usePolling } from "../usePolling";
import { money, when } from "./cloudFormat";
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
    <h1>Study</h1>
    <p className="muted">The official reporter's base count, as <code>bh results report</code> gives it. A replay is never promoted over the attempt it replays, and a signed-off supplement may differ.</p>
    {plans && plans.length > 1 && <label className="study-plan">Plan <select value={chosen} onChange={(event) => setChosen(event.target.value)}>{plans.map((row) => <option key={row.plan_id} value={row.plan_id}>{row.plan_id}</option>)}</select></label>}
    {failure || damaged ? <Failure code={failure || damaged} />
      : plans?.length === 0 ? <p>No plan has a study view yet.</p>
      // Keyed by plan: a new plan remounts, so nothing from the last plan's reads can land.
      : chosen && <PlanStudy key={chosen} planId={chosen} />}
  </>;
}

function PlanStudy({ planId }: { planId: string }) {
  const [study, setStudy] = useState<Study | null>(null);
  const [failure, setFailure] = useState("");
  usePolling(true, REFRESH_MS, () => studyPlan(planId), (next) => { setStudy(next); setFailure(""); }, (caught) => { setStudy(null); setFailure(message(caught)); });
  if (failure) return <Failure code={failure} />;
  return study ? <StudyView study={study} /> : <p role="status">Reading the study view…</p>;
}

function StudyView({ study }: { study: Study }) {
  return <>
    <section className="panel" aria-label="Times">
      <p>Counts and states computed {when(study.computed_at)}, every {study.every_seconds} seconds.{study.stale && <b className="study-stale"> Stale: the view is {Math.round(study.age_seconds / 60)} minutes old.</b>}</p>
      <p className="muted">Live stage and spend read {when(study.live_read_at)}. Outcome, ante and rounds appear only after a game's import.</p>
      {study.unassignable_attempts > 0 && <p>{study.unassignable_attempts} attempt{study.unassignable_attempts === 1 ? "" : "s"} can't be placed in any slot.</p>}
    </section>
    {study.conditions.map((condition) => <Condition key={condition.name} condition={condition} slots={study.slots.filter((slot) => slot.condition === condition.name)} />)}
  </>;
}

function Condition({ condition, slots }: { condition: StudyCondition; slots: StudySlot[] }) {
  const range = condition.win_count_range;
  return <section className="panel" aria-label={`Condition ${condition.name}`}>
    <h2>{condition.name}</h2>
    <dl className="study-headline">
      <dt>Covered</dt><dd>{condition.covered} of {condition.planned}</dd>
      <dt>Wins</dt><dd>{condition.wins}</dd>
      <dt>Win range</dt><dd>{range.low}–{range.high} of {range.planned}</dd>
      <dt>Measured spend</dt><dd>{usd(condition.measured_attempt_cost_usd)} over {condition.attempts} attempts</dd>
      <dt>Caps</dt><dd>{usd(condition.max_episode_cost_usd)} a game · {usd(condition.max_batch_cost_usd)} a batch</dd>
    </dl>
    <ul className="study-states">{STATES.map((state) => <li key={state} className={`slot-${state}`}>{state} {condition.slots[state] ?? 0}</li>)}</ul>
    <div className="study-grid" role="list" aria-label={`Slots for ${condition.name}`}>{slots.map((slot) => <Slot key={`${slot.label}-${slot.replicate}`} slot={slot} />)}</div>
    <div className="study-histograms"><Histogram title="Ante reached" counts={condition.ante_reached} /><Histogram title="Rounds reached" counts={condition.rounds_reached} /></div>
  </section>;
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

function Histogram({ title, counts }: { title: string; counts: Record<string, number> }) {
  const entries = Object.entries(counts);
  const top = Math.max(1, ...entries.map(([, value]) => value));
  return <figure className="study-histogram"><figcaption>{title}</figcaption>
    {entries.length === 0 ? <p className="muted">None yet.</p> : entries.map(([key, value]) => <div key={key} className="bar-row"><span>{key}</span><span className="bar" style={{ width: `${(value / top) * 100}%` }} /><span>{value}</span></div>)}
  </figure>;
}

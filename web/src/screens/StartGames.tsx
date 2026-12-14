import { useEffect, useRef, useState } from "react";
import { ApiError, launchPreview, launchRequest, startLaunch, type LaunchPreview, type LaunchView, type StartInput } from "../api/client";
import { usePolling } from "../usePolling";
import { BenchmarkPicker } from "./BenchmarkPicker";
import { StakeSelect } from "./run-library/RunConfiguration";
import { money } from "./cloudFormat";
import { LaunchCard, Reason, Spend } from "./LaunchCard";
import { ledgerWords } from "./launchMessages";

const PREVIEW_MS = 5000;
const REQUEST_MS = 2000;
const STORED = "cloud-launch-request";
const LAUNCHER_CHECKS = "Only the launcher checks the provider preflight, its checkout, the bundle, the certificate and the model key. The card shows what it found.";
const EXPIRED = "The confirmation expired, so nothing started. Below is a new preview: starting needs a new choice and a new confirmation.";
const CHANGED = "The terms changed, so nothing started on the old ones. Below is a new preview: starting needs a new choice and a new confirmation.";
const LIMIT_CHANGED = "The worker limit changed, so that count isn't offered now. Choose how many games to start.";
// A refusal after the take stays open until every run it recorded is verified torn down.
const CLEANUP_PENDING = "Refused: no game started. A worker may still exist until its cleanup is verified.";
const STATES: Record<string, string> = {
  preparing: "Waiting for the launcher's exact terms. It hasn't answered yet, and nothing has started.",
  issued: "Check the terms on the card, then confirm with your passkey.",
  confirming: "Confirmed. Waiting for the launcher to take the request; nothing has started yet.",
  taken: "The launcher took the request and is starting the games.",
  launched: "Launched. Each run's outcome is below, and the runs appear in the list.",
  admitted: "Admitted with provider calls off: the launcher accepted this plan once and created nothing.",
  refused: "Refused: nothing was launched.",
  interrupted: "Interrupted: the launcher stopped before the batch finished.",
};

type Started = StartInput;
type Refusal = { code: string; reasons: string[] };

// The request outlives a refresh, so the panel follows the same request and never files a second.
function stored(): Started | null {
  try { const text = sessionStorage.getItem(STORED); return text ? JSON.parse(text) as Started : null; } catch { return null; }
}
function store(value: Started | null) {
  try {
    if (value) sessionStorage.setItem(STORED, JSON.stringify(value)); else sessionStorage.removeItem(STORED);
  } catch { /* Without storage only a refresh loses the request; the server keeps it. */ }
}
const games = (count: number) => count === 1 ? "game" : "games";
const Failure = ({ code }: { code: string }) => code ? <Reason code={code} /> : <>The server didn't answer.</>;

export function StartGames() {
  const [started, setStarted] = useState<Started | null>(stored);
  const [lastBenchmark, setLastBenchmark] = useState<Started | null>(null);
  const [unsent, setUnsent] = useState<Started | null>(null);
  const [view, setView] = useState<LaunchView | null>(null);
  const [preview, setPreview] = useState<LaunchPreview | null>(null);
  const [preset, setPreset] = useState<string | null>(null);
  const [stake, setStake] = useState("GOLD");
  // None while the owner must choose again.
  const [count, setCount] = useState<number | null>(1);
  const [notice, setNotice] = useState("");
  // A code, or "" when the server didn't answer at all.
  const [readError, setReadError] = useState<string | null>(null);
  const [refusal, setRefusal] = useState<Refusal | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const submitLock = useRef(false);
  const following = started !== null || unsent !== null;

  // A fresh preview of the owner's choice, read again while no request is open.
  useEffect(() => {
    if (following) return;
    let active = true;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const read = async () => {
      try {
        const next = await launchPreview(preset, preset === null ? null : count, stake);
        if (!active) return;
        setPreview(next); setReadError(null);
        // The only preset is the only choice; with several, none is chosen for the owner.
        if (preset === null && next.presets.length === 1) setPreset(next.presets[0].name);
      } catch (caught) {
        if (!active) return;
        // The worker limit dropped below the chosen count: its terms go, the counts are read
        // again, and the owner chooses one. The count never changes on its own.
        if (caught instanceof ApiError && caught.message === "CLOUD_LAUNCH_COUNT_INVALID") {
          setPreview(null); setCount(null); setReadError(null); setNotice(LIMIT_CHANGED);
        } else {
          setReadError(caught instanceof ApiError ? caught.message : "");
          if (caught instanceof ApiError && caught.message === "CLOUD_LAUNCH_PRESET_UNKNOWN") setPreset(null);
        }
      }
      if (active) timer = setTimeout(read, PREVIEW_MS);
    };
    void read();
    return () => { active = false; clearTimeout(timer); };
  }, [following, preset, count, stake]);

  usePolling(started !== null && !view?.final, REQUEST_MS, () => launchRequest(started!.request_id), follow,
    (caught) => {
      if (caught instanceof ApiError && caught.message === "CLOUD_LAUNCH_REQUEST_UNKNOWN") drop("Nothing was filed for that request, so nothing started.");
      else setReadError(caught instanceof ApiError ? caught.message : "");
    });

  function follow(next: LaunchView) {
    setReadError(null);
    // An expired confirmation or a changed term drops the card for a new preview.
    if (next.state === "expired" || (next.final && next.code === "CLOUD_LAUNCH_PLAN_CHANGED")) drop(next.state === "expired" ? EXPIRED : CHANGED);
    else setView(next);
  }
  // The old preview goes too: its request ID may be the one just dropped.
  function drop(message: string) {
    if (started?.benchmark) setLastBenchmark(started);
    store(null); setStarted(null); setUnsent(null); setView(null); setPreview(null); setRefusal(null); setNotice(message);
  }
  function choose(nextPreset: string | null, nextCount: number | null) {
    setPreset(nextPreset); setCount(nextCount); setRefusal(null); setNotice("");
  }

  async function start(body: Started) {
    if (submitLock.current) return;
    submitLock.current = true;
    setSubmitting(true); setRefusal(null); setNotice("");
    // Kept before it's sent, so a refresh after a lost answer follows this same request.
    store(body);
    try {
      const next = await startLaunch(body);
      setUnsent(null); setStarted(body); follow(next);
    } catch (caught) {
      if (caught instanceof ApiError && caught.status < 500) {
        store(null); setUnsent(null);
        if (caught.message === "CLOUD_LAUNCH_PLAN_CHANGED" && caught.body.preview) { setPreview(caught.body.preview); setNotice(CHANGED); }
        else setRefusal({ code: caught.message, reasons: caught.body.reasons ?? [] });
      } else {
        // The item may be filed: trying again sends this same request, which the server answers once.
        setUnsent(body); setRefusal({ code: caught instanceof ApiError ? caught.message : "", reasons: [] });
      }
    } finally { submitLock.current = false; setSubmitting(false); }
  }
  function startPreview() {
    const hash = preview?.preview_hash;
    if (preset === null || count === null || !preview || !hash) return;
    void start({ request_id: preview.request_id, preset, count, stake, preview_hash: hash });
  }

  const catalog = preview?.benchmarks;
  const benchmark = started?.benchmark || unsent?.benchmark;
  const picker = preview && <Picker preview={preview} preset={preset} count={count} stake={stake}
    onStake={(value) => { setStake(value); choose(preset, count); }} choose={choose}
    refusal={refusal} submitting={submitting} start={startPreview} />;
  return <section className="panel" aria-label="Start games">
    <h2>{benchmark || (!following && catalog) ? "Run a benchmark" : "Start games"}</h2>
    {notice && <p role="status" className="notice">{notice}</p>}
    {readError !== null && <p role="alert" className="error">The launch state couldn't be read. <Failure code={readError} /></p>}
    {started ? <Following view={view} onChange={follow} onDone={() => drop("")} />
      : unsent ? <div>
        <p role="alert" className="error">Nothing has started, and the server didn't confirm the request was filed. Trying again sends the same request. <Failure code={refusal?.code ?? ""} /></p>
        <div className="actions"><button className="primary" disabled={submitting} onClick={() => void start(unsent)}>Try again</button><button disabled={submitting} onClick={() => drop("")}>Start over</button></div>
      </div>
      : catalog && preview ? <>
        <BenchmarkPicker catalog={catalog} limit={preview.slots} submit={start} busy={submitting} previous={lastBenchmark} />
        {refusal && <p role="alert"><Reason code={refusal.code} /></p>}
        <details className="bench-single"><summary>Start games without a seed queue</summary>{picker}</details>
      </> : <>
        {picker}
        {preview && <p className="muted">For benchmarks, add a private seed queue under <code>benchmarks</code> in the cloud settings.</p>}
      </>}
  </section>;
}

type PickerProps = {
  stake: string; onStake: (value: string) => void;
  preview: LaunchPreview; preset: string | null; count: number | null; choose: (preset: string, count: number | null) => void;
  refusal: Refusal | null; submitting: boolean; start: () => void;
};

function Picker({ preview, preset, count, stake, onStake, choose, refusal, submitting, start }: PickerProps) {
  // The preview answers the choice it was read for; until the new one arrives, nothing starts.
  const current = preview.preset === preset && preview.count === count && preview.terms?.stake === stake;
  const ready = current && count !== null && preview.terms !== null && preview.preview_hash !== null && preview.refusals.length === 0 && !submitting;
  const refused = preview.counts.filter((item) => item.refusals.length > 0);
  const pick = (next: number) => { if (preset !== null) choose(preset, next); };
  return <>
    <p className="muted">{ledgerWords(preview.ledger)} · {preview.slots} run {preview.slots === 1 ? "slot" : "slots"}</p>
    <div className="form-row"><StakeSelect value={stake} onChange={onStake} disabled={submitting} /></div>
    <fieldset className="launch-presets"><legend>Preset</legend>
      {preview.presets.map((item) => <label key={item.name}>
        <input type="radio" name="launch-preset" checked={preset === item.name} onChange={() => choose(item.name, count)} /> {item.name} <span className="muted">{item.agent} · {item.paid && item.per_game_cap_usd !== null ? `model cap ${money(item.per_game_cap_usd)} a game` : "no model spend"}</span>
      </label>)}
    </fieldset>
    {preset === null ? <p>Choose a preset.</p> : <>
      <div className="launch-counts" role="group" aria-label="Number of games">
        {preview.counts.map((item) => <button key={item.count} aria-pressed={item.count === count} disabled={item.refusals.length > 0} onClick={() => pick(item.count)}>{item.count}</button>)}
      </div>
      {refused.length > 0 && <ul className="launch-refused" aria-label="Counts that can't launch now">{refused.map((item) => <li key={item.count}>
        {item.count} {games(item.count)}: {item.refusals.map((code) => <Reason key={code} code={code} />)}{item.shortfall_usd > 0 && ` Short by ${money(item.shortfall_usd)}.`}
      </li>)}</ul>}
      {current && preview.terms && <Spend terms={preview.terms} />}
      {current && preview.refusals.length > 0 && <ul className="launch-refused" aria-label="Why this count can't launch">{preview.refusals.map((code) => <li key={code}><Reason code={code} /></li>)}</ul>}
      <p className="muted">{LAUNCHER_CHECKS}</p>
      {refusal && <p role="alert" className="error">{(refusal.reasons.length > 0 ? refusal.reasons : [refusal.code]).map((code) => <Reason key={code} code={code} />)}</p>}
      <div className="actions"><button className="primary" disabled={!ready} onClick={start}>{count === null ? "Choose how many games" : `Start ${count} ${games(count)}`}</button></div>
    </>}
  </>;
}

function Following({ view, onChange, onDone }: { view: LaunchView | null; onChange: (view: LaunchView) => void; onDone: () => void }) {
  if (!view) return <p role="status">Reading the request…</p>;
  const ended = view.final && ["launched", "interrupted"].includes(view.state);
  const pending = view.state === "refused" && !view.final;
  // The evidence is the server's: the request is final, it owned at least one create held as
  // unresolved, and every such run reads torn down. The runs such a create stopped carry its
  // code, so their rows follow the same evidence. A refusal at admission owns no run: the
  // CREATE_UNRESOLVED it names is another run's, and keeps the gate's words.
  return <>
    <p role="status">{view.terms?.benchmark && view.state === "launched"
      ? (ended ? "Workers closed. See Benchmarks for the results." : "Benchmark launched. Track games and workers below.")
      : <>{pending ? CLEANUP_PENDING : STATES[view.state] ?? view.state}{ended && " Every run has ended."}</>}</p>
    {view.reconciliation_needed && <p role="alert" className="error"><Reason code="CLOUD_LAUNCH_RECONCILIATION_NEEDED" /></p>}
    {view.state === "refused" && <ul className="launch-refused" aria-label="Why it was refused">{view.reasons.map((code) => <li key={code}><Reason code={code} settled={view.create_cleanup_verified} /></li>)}</ul>}
    {view.terms && <LaunchCard view={view} onChange={onChange} />}
    {view.runs.length > 0 && <ul className="launch-runs" aria-label="Run outcomes">{view.runs.map((run) => <li key={run.run_id}>
      <code>{run.run_id}</code> {run.outcome.replace(/_/g, " ")}{run.state && ` · ${run.state}`} {run.reasons.map((code) => <Reason key={code} code={code} settled={view.create_cleanup_verified} />)}
    </li>)}</ul>}
    {view.final && <div className="actions"><button onClick={onDone}>Start again</button></div>}
  </>;
}

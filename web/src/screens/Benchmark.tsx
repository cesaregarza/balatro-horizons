import { useEffect, useState } from "react";
import {
  benchmarkPreview, stopBenchmark, stopChallenge,
  type AgentRun, type BenchmarkCatalog, type BenchmarkRun, type LaunchTerms, type StartInput,
} from "../api/client";
import { signWithPasskey } from "../passkey";
import { agentStyle } from "./benchmarkColor";
import { money, when } from "./cloudFormat";
import { launchMessage } from "./launchMessages";

function label(agent: AgentRun) {
  return [agent.model ?? agent.agent, agent.effort, agent.preset].filter(Boolean).join(" · ");
}

export function BenchmarkSummary({ terms }: { terms: LaunchTerms }) {
  const b = terms.benchmark!;
  return <div className="bench-quote">
    <strong>{terms.preset.name} · {b.games_per_agent} seeds × {b.variants.length} agents · {b.workers} workers</strong>
    {b.variants.map((v) => <div key={label(v)} style={agentStyle(v)}>{label(v)} · {money(v.per_game_cap_usd)} per game</div>)}
    <p>Model reservation {money(b.model_reserve_usd)} of {money(b.model_cap_usd)} · Infrastructure estimate {money(terms.infrastructure.batch_usd)}</p>
  </div>;
}

type PickerProps = {
  catalog: BenchmarkCatalog; limit: number; busy: boolean; submit: (body: StartInput) => void;
  previous: StartInput | null;
};
type Preview = Awaited<ReturnType<typeof benchmarkPreview>>;

export function BenchmarkPicker({ catalog, limit, busy, submit, previous }: PickerProps) {
  // Keep the selection for Start again, but always obtain fresh terms and authorization.
  const last = catalog.queues.some((q) => q.name === previous?.preset) ? previous : null;
  const [queue, setQueue] = useState(last?.preset ?? catalog.queues[0].name);
  const [width, setWidth] = useState(String(last?.count ?? limit));
  const [cap, setCap] = useState(last?.benchmark?.model_cap ?? "");
  const [quote, setQuote] = useState<{ key: string; value: Preview } | null>(null);
  const [error, setError] = useState("");
  const plan = catalog.queues.find((q) => q.name === queue);
  const groups = catalog.agents.map(({ efforts, ...agent }) => ({
    ...agent, options: efforts.map((effort) => ({ ...agent, effort })),
  }));
  const available = groups.flatMap((group) => group.options);
  const [selected, setSelected] = useState(() => available.filter((a) =>
    last?.benchmark?.variants.some((v) => v.preset === a.preset && v.effort === a.effort)).map(label));
  const chosen = available.filter((a) => selected.includes(label(a)));
  const games = (plan?.games ?? 0) * chosen.length;
  const workers = Math.min(Number(width), games);
  const reserve = chosen.reduce((sum, a) => sum + Math.round(a.per_game_cap_usd * 1e6), 0) * (plan?.games ?? 0) / 1e6;
  const input = { preset: queue, count: workers, benchmark: {
    variants: chosen.map(({ preset, effort }) => ({ preset, effort })),
    model_cap: cap || String(reserve),
  }};
  const valid = plan && chosen.length === selected.length && chosen.length > 0 && Number.isInteger(workers) && workers > 0 &&
    Number(width) <= limit && /^\d{1,10}(\.\d{1,6})?$/.test(input.benchmark.model_cap);
  const key = valid ? JSON.stringify(input) : "";
  const current = quote?.key === key ? quote.value : null;
  useEffect(() => {
    setQuote(null); setError("");
    if (!key || busy) return;
    let active = true;
    let timer = setTimeout(refresh, 180);
    async function refresh() {
      try {
        const value = await benchmarkPreview(JSON.parse(key));
        if (!active) return;
        setQuote({ key, value });
        setError("");
      } catch {
        if (!active) return;
        setQuote(null);
        setError("Could not check this selection. Check the queue and agent settings.");
      }
      timer = setTimeout(refresh, 5000);
    }
    return () => { active = false; clearTimeout(timer); };
  }, [key, busy]);
  function toggle(id: string) {
    setSelected((list) => list.includes(id) ? list.filter((s) => s !== id) : [...list, id]);
  }
  return <fieldset className="bench-picker" disabled={busy}>
    <div className="bench-inputs">
      <label>Seed queue<select value={queue} onChange={(e) => setQueue(e.target.value)}>
        {catalog.queues.map((q) => <option key={q.name} value={q.name}>{q.name} · {q.games} seeds</option>)}
      </select></label>
      <label>Worker limit<input type="number" min={1} max={limit} value={width} onChange={(e) => setWidth(e.target.value)} /></label>
      <label>Model cap (USD)<input inputMode="decimal" value={cap} placeholder={String(reserve)} onChange={(e) => setCap(e.target.value)} /></label>
    </div>
    <h3>Agents and reasoning</h3>
    {!available.length && <p role="alert">No agents are available. Check the launch presets in the cloud settings.</p>}
    <div className="bench-variants">
      {groups.map(({ model, agent, preset, per_game_cap_usd, options }) =>
        <div className="bench-model" key={preset} role="group" aria-label={preset}>
          <div>
            <strong style={agentStyle({ model, effort: null })}>{model ?? agent}</strong>
            <small>{preset}{model && preset !== agent && " · " + agent} · {money(per_game_cap_usd)} per game</small>
          </div>
          <div className="bench-efforts">
            {options.map((option) => {
              const id = label(option);
              return <label key={id} style={agentStyle(option)} className={selected.includes(id) ? "picked" : ""}>
                <input type="checkbox" aria-label={id} checked={selected.includes(id)} onChange={() => toggle(id)} />
                <b>{option.effort ?? "Include"}</b>
              </label>;
            })}
          </div>
        </div>)}
    </div>
    <p className="muted">Every agent plays the same private seeds. Only queue positions appear here. Each free worker takes the next game.</p>
    {error && <p role="alert" className="error">{error}</p>}
    {(!plan || selected.length !== chosen.length) ? <p role="alert">
      These options changed. <button onClick={() => { setSelected([]); setQueue(catalog.queues[0].name); }}>Reset selection</button>
    </p> : chosen.length > 0 && !valid && <p role="alert">Choose 1 to {limit} workers and a dollar amount with up to six decimal places.</p>}
    {current && <p aria-live="polite"><b>{games} games · {workers} workers</b> · Model reservation {money(reserve)} · Infrastructure estimate {money(current.terms.infrastructure.batch_usd)}</p>}
    {current?.refusals.map((reason) => <p role="alert" key={reason}>{reason === "BENCHMARK_MODEL_CAP"
      ? `The games need ${money(reserve)}. Your cap is ${money(Number(input.benchmark.model_cap))}. The queue limit is ${money(plan!.max_model_cost_usd)}.`
      : launchMessage(reason)}</p>)}
    <button className="primary" disabled={!current || current.refusals.length > 0 || busy}
      onClick={() => current && submit({ ...input, request_id: current.request_id, preview_hash: current.preview_hash })}>
      {busy ? "Preparing…" : "Start benchmark"}
    </button>
  </fieldset>;
}

function Stop({ id }: { id: string }) {
  const [challenge, setChallenge] = useState<Awaited<ReturnType<typeof stopChallenge>>>();
  const [message, setMessage] = useState("");
  const [pending, setPending] = useState(false);
  useEffect(() => {
    let active = true;
    const refresh = () => stopChallenge(id).then((value) => {
      if (active) setChallenge(value);
    }).catch(() => { if (active) setChallenge(undefined); });
    void refresh();
    const timer = setInterval(refresh, 60000);
    return () => { active = false; clearInterval(timer); };
  }, [id]);
  async function stop() {
    if (!challenge || pending) return;
    setPending(true);
    try {
      const proof = await signWithPasskey(challenge.options);
      await stopBenchmark(id, challenge.expires_at, proof);
      setMessage("Stop requested. Games already started can finish.");
    } catch {
      setMessage("Stop was not confirmed. Check the queue before trying again.");
      setPending(false);
    }
  }
  return <div className="actions"><button disabled={!challenge || pending} onClick={stop}>Stop after current games</button>
    {message && <span role="status">{message}</span>}</div>;
}

function AgentResults({ run }: { run: BenchmarkRun }) {
  if (!run.variants.length) return null;
  return <div className="bench-results">{run.variants.map((agent, index) => {
    const games = run.games.filter((game) => game.variant === index);
    const wins = games.filter((game) => game.scored && game.outcome === "WIN").length;
    const losses = games.filter((game) => game.scored && game.outcome === "GAME_LOSS").length;
    const live = games.filter((game) => ["assigned", "started", "playing"].includes(game.state));
    const cost = games.reduce((total, game) => total + (game.model_usd ?? 0), 0);
    return <div key={label(agent)} style={agentStyle(agent)}>
      <strong>{label(agent)}</strong>
      <div>{wins} won · {losses} lost · {live.length} active · {money(cost)} measured</div>
      {live.map((game) => <small key={game.number}>Worker {game.worker} · Seed #{game.seed_number}
        {" · " + game.state} · {game.actions ?? 0} actions
        {game.last_progress_at && " · Last update " + when(game.last_progress_at)}</small>)}
    </div>;
  })}</div>;
}

export function BenchmarkHistory({ runs, launches }: { runs: BenchmarkRun[]; launches: boolean }) {
  return <section className="panel" aria-label="Benchmark history">
    <div className="bench-heading"><h2>Benchmarks</h2><a href="#study">View benchmark scores</a></div>
    {runs.map((run) => {
      const done = run.games.filter((g) => g.state === "ended").length;
      const waiting = run.games.filter((g) => g.state === "queued").length;
      return <article className="bench-record" key={run.request_id ?? run.created_at}>
        <div className="bench-heading"><strong>{run.queue && run.queue + " · "}{done} / {run.games.length} games · {run.state}</strong>
          <span className="muted">{when(run.created_at)}</span></div>
        <progress aria-label="Games ended" value={done} max={run.games.length} />
        <p>{run.live} of {run.workers} workers live · {waiting} queued · Model {money(run.model_usd)}
          {run.model_cap_usd !== null && " of " + money(run.model_cap_usd)}
          {run.model_pending && " measured so far"}{run.exposure_usd > 0 && " · Held " + money(run.exposure_usd)}
          {" · Infrastructure " + money(run.infrastructure_usd)}</p>
        <AgentResults run={run} />
        {run.reason && <p role="status">{run.reason.replace(/_/g, " ")}</p>}
        {launches && run.request_id && run.state === "running" && <Stop id={run.request_id} />}
        <details><summary>Game records</summary>
          <div className="table-wrap"><table><thead><tr><th>Game</th><th>Seed #</th><th>Agent</th><th>Worker</th><th>Started</th><th>State</th><th>Result</th><th>Actions</th><th>Calls</th><th>Model cost</th><th>Import</th></tr></thead>
            <tbody>{run.games.map((g) => <tr key={g.number}><td>{g.number}</td><td>{g.seed_number}</td>
              <td>{g.variant === null ? "—" : <span className="bench-agent" style={agentStyle(run.variants[g.variant])}>{label(run.variants[g.variant])}</span>}</td><td>{g.worker ?? "—"}</td>
              <td>{g.started_at ? when(g.started_at) : "—"}</td>
              <td>{g.state.replace(/_/g, " ")}</td><td>{g.outcome ?? g.result ?? "—"}{g.outcome && !g.scored && (g.evidence === "synthetic" ? " (synthetic)" : " (unscored)")}</td>
              <td>{g.actions ?? "—"}</td><td>{g.paid_calls ?? "—"}</td><td>{g.model_usd === null ? "—" : money(g.model_usd)}{g.model_pending && " pending"}</td><td>{g.import ?? "—"}</td></tr>)}</tbody>
          </table></div>
        </details>
      </article>;
    })}
  </section>;
}

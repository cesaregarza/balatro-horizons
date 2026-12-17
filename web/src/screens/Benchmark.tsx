import { useEffect, useState } from "react";
import {
  stopBenchmark, stopChallenge,
  type AgentRun, type Attempt, type BenchmarkRun, type LaunchTerms,
} from "../api/client";
import { signWithPasskey } from "../passkey";
import { agentStyle } from "./benchmarkColor";
import { money, when } from "./cloudFormat";
import { gameChoiceLabel } from "./run-library/RunConfiguration";

function label(agent: AgentRun) {
  return [agent.model ?? agent.agent, agent.effort, agent.preset, agent.tool_history && "tool calls only"].filter(Boolean).join(" · ");
}

// An imported outcome reads as a phrase; an attempt with none is named by how it ended, or
// by its state while it plays.
function attemptResult(attempt: Attempt) {
  if (attempt.outcome !== null) {
    const words = attempt.outcome.replace(/_/g, " ").toLowerCase();
    return words.charAt(0).toUpperCase() + words.slice(1);
  }
  return attempt.ending ? attempt.ending.replace(/_/g, " ") + ", no result" : attempt.state;
}

// Whether the position's shown attempt replaced this one, or this one is an extra the position
// doesn't score; an extra with a result of its own says why.
function attemptRole(attempt: Attempt) {
  if (attempt.role === "replaced") return "replaced";
  return "extra, not scored" + (attempt.outcome !== null ? ": the first result stands" : "");
}

export function BenchmarkSummary({ terms }: { terms: LaunchTerms }) {
  const b = terms.benchmark!;
  const shared = b.cap_scope === "run";
  return <div className="bench-quote">
    <strong>{terms.preset.name} · {b.games_per_agent} seeds × {b.variants.length} {b.variants.length === 1 ? "agent" : "agents"} · {b.workers} {b.workers === 1 ? "worker" : "workers"}</strong>
    {b.variants.map((v) => <div key={label(v)} style={agentStyle(v)}>{label(v)}
      {!shared && ` · ${money(v.per_game_cap_usd)} per game`}</div>)}
    <p>{shared ? `Run cap ${money(b.model_cap_usd)} shared by all games and agents`
      : `Model reservation ${money(b.model_reserve_usd)} of ${money(b.model_cap_usd)}`}
      {" · Worker reservation " + money(terms.infrastructure.batch_usd)}
      {terms.infrastructure.budget_usd != null && " of " + money(terms.infrastructure.budget_usd)}</p>
  </div>;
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

const ACTIVE = ["assigned", "started", "playing"];

function AgentResults({ run }: { run: BenchmarkRun }) {
  if (!run.variants.length) return null;
  return <div className="bench-results">{run.variants.map((agent, index) => {
    const games = run.games.filter((game) => game.variant === index);
    const wins = games.filter((game) => game.scored && game.outcome === "WIN").length;
    const losses = games.filter((game) => game.scored && game.outcome === "GAME_LOSS").length;
    const waiting = games.filter((game) => game.result === "import_pending").length;
    const live = games.filter((game) => ACTIVE.includes(game.state));
    // A redo still playing beside the attempt its position shows is active work too.
    const extras = games.flatMap((game) => game.previous ?? []).filter((attempt) => attempt.state !== null && ACTIVE.includes(attempt.state));
    const scored = games.filter((game) => game.scored);
    const cost = scored.reduce((total, game) => total + (game.model_usd ?? 0), 0);
    return <div key={label(agent)} style={agentStyle(agent)}>
      <strong>{label(agent)}</strong>
      <div>{wins} won · {losses} lost · {live.length + extras.length} active
        {scored.length > 0 && ` · ${money(cost)} on scored games`}</div>
      {games.map((game) => game.previous && game.state === "queued" &&
        <small key={game.number}>Seed #{game.seed_number} · Restart queued</small>)}
      {games.filter((game) => game.outcome === "INFRASTRUCTURE_FAILURE" && !game.scored).map((game) =>
        <small key={"dnf-" + game.number}>Seed #{game.seed_number} · Infrastructure failure · Unscored</small>)}
      {waiting > 0 && <small>Verifying {waiting} {waiting === 1 ? "result" : "results"}…</small>}
      {live.map((game) => <small key={game.number}>Worker {game.worker} · Seed #{game.seed_number}
        {" · " + game.state}
        {game.actions != null && game.actions > 0 && ` · ${game.actions} ${game.actions === 1 ? "action" : "actions"}`}
        {game.paid_calls != null && ` · ${game.paid_calls} ${game.paid_calls === 1 ? "call" : "calls"}`}
        {game.last_progress_at && " · Heartbeat " + when(game.last_progress_at)}</small>)}
    </div>;
  })}</div>;
}

export function BenchmarkHistory({ runs, launches }: { runs: BenchmarkRun[]; launches: boolean }) {
  return <section className="panel" aria-label="Benchmark history">
    <div className="bench-heading"><h2>Benchmarks</h2><a href="#study">View benchmark scores</a></div>
    {runs.map((run) => {
      const done = run.games.filter((g) => g.state === "ended").length;
      const waiting = run.games.filter((g) => g.state === "queued").length;
      const unstarted = run.games.filter((g) => g.state === "not_run").length;
      const playing = run.games.filter((g) => g.state === "playing").length;
      const phase = run.state === "draining"
        ? (playing ? `Finishing ${playing} active ${playing === 1 ? "game" : "games"}` : "Closing workers")
        : run.state;
      return <article className="bench-record" key={run.request_id ?? run.created_at}>
        <div className="bench-heading"><strong>{run.queue && run.queue + " · "}
          {run.stake && gameChoiceLabel(run.stake) + " Stake · "}{done} / {run.games.length} games · {phase}</strong>
          <span className="muted">{when(run.created_at)}</span></div>
        <progress aria-label="Games ended" value={done} max={run.games.length} />
        <p>{run.live} {run.live === 1 ? "worker" : "workers"} live · {run.workers} total · {unstarted ? `${unstarted} never started` : `${waiting} queued`} · Model {money(run.model_usd)}
          {run.model_cap_usd !== null && " of " + money(run.model_cap_usd)}
          {run.cap_scope === "run" && " shared run cap"}
          {run.model_pending && " measured so far"}{run.exposure_usd > 0 && " · Held " + money(run.exposure_usd)}
          {" · Infrastructure " + money(run.infrastructure_usd)}
          {run.games.some((game) => game.previous) && " · Includes all attempts"}</p>
        {run.archived ? <p className="muted">Archived · Excluded from scores</p> : <AgentResults run={run} />}
        {!run.archived && run.state !== "complete" && run.reason && <p role="status">{run.reason === "MODEL_RUN_CAP"
          ? "The next model call would exceed the run cap. Remaining games were skipped."
          : run.reason.startsWith("RESET_")
          ? <>Worker cleanup could not be verified. New assignments stopped. <code>{run.reason}</code></>
          : run.reason.replace(/_/g, " ")}</p>}
        {launches && run.request_id && run.state === "running" && <Stop id={run.request_id} />}
        <details><summary>Game records</summary>
          {run.state === "complete" && run.reason && <p>Earlier stop · <code>{run.reason}</code></p>}
          {run.games.flatMap((game) => (game.previous ?? []).map((attempt) => <p key={game.number + "-" + attempt.attempt}>
            Game #{game.number} · {attempt.attempt === 1 ? "First attempt" : "Attempt " + attempt.attempt}
            {attempt.worker !== null && " · Worker " + attempt.worker}
            {" · "}{attempt.ending === "never_started" ? "Never started"
              : <>{attemptResult(attempt)}
                {" after "}{attempt.actions} actions · {attempt.paid_calls} calls · {money(attempt.model_usd)} measured
                {" · "}{attemptRole(attempt)}</>}
          </p>))}
          <div className="table-wrap"><table><thead><tr><th>Game</th><th>Seed #</th><th>Agent</th><th>Worker</th><th>Started</th><th>State</th><th>Result</th><th>Actions</th><th>Calls</th><th>Model cost</th><th>Import</th></tr></thead>
            <tbody>{run.games.map((g) => <tr key={g.number}><td>{g.number}</td><td>{g.seed_number}</td>
              <td>{g.variant === null ? "—" : <span className="bench-agent" style={agentStyle(run.variants[g.variant])}>{label(run.variants[g.variant])}</span>}</td><td>{g.worker ?? "—"}</td>
              <td>{g.started_at ? when(g.started_at) : "—"}</td>
              <td>{g.state.replace(/_/g, " ")}</td><td>{g.result === "import_pending" ? "Pending verification" : g.outcome ?? g.result ?? "—"}{g.outcome && !g.scored && (g.evidence === "synthetic" ? " (synthetic)" : " (unscored)")}</td>
              <td>{g.actions ?? "—"}</td><td>{g.paid_calls ?? "—"}</td><td>{g.model_usd === null ? "—" : money(g.model_usd)}{g.model_pending && " pending"}</td><td>{g.import ?? "—"}</td></tr>)}</tbody>
          </table></div>
        </details>
      </article>;
    })}
  </section>;
}

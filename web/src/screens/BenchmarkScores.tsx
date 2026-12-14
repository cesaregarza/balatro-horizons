import { useState } from "react";
import { benchmarkScores, type BenchmarkScore } from "../api/client";
import { usePolling } from "../usePolling";
import { money, when } from "./cloudFormat";
import { agentStyle } from "./benchmarkColor";
import { ParetoFront } from "./ParetoFront";

const average = (value: number | null) => value === null ? "—" : value.toFixed(1);
const percent = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
const name = (run: BenchmarkScore) => (run.queue ?? "CLI") + " · " + when(run.created_at);

export function BenchmarkScores() {
  const [runs, setRuns] = useState<BenchmarkScore[]>([]);
  const [selected, setSelected] = useState("");
  const [failed, setFailed] = useState(false);
  usePolling(true, 10000, benchmarkScores, (next) => {
    setRuns(next);
    setFailed(false);
  }, () => { setRuns([]); setFailed(true); });
  if (failed) return <p role="alert" className="error">Couldn’t read benchmark scores. Retrying…</p>;
  if (!runs.length) return null;
  const run = runs.find((item) => item.created_at === selected) ?? runs[0];
  const paired = run.rows.length > 1;
  return <section className="panel score-panel" aria-label="Benchmark scores">
    <h2>Benchmark scores</h2>
    {runs.length > 1
      ? <label>Benchmark launch<select value={run.created_at} onChange={(event) => setSelected(event.target.value)}>
        {runs.map((item) => <option key={item.created_at} value={item.created_at}>{name(item)}</option>)}
      </select></label>
      : <strong>{name(run)}</strong>}
    <p className="muted">{run.state} · Worker cost {run.infrastructure_usd === null ? "pending" : money(run.infrastructure_usd)}
      {paired && " · Shared seeds scored by every agent · " + run.paired}</p>
    <ParetoFront key={run.created_at} run={run} />
    <div className="score-grid">
      {run.rows.map((row) => <article className="score-card" style={agentStyle(row)} key={row.preset + "/" + row.effort}>
        <h3>{[row.model ?? row.agent, row.effort].filter(Boolean).join(" · ")}</h3>
        <span className="muted">{row.preset}{row.model && " · " + row.agent}</span>
        <div className="score-rate"><strong>{row.win_rate === null ? "—" : percent.format(row.win_rate)}</strong> win rate</div>
        {row.win_rate !== null && <div className="score-track"><span style={{ width: row.win_rate * 100 + "%" }} /></div>}
        <dl>
          <dt>Scored games</dt><dd>{row.valid} / {row.planned}</dd>
          <dt>Wins</dt><dd>{row.wins}</dd>
          <dt>Game losses</dt><dd>{row.game_losses}</dd>
          <dt>Agent or budget stops</dt><dd>{row.other_endings}</dd>
          {paired && <><dt>Wins on shared seeds</dt><dd>{run.paired ? row.paired_wins + " / " + run.paired : "—"}</dd></>}
          <dt>Mean ante</dt><dd>{average(row.mean_ante)}</dd>
          <dt>Mean rounds</dt><dd>{average(row.mean_rounds)}</dd>
          <dt>Mean actions</dt><dd>{average(row.mean_actions)}</dd>
          <dt>Model spend</dt><dd>{row.model_usd === null ? "—" : money(row.model_usd)}{row.model_pending && " so far"}</dd>
        </dl>
        {row.synthetic > 0 && <small>Synthetic games excluded · {row.synthetic}</small>}
      </article>)}
    </div>
    <p className="muted">Scores update after import. Only verified native games count. Agent failures and budget stops count as non-wins.
      {paired && " Shared seeds include only positions scored by every agent."} Model spend includes all measured attempts.</p>
  </section>;
}

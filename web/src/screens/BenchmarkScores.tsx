import { useId, useRef, useState, type Ref } from "react";
import { benchmarkScores, type BenchmarkScore, type PositionGame, type ProtocolTerm, type Study } from "../api/client";
import { usePolling } from "../usePolling";
import { cents, money, when } from "./cloudFormat";
import { agentStyle, effortFill, markerStyle } from "./benchmarkColor";
import { groupsOf, meanAnte, ModelBreakdown, panelDepth, type Group } from "./ModelBreakdown";
import { ParetoFront } from "./ParetoFront";
import { StudyScores } from "./StudyScores";
import { gameChoiceLabel } from "./run-library/RunConfiguration";

const average = (value: number | null) => value === null ? "—" : value.toFixed(1);
function playTime(seconds: number | null) {
  if (seconds == null) return "—";
  if (seconds < 1) return "<1s";
  const total = Math.round(seconds);
  if (total < 60) return total + "s";
  if (total < 3600) return Math.floor(total / 60) + "m " + (total % 60) + "s";
  const minutes = Math.round(seconds / 60);
  return Math.floor(minutes / 60) + "h " + (minutes % 60) + "m";
}
// A pooled figure that leaves out a revision's unrecorded spend is only what was recorded,
// never the column's whole bill.
const unrecorded = (row: BenchmarkScore["rows"][number]) =>
  !!row.harness_revisions?.some(({ games, model_usd }) => games > 0 && model_usd === null);
const percent = new Intl.NumberFormat("en", { style: "percent", maximumFractionDigits: 1 });
const historical = (run: BenchmarkScore) => run.combined && Object.values(run.protocol ?? {}).includes("differs");
const name = (run: BenchmarkScore) => [run.combined ? (historical(run) ? "Historical comparison" : "Combined benchmark") : run.queue ?? "CLI",
  run.rows.length === 1 || run.combined ? run.rows[0]?.model : null, run.rows.length === 1 && run.rows[0].effort, run.stake && gameChoiceLabel(run.stake) + " Stake",
  when(run.created_at)].filter(Boolean).join(" · ");

// The archived study is first on disk. Keep its games with their column when
// presenting a combined panel from least to most reasoning.
function effortOrder(run: BenchmarkScore) {
  if (!run.combined) return run;
  const index = run.rows.map((_, i) => i).sort((a, b) =>
    (effortFill(run.rows[a]) ?? 101) - (effortFill(run.rows[b]) ?? 101));
  return { ...run, rows: index.map((i) => run.rows[i]),
    positions: run.positions?.map((p) => ({ ...p, games: index.map((i) => p.games[i]) })) };
}

const precise = new Intl.NumberFormat("en", { maximumFractionDigits: 3 });
function Metrics({ row }: { row: BenchmarkScore["rows"][number] }) {
  return <>
    <td>{row.wins}/{row.valid}</td><td>{row.mean_ante == null ? "—" : precise.format(row.mean_ante)}</td>
    <td>{playTime(row.median_play_seconds)}</td>
    <td>{row.model_usd == null || unrecorded(row) ? "—" : cents(row.model_usd)}</td>
  </>;
}

function AllResults({ groups, open, ref }: { groups: Group[]; open: (run: BenchmarkScore) => void; ref: Ref<HTMLElement> }) {
  const rows = groups.flatMap((group) => group.series);
  return <section className="panel score-panel overview" aria-label="All results" ref={ref} tabIndex={-1}>
    <div className="score-heading">
      <h2>All results</h2>
      <span>{rows.length} series · {rows.reduce((sum, s) => sum + s.row.valid, 0)} games scored</span>
    </div>
    {groups.map((group) => {
      const stake = group.stake ? gameChoiceLabel(group.stake) + " Stake" : "Stake unknown";
      const matched = group.verified && group.series.length > 1;
      const labels = group.series.map(({ row }) => agentName(row));
      return <div key={group.label} className="result-set">
        <h3>{stake} · {group.games} {matched ? "shared positions" : "positions"}
          {!group.verified && " · Match unverified"}
          {groups.length > 1 && <small> · From {when(group.label)}</small>}</h3>
        {group.series.some((s) => historical(s.run)) &&
          <p className="muted">Historical comparison · Harnesses and configurations differ.</p>}
        <div className="table-wrap"><table className="efforts results-table" aria-label={stake + " results"}>
          <thead><tr><th scope="col">Model · effort</th><th scope="col">Wins</th>
            <th scope="col">Mean ante</th><th scope="col">Median time</th><th scope="col">Spend</th></tr></thead>
          <tbody>{group.series.map(({ id, row, run, color, number }, i) => {
            const repeated = labels.indexOf(labels[i]) !== labels.lastIndexOf(labels[i]);
            return <tr key={id}>
              <th scope="row"><button type="button" onClick={() => open(run)} title={"View " + name(run)}>
                <span className="breakdown-key" style={markerStyle(row)}>{number}</span>
                <span><strong style={{ color }}>{row.model ?? row.agent}</strong> <span>{row.effort}</span>
                  {repeated && <small>{row.preset} · {when(run.created_at)}</small>}
                  {row.valid < row.planned && <small>{run.state} · {row.valid}/{row.planned} scored</small>}
                </span>
              </button></th>
              <Metrics row={row} />
            </tr>;
          })}</tbody>
        </table></div>
      </div>;
    })}
    <small className="muted">Wins and model spend cover scored games. Select a model for launch details and held charges.</small>
  </section>;
}

function EffortSummary({ run }: { run: BenchmarkScore }) {
  return <div className="table-wrap"><table className="efforts" aria-label="Results by reasoning effort">
    <thead><tr><th>Effort</th><th>Wins</th><th>Mean ante</th><th>Median time</th><th>Spend</th></tr></thead>
    <tbody>{run.rows.map((row, i) => <tr key={row.effort}>
      <th scope="row"><span className="breakdown-key" style={markerStyle(row)}>{i + 1}</span>{row.effort ?? "Unknown"}</th>
      <Metrics row={row} />
    </tr>)}</tbody>
  </table><small className="muted">Measured model spend on scored games. Held charges are listed separately.</small></div>;
}

const TERMS: [ProtocolTerm, string][] = [["configuration", "Configuration"], ["provider", "Provider"],
  ["tool_history", "Tool-history mode"], ["harness", "Harness"], ["scoring_policy", "Scoring policy"]];

// Whether every reasoning level played under one value of each term. A term some games
// never recorded says so; it never reads as the same.
// A named harness revision counts as its launch's harness, so the term reads the same; the
// card says so as a note rather than as a plain match.
function ProtocolLabel({ run }: { run: BenchmarkScore }) {
  const caption = useId();
  const protocol = run.protocol!;
  const revised = run.rows.some((row) => row.harness_revisions);
  return <div className="protocol-terms">
    <span id={caption}>Protocol across reasoning levels</span>
    <ul aria-labelledby={caption}>
      {TERMS.map(([term, label]) => {
        const note = term === "harness" && revised && protocol[term] === "same";
        return <li key={term} className={note ? "protocol-note" : "protocol-" + protocol[term]}>
          {label}: {protocol[term].replace("_", " ")}{note && ", with a named revision; totals pooled across its commits"}</li>;
      })}
    </ul>
  </div>;
}

function jumpTo(section: HTMLElement | null) {
  section?.focus({ preventScroll: true });
  section?.scrollIntoView({ block: "start" });
}

export function BenchmarkScores({ study, loadingStudy }: { study?: Study | null; loadingStudy?: boolean }) {
  const summary = useRef<HTMLElement>(null);
  const details = useRef<HTMLElement>(null);
  const [runs, setRuns] = useState<BenchmarkScore[] | null>(null);
  const [selected, setSelected] = useState("");
  const [failed, setFailed] = useState(false);
  usePolling(true, 10000, benchmarkScores, (next) => {
    setRuns(Array.isArray(next) ? next.map(effortOrder) : []);
    setFailed(!Array.isArray(next));
  }, () => { setRuns([]); setFailed(true); });
  const report = study?.conditions.length ? study : null;
  const run = selected === "report" && report ? null
    : runs?.find((item) => item.created_at === selected) ?? runs?.[0];
  const loading = !run && !report && (!runs || loadingStudy);
  const groups = groupsOf(runs ?? []);
  const overview = runs && runs.length > 1 && groups.length > 0;
  const charts = <ModelBreakdown groups={groups} />;
  const open = (item: BenchmarkScore) => {
    setSelected(item.created_at);
    jumpTo(details.current);
  };
  return <>
  {overview && <><AllResults groups={groups} open={open} ref={summary} />{charts}</>}
  <section className="panel score-panel" aria-label="Benchmark scores" ref={details} tabIndex={-1}>
    <div className="score-heading">
      <h2>Benchmark scores</h2>
      {overview && <button className="results-back" type="button" onClick={() => jumpTo(summary.current)}>↑ All results</button>}
      <a href="#cloud">Compare agents in Cloud Workers →</a>
    </div>
    {failed && <p role="alert" className="error">Couldn’t read benchmark scores. Retrying…</p>}
    {runs && runs.length > (report ? 0 : 1) &&
      <label>Benchmark launch<select value={run?.created_at ?? "report"} onChange={(event) => setSelected(event.target.value)}>
        {runs.map((item) => <option key={item.created_at} value={item.created_at}>{name(item)}</option>)}
        {report && <option value="report">Published study</option>}
      </select></label>}
    {run ? <LaunchScores key={run.created_at} run={run} showName={!report && runs?.length === 1} />
      : report ? <StudyScores study={report} />
      : loading ? <p role="status">Loading scores…</p>
      : !failed && (study === undefined ? <a href="#study">See published study scores</a>
        : <ParetoFront rows={[]} axis="Mean model cost per game (USD)" note=""
            empty="No scored games yet. Start a benchmark in Cloud Workers with two agents or reasoning levels on the same queue." />)}
  </section>
  {!overview && charts}</>;
}

function LaunchScores({ run, showName }: { run: BenchmarkScore; showName: boolean }) {
  const paired = run.rows.length > 1;
  const closed = run.state === "complete" || run.state === "stopped";
  const depth = run.combined ? panelDepth(run) : null;
  const [byAnte, setByAnte] = useState(!run.rows.some((r) => r.wins));
  const ante = byAnte && depth;
  // Plot and rank each agent at the high end of its cost range.
  const points = ante ? ante.points : run.rows.map((row, i) => ({ ...row, number: run.combined ? i + 1 : undefined,
    cost: row.paired_model_usd_per_game_range?.high ?? null,
    low: row.paired_model_usd_per_game_range?.low ?? null, rate: row.paired_win_rate, front: row.on_frontier }));
  const priced = points.filter((p) => p.cost != null && p.rate != null);
  const budget = priced.every((p) => p.cost === 0) ? "All plotted agents have zero model cost"
    : ante ? "Mean ante on games with known depth" : "Win rate";
  const count = ante ? ante.count : run.paired;
  const note = priced.length < 2 ? "Two priced agents on the same seeds are needed for a comparison."
    : budget + " across " + count + (count === 1 ? " shared seed." : " shared seeds.");
  return <>
    {run.combined ? <h3 className="comparison-title">{run.rows[0].model} · {historical(run) ? "Historical comparison" : "Combined benchmark"}</h3>
      : showName && <strong>{name(run)}</strong>}
    <p className="muted">{run.combined ? `${run.finished} games scored across ${run.rows.length} reasoning levels` :
      <>{run.state === "draining" ? "New assignments stopped" : run.state} · Worker cost {run.infrastructure_usd === null ? "pending" : money(run.infrastructure_usd)}</>}
      {paired && " · Shared seeds scored by every agent · " + run.paired}</p>
    {run.combined && run.state === "stopped" && <p>Partial benchmark. Missing games are excluded from scores and paired comparisons.</p>}
    {historical(run) && <p>These runs used different settings. Differences in results may reflect more than reasoning effort.</p>}
    {run.protocol && <ProtocolLabel run={run} />}
    {run.combined && <EffortSummary run={run} />}
    {(run.state === "running" || run.state === "draining") && run.finished != null && <p>
      {run.rows.reduce((n, r) => n + r.valid, 0)} / {run.rows.reduce((n, r) => n + r.planned, 0)} scored · {run.playing} playing
      {run.awaiting_import > 0 && <> · {run.awaiting_import} verifying</>}
      {" · "}<a href="#cloud">Live moves</a>
    </p>}
    {depth && <div className="chart-measure" role="group" aria-label="Score chart measure">
      <button type="button" aria-pressed={byAnte} onClick={() => setByAnte(true)}>Mean ante</button>
      <button type="button" aria-pressed={!byAnte} onClick={() => setByAnte(false)}>Win rate</button>
    </div>}
    <ParetoFront rows={points} axis="Mean model cost per game (USD)" measure={ante ? meanAnte : undefined}
      note={note + (priced.length < points.length ? " Agents with unsettled costs are omitted." : "")}
      empty={paired ? "Waiting for scored games on shared seeds and settled model costs."
        : "The first point appears after a scored game has a settled cost. Include two agents to see the front."} />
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
          {row.timed_games != null && <>
            <dt>Median play time</dt><dd>{playTime(row.median_play_seconds)}</dd>
            <dt>Longest game</dt><dd>{playTime(row.longest_play_seconds)}</dd>
            <dt>Games timed</dt><dd>{row.timed_games} / {row.valid}</dd>
          </>}
          <dt>Scored model spend</dt><dd>{row.model_usd === null ? "—" : money(row.model_usd)}{unrecorded(row)
            ? row.model_usd !== null && " recorded so far" : row.model_pending && !closed && " so far"}</dd>
          {!!row.held_usd && <><dt>Held for unpriced calls</dt><dd>{money(row.held_usd)}</dd></>}
        </dl>
        {row.harness_revisions && <p className="muted">Totals pooled across these harness revisions
          {row.harness_revisions.map(({ revision, games, model_usd, held_usd }) => <span key={revision}>
            <br /><span className="revision-line"><code>{revision}</code> · {games} {games === 1 ? "game" : "games"}
              {games > 0 && " · " + (model_usd == null ? "spend not recorded" : money(model_usd) + " measured")}
              {!!held_usd && " · " + money(held_usd) + " held"}</span>
          </span>)}
        </p>}
        {row.synthetic > 0 && <small>Synthetic games excluded · {row.synthetic}</small>}
      </article>)}
    </div>
    <p className="muted">Scores update as each native game is verified. Agent failures and budget stops count as non-wins.
      {run.rows.some((row) => row.timed_games > 0) && " Play time includes model calls during scored games and excludes setup, discarded attempts and imports."}
      {paired && " Shared seeds include only positions scored by every agent."} Each position counts once. <a href="#cloud">Cloud Workers</a> shows the full bill.</p>
    <GamesByPosition run={run} />
  </>;
}

const STATES = { queued: "Queued", playing: "Playing", awaiting_import: "Verifying…", ended: "Ended", not_run: "Not started" };
const RESULTS = { win: "Win", game_loss: "Game loss", other: "Ended", not_scored: "Not scored" };
const agentName = (row: BenchmarkScore["rows"][number]) => [row.model ?? row.agent, row.effort].filter(Boolean).join(" · ");
const spent = (cost: { model_usd: number | null; held_usd: number | null }) => cost.model_usd === null ? null
  : money(cost.model_usd) + (cost.held_usd ? " + " + money(cost.held_usd) + " held" : "");

function GameCell({ game }: { game: PositionGame }) {
  const reached = [game.ante !== null && "Ante " + game.ante, game.rounds !== null && game.rounds + " rounds",
    game.actions !== null && game.actions + " actions"].filter(Boolean).join(" · ");
  return <td>
    <strong>{(game.state === "not_run" ? [STATES.not_run, "not scored", game.ending]
      : [game.result ? RESULTS[game.result] : STATES[game.state], game.ending]).filter(Boolean).join(" · ")}</strong>
    {reached && <div>{reached}</div>}
    {game.play_seconds != null && <div>Play time · {playTime(game.play_seconds)}</div>}
    {spent(game) && <div>{spent(game)}</div>}
    {game.harness_revision && <div>Harness <code>{game.harness_revision}</code></div>}
  </td>;
}

function GamesByPosition({ run }: { run: BenchmarkScore }) {
  if (!run.positions?.length) return null;
  return <div className="table-wrap score-games">
    <table aria-label="Games by position">
      <thead><tr><th scope="col" aria-label="Position">#</th>{run.rows.map((row) => <th scope="col" key={row.preset + "/" + row.effort}>{agentName(row)}</th>)}</tr></thead>
      <tbody>{run.positions.map(({ position, games }) => <tr key={position}>
        <th scope="row">{position}</th>
        {games.map((game, i) => <GameCell key={i} game={game} />)}
      </tr>)}</tbody>
    </table>
  </div>;
}

import { Fragment, useState } from "react";
import { bootstrap, batchExport, batchReport, createBatch, createPanel, listBatches, listPanels, runBatch, saveSettings } from "../api/client";
import { configureModel, effortDefault, modelCatalog, modelLabel } from "../modelSelection";
import { download } from "../api/client";
import { BenchmarkScores } from "./BenchmarkScores";

export function BatchesAndReports({ active, viewOnly, config, setConfig, panels, setPanels, batches, setBatches, report, setReport, offline, busy, run }: any) {
  const catalog = modelCatalog(config.models ?? {});
  const [panel, setPanel] = useState("");
  const [agents, setAgents] = useState<string[]>(["heuristic", "random_legal"]);
  async function refresh() {
    setPanels(await listPanels());
    setBatches(await listBatches());
  }
  async function plan() {
    const latest = await bootstrap();
    const available = modelCatalog(latest.config.models);
    const chosen = { ...latest.config.models };
    for (const key of agents) {
      if (["heuristic", "random_legal"].includes(key)) continue;
      if (!available[key]) throw new Error("Model is no longer configured. Refresh the workbench.");
      chosen[key] = configureModel(available[key], effortDefault(available[key], latest.config.model_capabilities), latest.config.model_capabilities);
    }
    setConfig(await saveSettings({ models: chosen, budgets: latest.config.budgets, skills: latest.config.skills }));
    await createBatch({ panel_id: panel, agents, replicates: 2 });
    await refresh();
  }
  return <><h1>Batches & reports</h1><p>{viewOnly ? "Reveal the reports of frozen batch plans." : "Freeze a shared seed panel and configuration before comparing agents."}</p>
    {active && <BenchmarkScores />}
    {!viewOnly && <section className="panel"><h2>Plan an exploratory batch</h2><button onClick={() => run(async () => { const created = await createPanel(20); setPanel(created.panel_id); await refresh(); })}>Generate 20 private development seeds</button><div className="form-row"><label>Seed panel<select value={panel} onChange={(e) => setPanel(e.target.value)}><option value="">Choose a panel</option>{panels.map((p: any) => <option key={p.panel_id} value={p.panel_id}>{p.panel_id.slice(0, 10)} · {p.count} seeds</option>)}</select></label><fieldset><legend>Models & players</legend>{[["heuristic", "Heuristic baseline"], ["random_legal", "Random legal baseline"], ...Object.entries(catalog).map(([key, value]) => [key, modelLabel(value, config.model_capabilities)])].map(([key, label]) => <label key={key} className="check"><input type="checkbox" aria-label={label} checked={agents.includes(key)} onChange={(e) => setAgents(e.target.checked ? [...agents, key] : agents.filter((value) => value !== key))} />{label}</label>)}<p className="muted">New plans use the current harness and each model’s saved effort. Existing frozen plans keep their original settings.</p></fieldset></div><button disabled={!panel || !agents.length || busy} onClick={() => run(plan)}>Freeze plan · 2 replicates</button></section>}{batches.map((batch: any) => <section key={batch.batch_id} className="panel"><div className="area-title"><h3>{batchName(batch.batch_id)}</h3><span>{batch.slots.length} planned slots</span></div><p>{batch.config.deck} / {batch.config.stake} · {batch.split}</p><div className="actions">{!viewOnly && <button onClick={() => run(async () => { await runBatch(batch.batch_id, offline); })}>Run {offline ? "synthetic test" : "native batch"}</button>}<button onClick={() => run(async () => setReport(await batchReport(batch.batch_id)))}>Reveal report</button>{!viewOnly && <button onClick={() => run(async () => { const exported = await batchExport(batch.batch_id); await download(exported.download, "balatro-horizons-" + batch.batch_id + ".json"); })}>Export public results</button>}</div></section>)}{report && <BatchReport report={report} />}</>;
}

// The batch list's title and the report's heading name a batch the same way.
function batchName(batchId: string) {
  return "Batch " + batchId.slice(0, 10);
}

function outcomeCounts(counts: Record<string, number>) {
  const entries = Object.entries(counts);
  const total = entries.reduce((sum, [, count]) => sum + count, 0);
  if (!entries.length) return "0";
  // A count never wraps away from its code: the cell wraps only after the total or between pairs.
  return <>{total} ({entries.map(([outcome, count], index) => <Fragment key={outcome}>{index > 0 && ", "}<span className="nowrap">{outcome} {count}</span></Fragment>)})</>;
}

// An agent key wraps after a colon and nowhere else: each part keeps its colon and stays whole, so the text is still the key.
function agentKey(agent: string) {
  const parts = agent.split(":");
  return parts.map((part, index) => <Fragment key={index}>{index > 0 && <wbr />}<span className="nowrap">{index < parts.length - 1 ? part + ":" : part}</span></Fragment>);
}

// Each non-game outcome the harness records, in one plain clause that says whether it is valid.
// Validity must agree with VALID in evaluation/batches.py and with the paragraph above the table.
const OUTCOME_DESCRIPTIONS = new Map<string, string>([
  ["AGENT_ABORT", "Valid: the agent chose to end the run."],
  ["AGENT_PROTOCOL_FAILURE", "Valid: the agent gave too many invalid replies for one decision."],
  ["BUDGET_EXHAUSTED", "Valid: the run reached its own limit on cost, game actions or provider calls."],
  ["CAMPAIGN_INTERRUPTED", "Not valid: the batch ran out of budget during the run."],
  ["INFRASTRUCTURE_FAILURE", "Not valid: the game, the model provider or the harness failed, and a slot whose first attempt ends this way is tried once more, unless the batch stops or its budget runs out."],
  ["INVALID_EVALUATION", "Not valid: the game rejected an action the harness had checked as legal."],
  ["OPERATOR_ABORT", "Not valid: the operator stopped the run."],
]);

function BatchReport({ report }: any) {
  const synthetic = report.evidence_kinds?.includes("SYNTHETIC_TEST");
  // The key lists each code either code column shows, once, in alphabetical order so it doesn't follow row order.
  const codes = [...new Set(Object.values(report.agents).flatMap((value: any) => [...Object.keys(value.non_game_endings), ...Object.keys(value.non_game_attempts)]))].sort();
  return <section className="panel">
    <h2>{synthetic ? "Synthetic test outcomes" : "Autonomous outcomes"} · <span className="nowrap">{batchName(report.batch_id)}</span></h2>
    {synthetic && <p className="notice">Application accounting test only. These are not native benchmark results.</p>}
    <p>Valid outcomes include protocol failure, agent abort, and budget exhaustion; these count in the denominator as non-game endings, never as game losses. A slot whose first attempt ends in infrastructure failure is tried once more, unless the batch stops or its budget runs out. A slot with no valid outcome is unresolved. The per-valid-slot column counts each slot whose valid outcome was not a win or a game loss. The per-attempt column counts every finished attempt that was not a win or a game loss, including valid non-game endings and failures that were retried. Coverage includes unresolved slots.</p>
    <div className="table-wrap batch-report-table"><table>
      <thead><tr>
        <th rowSpan={2}>Agent</th><th rowSpan={2} className="wins-valid"><span className="nowrap">Wins /</span> valid</th><th rowSpan={2}>Game losses</th>
        <th colSpan={2}>Ended outside the game</th><th rowSpan={2}>Coverage</th><th rowSpan={2}>Missing-outcome bounds</th><th rowSpan={2}>All-attempt cost</th>
      </tr><tr>
        <th>Per valid slot</th><th>Per attempt</th>
      </tr></thead>
      <tbody>{Object.entries(report.agents).map(([agent, value]: any) => <tr key={agent}>
        <th scope="row">{agentKey(agent)}</th>
        <td className="nowrap">{value.wins} / {value.valid}</td>
        <td>{value.game_losses}</td>
        <td>{outcomeCounts(value.non_game_endings)}</td>
        <td>{outcomeCounts(value.non_game_attempts)}</td>
        <td className="nowrap">{value.valid} / {value.planned}</td>
        <td className="nowrap">{value.missing_outcome_bounds?.map((x: number) => (x * 100).toFixed(1) + "%").join(" – ")}</td>
        <td>${value.all_attempt_cost_usd.toFixed(4)}</td>
      </tr>)}</tbody>
    </table></div>
    {codes.length > 0 && <dl className="outcome-key" aria-label="Outcome codes">{codes.map((code) => <Fragment key={code}><dt>{code}</dt><dd>{OUTCOME_DESCRIPTIONS.get(code) ?? <span className="muted">No description</span>}</dd></Fragment>)}</dl>}
    <details><summary>Full accounting and paired comparisons</summary><pre>{JSON.stringify(report, null, 2)}</pre></details>
  </section>;
}

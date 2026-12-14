import { useEffect, useState } from "react";
import {
  benchmarkPreview, type AgentChoice, type BenchmarkCatalog, type StartInput, type Variant,
} from "../api/client";
import { agentStyle } from "./benchmarkColor";
import { money } from "./cloudFormat";
import { launchMessage } from "./launchMessages";

type PickerProps = {
  catalog: BenchmarkCatalog; limit: number; busy: boolean; submit: (body: StartInput) => void;
  previous: StartInput | null;
};
type Preview = Awaited<ReturnType<typeof benchmarkPreview>>;

function useQuote(key: string, busy: boolean) {
  const [quote, setQuote] = useState<{ key: string; value: Preview } | null>(null);
  const [error, setError] = useState("");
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
  return { current, error };
}

const title = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
const same = (a: Variant, b: Variant) => a.preset === b.preset && a.effort === b.effort;

// Labels are for display only. A version selects the exact preset, including
// its config and price. Two presets for one version remain distinct choices.
function describe(agent: AgentChoice) {
  const model = agent.model ?? "";
  const gpt = /^gpt-([\d.]+)-([a-z]+)$/.exec(model);
  const claude = /^claude-([a-z]+)-(\d+(?:-\d+)*)$/.exec(model);
  if (gpt) return { ...agent, family: "OpenAI " + title(gpt[2]), version: "GPT-" + gpt[1] };
  if (claude) return { ...agent, family: "Claude " + title(claude[1]), version: claude[2].replaceAll("-", ".") };
  return { ...agent, family: model || title(agent.agent), version: agent.preset };
}
type Choice = ReturnType<typeof describe>;

function select(agent: Choice, effort: string | null = "medium"): Variant {
  const levels = agent.efforts;
  return { preset: agent.preset, effort: levels.includes(effort) ? effort :
    levels.includes("medium") ? "medium" : levels[0] };
}

function AgentRow({ choices, agent, effort, index, change, remove }: {
  choices: Choice[]; agent: Choice; effort: Variant["effort"]; index: number;
  change: (next: Variant) => void; remove?: () => void;
}) {
  const families = [...new Set(choices.map((a) => a.family))];
  const versions = choices.filter((a) => a.family === agent.family);
  return <div className="bench-row" role="group" aria-label={`Agent ${index + 1}`}
    style={agentStyle({ model: agent.model, effort })}>
    <label>Model<select value={agent.family}
      onChange={(e) => change(select(choices.find((a) => a.family === e.target.value)!, effort))}>
      {families.map((name) => <option key={name}>{name}</option>)}
    </select></label>
    <label>Version<select disabled={versions.length === 1} value={agent.preset}
      onChange={(e) => change(select(versions.find((a) => a.preset === e.target.value)!, effort))}>
      {versions.map((v) => <option key={v.preset} value={v.preset}>{v.version}
        {versions.some((a) => a !== v && a.version === v.version) && " · " + v.preset}</option>)}
    </select></label>
    <label>Reasoning<select disabled={agent.efforts.length === 1} value={effort ?? ""}
      onChange={(e) => change({ preset: agent.preset, effort: e.target.value || null })}>
      {agent.efforts.map((level) => <option key={level} value={level ?? ""}>
        {level === "xhigh" ? "Extra high" : level ? title(level) : "Default"}
      </option>)}
    </select></label>
    <div className="bench-rate">
      <span>{agent.per_game_cap_usd ? money(agent.per_game_cap_usd) + " / game" : "No model cost"}</span>
      {remove && <button aria-label={`Remove agent ${index + 1}`} onClick={remove}>×</button>}
    </div>
  </div>;
}

function WorkerCount({ maximum, width, setWidth }: {
  maximum: number; width: string; setWidth: (n: string) => void;
}) {
  const count = Number(width);
  return <div className="bench-workers">
    <span>Workers <small>up to {maximum}</small></span>
    <div>
      <button aria-label="Fewer workers" disabled={count <= 1} onClick={() => setWidth(String(Math.min(count - 1, maximum)))}>−</button>
      <input type="number" aria-label="Workers" inputMode="numeric" min={1} max={maximum}
        value={width} onChange={(e) => setWidth(e.target.value)} />
      <button aria-label="More workers" disabled={count >= maximum} onClick={() => setWidth(String(count + 1))}>+</button>
    </div>
  </div>;
}

export function BenchmarkPicker({ catalog, limit, busy, submit, previous }: PickerProps) {
  const queues = [...catalog.queues].sort((a, b) => a.games - b.games);
  const choices = catalog.agents.map(describe).sort((a, b) =>
    Number(!a.family.startsWith("OpenAI ")) - Number(!b.family.startsWith("OpenAI ")) ||
    a.per_game_cap_usd - b.per_game_cap_usd || a.family.localeCompare(b.family) ||
    b.version.localeCompare(a.version, "en", { numeric: true }));
  const first = choices[0];
  const [queue, setQueue] = useState(previous?.preset ?? queues[0].name);
  const [width, setWidth] = useState(previous?.count.toString());
  const [cap, setCap] = useState(previous?.benchmark?.model_cap ?? "");
  const [variants, setVariants] = useState<Variant[]>(() => previous?.benchmark?.variants ?? (first ? [select(first)] : []));
  const plan = queues.find((q) => q.name === queue);
  const selected = variants.map((v) => choices.find((a) => a.preset === v.preset && a.efforts.includes(v.effort)));
  const games = (plan?.games ?? 0) * variants.length;
  const maximum = Math.min(limit, games);
  const workers = Number(width ?? maximum);
  const reserve = selected.reduce((n, a) => n + Math.round((a?.per_game_cap_usd ?? 0) * 1e6), 0) * (plan?.games ?? 0) / 1e6;
  const input = { preset: queue, count: workers, benchmark: { variants, model_cap: cap || String(reserve) } };
  const stale = !plan || !variants.length || selected.includes(undefined);
  const duplicate = variants.some((v, i) => variants.findIndex((a) => same(a, v)) !== i);
  const problem = duplicate ? "Each agent needs a different version, model or reasoning level."
    : !Number.isInteger(workers) || workers < 1 || workers > maximum ? `Choose 1 to ${maximum} workers.`
    : !/^\d{1,10}(\.\d{1,6})?$/.test(input.benchmark.model_cap) ? "Enter a dollar cap with up to six decimal places." : "";
  const { current, error } = useQuote(stale || problem ? "" : JSON.stringify(input), busy);
  if (!choices.length) return <p role="alert">No agents are available. Check the cloud launch presets.</p>;
  if (stale) return <p role="alert">These options changed. <button onClick={() => {
    setQueue(queues[0].name); setVariants([select(first)]); setCap(""); setWidth(undefined);
  }}>Reset selection</button></p>;

  const other = choices.find((a) => a.model && !selected.some((s) => s?.family === a.family) &&
    a.family.startsWith("Claude ") !== selected[0]!.family.startsWith("Claude "));
  const next = other ? select(other) : choices.flatMap((a) => [select(a), ...a.efforts.map((e) => select(a, e))])
    .find((v) => !variants.some((a) => same(a, v)));
  return <fieldset className="bench-picker" disabled={busy}>
    <div className="bench-setup">
      <div role="group" aria-label="Seed queue">Seed queue
        <div className="bench-queues">{queues.map((q) => <button key={q.name} aria-pressed={q.name === queue}
          onClick={() => setQueue(q.name)}>{title(q.name)} <small>{q.games} seeds</small></button>)}</div>
      </div>
      <WorkerCount width={width ?? String(maximum)} maximum={maximum} setWidth={setWidth} />
    </div>
    <div className="bench-toolbar"><h3>Agents</h3>
      <button disabled={!next} onClick={() => next && setVariants([...variants, next])}>+ Add agent</button>
    </div>
    {variants.map((v, i) => <AgentRow key={i} index={i} choices={choices} agent={selected[i]!} effort={v.effort}
      change={(value) => setVariants(variants.map((old, j) => i === j ? value : old))}
      remove={variants.length === 1 ? undefined : () => setVariants(variants.filter((_, j) => j !== i))} />)}
    {selected.some((a) => a?.tool_history) && <small>Tool calls and results carry over between requests for {selected
      .filter((a) => a?.tool_history).map((a) => a!.model).join(", ")}. Encrypted reasoning stays out of follow-ups.</small>}
    <div className="bench-total">
      <div aria-live="polite">
        <strong>{games} {games === 1 ? "game" : "games"} · {workers} {workers === 1 ? "worker" : "workers"}</strong>
        <small>Free workers pull the next game. Seeds stay private.</small>
      </div>
      <div>
        <details><summary>Model cap <b>{cap ? Number.isFinite(Number(cap)) ? money(Number(cap)) : "Invalid" : money(reserve)}</b></summary>
          <label>Model cap (USD)<input inputMode="decimal" value={cap} placeholder={String(reserve)}
            onChange={(e) => setCap(e.target.value)} /></label>
          <small>Leave blank to reserve {money(reserve)}. Queue limit {money(plan!.max_model_cost_usd)}.</small>
        </details>
        {cap && <small>Reservation {money(reserve)}</small>}
        <small>Infrastructure estimate {current ? money(current.terms.infrastructure.batch_usd) : "…"}</small>
      </div>
      <button className="primary" disabled={!current || current.refusals.length > 0 || busy}
        onClick={() => current && submit({ ...input, request_id: current.request_id, preview_hash: current.preview_hash })}>
        {busy ? "Preparing…" : "Start benchmark"}
      </button>
    </div>
    {(problem || error) && <p role="alert" className="error">{problem || error}</p>}
    {current?.refusals.map((reason) => <p role="alert" key={reason}>{reason === "BENCHMARK_MODEL_CAP"
      ? `These games need ${money(reserve)}. Your cap is ${money(Number(input.benchmark.model_cap))}. The queue limit is ${money(plan!.max_model_cost_usd)}.`
      : launchMessage(reason)}</p>)}
  </fieldset>;
}

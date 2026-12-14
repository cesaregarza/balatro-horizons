import { useRef, useState } from "react";
import { ApiError, confirmLaunch, type LaunchTerms, type LaunchView } from "../api/client";
import { signWithPasskey } from "../passkey";
import { BenchmarkSummary } from "./Benchmark";
import { money, when } from "./cloudFormat";
import { gameChoiceLabel } from "./run-library/RunConfiguration";
import { checkMessage, launchMessage } from "./launchMessages";

const SPEND_LINE = "Estimate, not a cap: a Droplet bills until it's deleted, and a game's deadline doesn't delete it.";

export function Reason({ code, settled = false }: { code: string; settled?: boolean }) {
  return <span className="launch-reason">{launchMessage(code, settled)} <code>{code}</code></span>;
}

/** Infrastructure and model spend, kept apart: the first is the gate's worst-case estimate,
 * the second a hard cap each run's proxy enforces, so the two are never added together. */
export function Spend({ terms }: { terms: LaunchTerms }) {
  const { infrastructure: infra, model } = terms;
  return <div className="launch-spend">
    <section aria-label="Infrastructure">
      <h4>Infrastructure</h4>
      <dl className="cloud-facts">
        <dt>Region and size</dt><dd>{infra.region} · {infra.size}</dd>
        <dt>Hourly rate</dt><dd>{money(infra.hourly_price_usd)}</dd>
        <dt>Maximum hours</dt><dd>{infra.max_run_hours}</dd>
        <dt>Worker hours</dt><dd>{infra.max_worker_hours}</dd>
        {infra.budget_usd != null && <><dt>Worker budget per run</dt><dd>{money(infra.budget_usd)}</dd></>}
        <dt>Unreserved this run</dt><dd>{money(infra.remaining_after_usd)}</dd>
        <dt>Reserved per worker</dt><dd>{money(infra.per_game_usd)}</dd>
        <dt>Reserved for the batch</dt><dd>{money(infra.batch_usd)}</dd>
      </dl>
      <p className="launch-spend-line">{SPEND_LINE}</p>
    </section>
    <section aria-label="Model spend">
      <h4>Model spend</h4>
      {model ? <dl className="cloud-facts">
        <dt>Agent</dt><dd>{model.agent}{model.model ? ` · ${model.model}` : ""}</dd>
        <dt>Cap per game</dt><dd>{money(model.per_game_cap_usd)}</dd>
        <dt>Cap for the batch</dt><dd>{money(model.batch_cap_usd)}</dd>
      </dl> : <p>None: this preset makes no model calls.</p>}
    </section>
  </div>;
}

const short = (value: string) => value.slice(0, 12);

/** The launcher's exact terms, as the owner's passkey signs them. The phone's own passkey
 * sheet names only the site, so everything the signature covers is shown here. */
export function LaunchCard({ view, onChange }: { view: LaunchView; onChange: (view: LaunchView) => void }) {
  const [message, setMessage] = useState<{ words: string; code: string } | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const submitLock = useRef(false);
  const terms = view.terms!;
  const issued = view.state === "issued";
  const last = view.notes.at(-1);

  async function confirm() {
    const options = view.options;
    if (!options || submitLock.current) return;
    submitLock.current = true;
    setSubmitting(true); setMessage(null);
    let assertion: Record<string, unknown> | null = null;
    try {
      assertion = await signWithPasskey(options);
    } catch { /* Dismissed, or the device couldn't verify the owner: nothing is sent. */ }
    if (!assertion) {
      setMessage({ words: `Nothing started. The passkey prompt was dismissed or couldn't verify you; you can confirm again until ${view.expires_at ? when(view.expires_at) : "it expires"}.`, code: "" });
      submitLock.current = false; setSubmitting(false);
      return;
    }
    try {
      onChange(await confirmLaunch(view.request_id, assertion));
    } catch (caught) {
      if (!(caught instanceof ApiError)) setMessage({ words: "The server didn't answer, so the confirmation may not be filed. The state above follows the request.", code: "" });
      else if (caught.message === "OWNER_CONFIRMATION_INVALID") setMessage({ words: checkMessage(caught.body.check), code: caught.message });
      else setMessage({ words: launchMessage(caught.message), code: caught.message });
    } finally { submitLock.current = false; setSubmitting(false); }
  }

  return <section className="launch-card" aria-label="Confirmation card">
    <h3>{terms.count} {terms.count === 1 ? "game" : "games"}
      {terms.stake && " · " + gameChoiceLabel(terms.stake) + " Stake"} · plan {view.plan_code}</h3>
    {terms.benchmark ? <>
      <BenchmarkSummary terms={terms} />
      <p className="muted">Harness {terms.harness?.commit.slice(0, 12)} · {terms.infrastructure.region} · {terms.infrastructure.size} · up to {terms.infrastructure.max_worker_hours} hours per worker</p>
    </> : <><dl className="cloud-facts">
      <dt>Games</dt><dd>{terms.count}</dd>
      <dt>Run IDs</dt><dd><code>{terms.run_ids.join(" ")}</code></dd>
      <dt>Preset</dt><dd>{terms.preset.name} · {terms.preset.agent}</dd>
      <dt>Model</dt><dd>{terms.model?.model ?? "None"}</dd>
      <dt>Harness commit</dt><dd><code>{terms.harness ? short(terms.harness.commit) : "—"}</code></dd>
      <dt>Bundle</dt><dd>{terms.bundle ? <>{terms.bundle.name} <code>{short(terms.bundle.sha256)}</code></> : "—"}</dd>
      <dt>Certificate</dt><dd>{terms.certificate ? <>{terms.certificate.generation} <code>{short(terms.certificate.sha256)}</code></> : "None stored"}</dd>
      <dt>Plan code</dt><dd><code>{view.plan_code}</code></dd>
      <dt>Expires</dt><dd>{view.expires_at ? when(view.expires_at) : "—"}</dd>
    </dl>
    <Spend terms={terms} /></>}
    {issued && last && <p className="muted">At {when(last.at)}, the launcher didn't act on a confirmation: {last.code === "OWNER_CONFIRMATION_INVALID" ? checkMessage(last.check) : launchMessage(last.code)} <code>{last.code}</code></p>}
    {issued && !view.options && <p><Reason code="OWNER_NOT_ENROLLED" /></p>}
    {message && <p role="alert" className="error">{message.words}{message.code && <> <code>{message.code}</code></>}</p>}
    {issued && <div className="actions"><button className="primary" disabled={!view.options || submitting} onClick={() => void confirm()}>Confirm with your passkey</button></div>}
  </section>;
}

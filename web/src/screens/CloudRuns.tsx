import { useState } from "react";
import { cloudStatus, type CloudAlert, type CloudRun, type CloudStatus } from "../api/client";
import { usePolling } from "../usePolling";
import { when } from "./cloudFormat";
import { ledgerWords } from "./launchMessages";
import { BenchmarkHistory } from "./Benchmark";
import { StartGames } from "./StartGames";
import "./cloud-runs.css";

const REFRESH_MS = 5000;
const READ_FAILURES: Record<string, string> = {
  CLOUD_LEDGER_UNREADABLE: "A cloud record on the server could not be read, so no run list is shown.",
  CLOUD_SETTINGS_INVALID: "The cloud settings file is missing or invalid, so no status is shown.",
};
const usd = (value: number) => `$${value.toFixed(4)}`;

// The browser shows what the server reports and works out nothing itself. With launches on,
// the Start games panel stays mounted through a failed status read, so a choice or a passkey
// prompt in progress is never lost to one.
export function CloudRuns({ launches }: { launches: boolean }) {
  const [status, setStatus] = useState<CloudStatus | null>(null);
  const [failure, setFailure] = useState("");
  usePolling(true, REFRESH_MS, cloudStatus,
    (next) => { setStatus(next); setFailure(""); },
    // A failed read replaces the report: an old list would read as the current one.
    (caught) => { setStatus(null); setFailure(caught instanceof Error ? caught.message : String(caught)); });
  return <>
    <h1>Cloud Workers</h1>
    {failure && <div role="alert" className="error"><p>{READ_FAILURES[failure] ?? "The cloud status could not be read."}</p><code>{failure}</code></div>}
    {!status && !failure && <p role="status">Reading the cloud records…</p>}
    {status && status.alerts.length > 0 && <section className="cloud-alerts" aria-label="Active alerts">{status.alerts.map((alert) => <Alert key={`${alert.code}-${alert.run_id}-${alert.droplet_id}`} alert={alert} />)}</section>}
    {launches && <StartGames />}
    {status?.benchmarks?.length ? <BenchmarkHistory runs={status.benchmarks} launches={launches} /> : null}
    {status && <Report status={status} launches={launches} />}
  </>;
}

function Report({ status, launches }: { status: CloudStatus; launches: boolean }) {
  return <>
    <p className="muted">Read by the server at {when(status.read_at)}. Refreshed every {REFRESH_MS / 1000} seconds.</p>
    <section className="panel" aria-label="Launches">
      <h2>{status.launches === "ALLOWED" ? "Launches are allowed"
        : status.refusals.length === 1 && status.refusals[0] === "CONCURRENCY_LIMIT"
          ? "All worker slots are in use" : "Launches are refused"}</h2>
      <p className="muted">This is the launch gate's status. Dollar amounts are estimates from the hourly price.{!launches && " Launches from the dashboard are off."}</p>
      {status.ledger && <p className="muted">{ledgerWords(status.ledger)}</p>}
      {status.refusals.length > 0 && <ul className="cloud-refusals">{status.refusals.map((code) => <li key={code}>
        {code === "CONCURRENCY_LIMIT" && "New launches must wait. Active benchmarks can reuse their workers for queued games. "}
        <code>{code}</code></li>)}</ul>}
    </section>
    <section className="panel" aria-label="Budget">
      <h2>Budget</h2>
      <dl className="cloud-facts">
        <dt>Worker budget per run</dt><dd>{usd(status.budget_usd.total)}</dd>
        <dt>{status.workers?.live ? "Unreserved this run" : "Available next run"}</dt><dd>{usd(status.budget_usd.remaining)}</dd>
        <dt>Reserve per worker</dt><dd>{usd(status.budget_usd.worst_case_per_run)}</dd>
        {status.budget_usd.historical_settled != null && <><dt>All-time worker cost</dt><dd>{usd(status.budget_usd.historical_settled)}</dd></>}
      </dl>
    </section>
    <section className="panel" aria-label="Inventory">
      <h2>Inventory</h2>
      {status.inventory ? <p>Last read {when(status.inventory.checked_at)} · {status.inventory.complete ? "complete" : "incomplete"}</p> : <p>The inventory has not been read yet.</p>}
    </section>
    <RunTable runs={status.runs} />
  </>;
}

function Alert({ alert }: { alert: CloudAlert }) {
  return <article role="alert" className="error cloud-alert"><p><b>{alert.message}</b></p><p><code>{alert.code}</code> · since {when(alert.since)}</p></article>;
}

function RunTable({ runs }: { runs: CloudRun[] }) {
  return <section className="panel" aria-label="Run records">
    <h2>Runs</h2>
    {runs.length === 0 ? <p>No cloud runs are recorded yet.</p> : <div className="table-wrap"><table className="cloud-runs">
      <thead><tr><th>Run</th><th>State</th><th>Created</th><th>Worker deadline</th><th>Result</th><th>Cost</th><th>Reserved</th><th>Settled</th></tr></thead>
      <tbody>{runs.map((run) => <tr key={run.run_id}>
        <td><code>{run.run_id}</code></td><td>{run.state}</td><td>{when(run.created_at)}</td><td>{when(run.deadline)}</td>
        <td>{run.result ?? run.teardown_reason ?? "—"}</td><td>{usd(run.cost_usd)}</td><td>{usd(run.reserved_usd)}</td><td>{run.settled_usd === null ? "—" : usd(run.settled_usd)}</td>
      </tr>)}</tbody>
    </table></div>}
  </section>;
}

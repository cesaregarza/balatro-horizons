import "./study.css";

export function Bars({ title, rows, format = String, note }: { title: string; rows: [string, number][]; format?: (value: number) => string; note?: string }) {
  const top = Math.max(...rows.map(([, value]) => value), 0) || 1;
  return <figure className="study-histogram"><figcaption>{title}</figcaption>
    {rows.length === 0 ? <p className="muted">None yet.</p> : rows.map(([key, value]) => <div key={key} className="bar-row"><span>{key}</span><span className="bar" style={{ width: `${(value / top) * 100}%` }} /><span>{format(value)}</span></div>)}
    {note && <p className="muted">{note}</p>}
  </figure>;
}

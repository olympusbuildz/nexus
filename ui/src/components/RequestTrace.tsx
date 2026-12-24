import { useEffect, useState } from 'react';
import {
  chatTraces, dispatchedLabel, fallbackLabel, reportedLabel, selectedLabel, shown, type TraceEntry,
} from './requestTraceLabels';

export default function RequestTrace() {
  const [rows, setRows] = useState<TraceEntry[] | null>(null);
  const [note, setNote] = useState('Loading request trace…');

  useEffect(() => {
    let live = true;
    async function load() {
      try {
        const response = await fetch('/dashboard/pulse', { cache: 'no-store' });
        if (!response.ok) throw new Error('Request trace could not be loaded.');
        const body = await response.json() as { entries?: TraceEntry[] };
        if (!live) return;
        setRows(chatTraces(body.entries || []));
        setNote('');
      } catch (error) {
        if (live) setNote(error instanceof Error ? error.message : 'Request trace could not be loaded.');
      }
    }
    void load();
    const timer = window.setInterval(() => { void load(); }, 8000);
    return () => { live = false; window.clearInterval(timer); };
  }, []);

  return (
    <section className="card space-y-3" aria-label="Request trace">
      <h2 className="text-lg font-semibold">Request trace</h2>
      <p className="text-sm text-gray-400">
        Routing metadata for this Nexus process only. Prompts, replies, and credentials are not stored.
        A provider-reported model is not independent proof, and the conversation is unknown.
      </p>
      {note && <p className="text-sm" role="status">{note}</p>}
      {rows && rows.length === 0 && <p className="text-sm text-gray-400">No traced chat requests yet.</p>}
      {rows && rows.length > 0 && (
        <ol className="space-y-3">
          {rows.map((row, index) => {
            const trace = row.trace;
            return (
              <li key={`${trace?.request_id || 'missing'}-${index}`} className="rounded border border-gray-800 p-3 text-sm">
                <p className="font-mono text-xs text-gray-500">
                  {row.ts || 'unknown time'} · HTTP {row.status ?? 'unknown'} · {row.latency_ms ?? 'unknown'} ms
                  {trace?.request_id ? ` · ${trace.request_id.slice(0, 8)}` : ''}
                </p>
                <dl className="mt-2 grid grid-cols-1 sm:grid-cols-2 gap-1">
                  <div><dt className="text-gray-500">Requested</dt><dd>{shown(trace?.requested_model)}</dd></div>
                  <div><dt className="text-gray-500">Selected</dt><dd>{selectedLabel(trace)}</dd></div>
                  <div><dt className="text-gray-500">Dispatched</dt><dd>{dispatchedLabel(trace)}</dd></div>
                  <div><dt className="text-gray-500">Reported</dt><dd>{reportedLabel(trace)}</dd></div>
                  <div><dt className="text-gray-500">Fallback</dt><dd>{fallbackLabel(trace)}</dd></div>
                </dl>
              </li>
            );
          })}
        </ol>
      )}
    </section>
  );
}

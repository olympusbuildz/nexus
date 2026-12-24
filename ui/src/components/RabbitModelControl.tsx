import { useEffect, useState } from 'react';
import { useApp } from '../state/context';
import { backendLabel } from '../api/status';

type ControlReply = {
  backend: string; model: string; control_client_model: boolean;
  models?: { id: string }[]; error?: { message?: string };
};

async function read(url: string, init?: RequestInit): Promise<ControlReply> {
  const response = await fetch(url, { ...init, cache: 'no-store' });
  const body = await response.json() as ControlReply;
  if (!response.ok) throw new Error(body.error?.message || 'Nexus could not save this selection.');
  return body;
}

export default function RabbitModelControl() {
  const { status, refresh } = useApp();
  const [backend, setBackend] = useState('');
  const [model, setModel] = useState('');
  const [models, setModels] = useState<string[]>([]);
  const [enabled, setEnabled] = useState(false);
  const [busy, setBusy] = useState(false);
  const [ready, setReady] = useState(false);
  const [note, setNote] = useState('Loading saved Rabbit model control…');

  useEffect(() => {
    let live = true;
    read('/dashboard/config').then(c => {
      if (!live) return;
      setBackend(c.backend); setModel(c.model); setEnabled(c.control_client_model);
      setReady(true); setNote(`Saved: ${c.backend} / ${c.model}. Model control ${c.control_client_model ? 'on' : 'off'}.`);
    }).catch((e: unknown) => { if (live) setNote(String(e)); });
    return () => { live = false; };
  }, []);

  useEffect(() => {
    let live = true;
    setModels([]);
    if (backend) read(`/dashboard/models?backend=${encodeURIComponent(backend)}`).then(c => {
      if (live) setModels((c.models || []).map((m: { id: string }) => m.id));
    }).catch((e: unknown) => { if (live) setNote(String(e)); });
    return () => { live = false; };
  }, [backend]);

  async function apply() {
    setBusy(true);
    try {
      await read('/dashboard/config', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ backend, model, activate: true, control_client_model: enabled }),
      });
      const saved = await read('/dashboard/config');
      if (saved.backend !== backend || saved.model !== model || saved.control_client_model !== enabled)
        throw new Error('Readback differs from your selection; check environment overrides.');
      setNote(`Saved and read back: ${backend} / ${model}. Control ${enabled ? 'on' : 'off'}. Not yet tested from Rabbit.`);
      await refresh();
    } catch (e) { setNote(String(e)); }
    finally { setBusy(false); }
  }

  return <section className="card space-y-3" aria-label="Rabbit OS3 model control">
    <h2 className="text-lg font-semibold">Rabbit OS3 model control</h2>
    <label className="block">Provider
      <select aria-label="Rabbit provider" className="input w-full" disabled={!ready || busy} value={backend}
        onChange={e => { setBackend(e.target.value); setModel(''); }}>
        {(status?.backends || []).map(b => <option key={b.id} value={b.id}>{backendLabel(b.id)}</option>)}
      </select>
    </label>
    <label className="block">Chat model
      <select aria-label="Rabbit chat model" className="input w-full" disabled={!ready || busy} value={model}
        onChange={e => { setModel(e.target.value); }}>
        <option value="">Choose a model</option>
        {Array.from(new Set([model, ...models])).filter(Boolean).map(id => <option key={id} value={id}>{id}</option>)}
      </select>
    </label>
    <label className="flex gap-2"><input type="checkbox" checked={enabled} disabled={!ready || busy}
      onChange={e => { setEnabled(e.target.checked); }} />Use this selection for incoming text chat</label>
    <p className="text-sm text-gray-400">Applies to Rabbit and other clients of this Nexus endpoint. Images, vision, workers and explicit role overrides stay separate. When model control applies, only the selected provider is used: unsupported requests return an error instead of silently falling back.</p>
    <button className="btn btn-primary" disabled={!ready || busy || !model} onClick={() => void apply()}>{busy ? 'Applying…' : 'Apply to Rabbit chat'}</button>
    <p className="text-sm" role="status">{note}</p>
  </section>;
}

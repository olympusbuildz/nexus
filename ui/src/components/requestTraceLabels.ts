export type Trace = {
  request_id?: string;
  requested_model?: string | null;
  selected_model?: string | null;
  control_applied?: boolean | null;
  dispatched_provider?: string | null;
  dispatched_model?: string | null;
  response_model?: string | null;
  fallback?: boolean | null;
  truncated?: boolean;
};

export type TraceEntry = {
  ts?: string;
  route?: string;
  status?: number;
  latency_ms?: number;
  trace?: Trace | null;
};

export function shown(value: string | null | undefined): string {
  return value && value.trim() ? value : 'unknown';
}

export function selectedLabel(trace: Trace | null | undefined): string {
  if (!trace || trace.control_applied == null) return 'unknown';
  if (!trace.control_applied) return 'not applied';
  return shown(trace.selected_model);
}

export function reportedLabel(trace: Trace | null | undefined): string {
  if (!trace?.response_model) return 'not independently reported';
  return `${trace.response_model} (provider-reported, not proof)`;
}

export function fallbackLabel(trace: Trace | null | undefined): string {
  if (!trace || trace.fallback == null || trace.truncated) return 'unknown';
  return trace.fallback ? 'yes' : 'no';
}

export function chatTraces(entries: TraceEntry[]): TraceEntry[] {
  return entries
    .filter((entry) => entry.route === 'POST /v1/chat/completions' || entry.route === 'POST /v1/messages')
    .slice(0, 6);
}

export function dispatchedLabel(trace: Trace | null | undefined): string {
  if (!trace || trace.truncated || !trace.dispatched_provider) return 'unknown';
  return `${shown(trace.dispatched_provider)} / ${shown(trace.dispatched_model)}`;
}

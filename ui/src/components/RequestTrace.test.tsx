import { render, screen, waitFor } from '@testing-library/react';
import { vi, test, expect, afterEach } from 'vitest';
import RequestTrace from './RequestTrace';
import { chatTraces, fallbackLabel, reportedLabel, selectedLabel } from './requestTraceLabels';

afterEach(() => { vi.unstubAllGlobals(); });

test('labels distinguish not applied, unknown, and provider-reported models', () => {
  expect(selectedLabel({ control_applied: false, selected_model: 'hidden' })).toBe('not applied');
  expect(selectedLabel({})).toBe('unknown');
  expect(selectedLabel({ control_applied: true, selected_model: 'grok-4.6' })).toBe('grok-4.6');
  expect(reportedLabel({ response_model: 'gpt-6.1-sol' })).toContain('not proof');
  expect(reportedLabel({})).toBe('not independently reported');
  expect(fallbackLabel({ fallback: false })).toBe('no');
  expect(fallbackLabel({ fallback: false, truncated: true })).toBe('unknown');
  expect(chatTraces([
    { route: 'GET /v1/models' },
    { route: 'POST /v1/chat/completions' },
    { route: 'POST /v1/messages' },
  ])).toHaveLength(2);
});

test('renders requested and selected models without inventing a conversation', async () => {
  vi.stubGlobal('fetch', vi.fn(() => Promise.resolve({
    ok: true,
    json: () => Promise.resolve({ entries: [{
      ts: '2026-11-13T22:00:00Z', route: 'POST /v1/chat/completions', status: 200, latency_ms: 12,
      trace: {
        request_id: 'abcdef1234567890', requested_model: 'rabbit-a', control_applied: true,
        selected_model: 'selected-b', dispatched_provider: 'chatgpt', dispatched_model: 'selected-b',
        response_model: null, fallback: false, conversation: 'private-chat',
      },
    }] }),
  })));
  render(<RequestTrace />);
  await waitFor(() => { expect(screen.getByText('rabbit-a')).toBeInTheDocument(); });
  expect(screen.getByText('selected-b')).toBeInTheDocument();
  expect(screen.getByText('chatgpt / selected-b')).toBeInTheDocument();
  expect(screen.getByText('not independently reported')).toBeInTheDocument();
  expect(screen.queryByText('private-chat')).not.toBeInTheDocument();
});

import { render, screen, fireEvent, waitFor } from '@testing-library/react';
import { vi, test, expect, afterEach } from 'vitest';
import RabbitModelControl from './RabbitModelControl';

vi.mock('../state/context', () => ({ useApp: () => ({
  status: { backends: [{ id: 'grok-build' }, { id: 'chatgpt' }] }, refresh: vi.fn(),
}) }));
afterEach(() => { vi.unstubAllGlobals(); });

test('provider changes refresh the model dropdown; apply reads saved state back', async () => {
  let saved = { backend: 'grok-build', model: 'grok-a', control_client_model: false };
  const fetcher = vi.fn((url: string, init?: RequestInit) => {
    if (init?.method === 'POST' && typeof init.body === 'string') saved = JSON.parse(init.body) as typeof saved;
    const body = url.includes('/dashboard/models')
      ? { models: [{ id: url.includes('chatgpt') ? 'chat-b' : 'grok-a' }] } : saved;
    return Promise.resolve({ ok: true, json: () => Promise.resolve(body) });
  });
  vi.stubGlobal('fetch', fetcher);
  render(<RabbitModelControl />);
  await screen.findByRole('option', { name: 'grok-a' });
  fireEvent.change(screen.getByLabelText('Rabbit provider'), { target: { value: 'chatgpt' } });
  await screen.findByRole('option', { name: 'chat-b' });
  expect(screen.queryByRole('option', { name: 'grok-a' })).not.toBeInTheDocument();
  fireEvent.change(screen.getByLabelText('Rabbit chat model'), { target: { value: 'chat-b' } });
  fireEvent.click(screen.getByRole('checkbox'));
  fireEvent.click(screen.getByRole('button', { name: 'Apply to Rabbit chat' }));
  await waitFor(() => { expect(screen.getByRole('status')).toHaveTextContent('Saved and read back: chatgpt / chat-b'); });
  expect(saved.control_client_model).toBe(true);
});

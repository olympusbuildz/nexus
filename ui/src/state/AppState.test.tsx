import { act, render, screen } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import type { DoorStatus, NexusApi } from '../api/types';
import { AppProvider } from './AppState';
import { useApp } from './context';

const STATUS: DoorStatus = { version: 't', activeBackend: 'codex', backends: [], uiApi: 1 };

describe('AppProvider polling', () => {
  afterEach(() => {
    vi.useRealTimers();
  });

  it('skips a 15s /health tick while the previous request is still in flight', async () => {
    vi.useFakeTimers();
    let finish: (s: DoorStatus) => void = () => undefined;
    const getStatus = vi.fn(
      () =>
        new Promise<DoorStatus>((resolve) => {
          finish = resolve;
        }),
    );
    const api: NexusApi = {
      mode: 'mock',
      getStatus,
      listModels: () => Promise.resolve([]),
      chat: () => Promise.reject(new Error('unused')),
      connect: () => Promise.reject(new Error('unused')),
      bench: () => Promise.resolve(null),
    };
    render(
      <AppProvider api={api}>
        <div />
      </AppProvider>,
    );
    expect(getStatus).toHaveBeenCalledTimes(1);
    act(() => {
      vi.advanceTimersByTime(45_000);
    });
    expect(getStatus).toHaveBeenCalledTimes(1);

    await act(async () => {
      finish(STATUS);
      await Promise.resolve();
      await Promise.resolve();
    });
    act(() => {
      vi.advanceTimersByTime(15_000);
    });
    expect(getStatus).toHaveBeenCalledTimes(2);
  });

  it('restores an explicitly selected runnable model after a reload', async () => {
    const api: NexusApi = {
      mode: 'mock',
      getStatus: () =>
        Promise.resolve({
          ...STATUS,
          backends: [{ id: 'codex', label: 'Codex', kind: 'cli', state: 'ready', hint: '', active: true }],
        }),
      listModels: () =>
        Promise.resolve([
          { id: 'gpt-5.6-terra', backend: 'codex', source: 'cli' },
          { id: 'gpt-5.6-luna', backend: 'codex', source: 'cli' },
        ]),
      chat: () => Promise.reject(new Error('unused')),
      connect: () => Promise.reject(new Error('unused')),
      bench: () => Promise.resolve(null),
    };

    const Probe = () => {
      const { selected, select } = useApp();
      return (
        <>
          <span>{selected?.model ?? 'none'}</span>
          <button
            type="button"
            onClick={() => {
              select({ backend: 'codex', model: 'gpt-5.6-luna' });
            }}
          >
            choose
          </button>
        </>
      );
    };

    const first = render(
      <AppProvider api={api}>
        <Probe />
      </AppProvider>,
    );
    expect(await screen.findByText('gpt-5.6-terra')).toBeInTheDocument();
    act(() => {
      screen.getByRole('button', { name: 'choose' }).click();
    });
    expect(screen.getByText('gpt-5.6-luna')).toBeInTheDocument();
    first.unmount();

    render(
      <AppProvider api={api}>
        <Probe />
      </AppProvider>,
    );
    expect(await screen.findByText('gpt-5.6-luna')).toBeInTheDocument();
  });
});

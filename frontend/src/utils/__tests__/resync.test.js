import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  DEFAULT_HIDDEN_THRESHOLD_MS,
  MIN_RESYNC_INTERVAL_MS,
  _resetResyncForTests,
  installVisibilityResync,
  registerResync,
  resyncAll,
} from '../resync';

const setHidden = (hidden) => {
  Object.defineProperty(document, 'hidden', {
    configurable: true,
    get: () => hidden,
  });
  document.dispatchEvent(new Event('visibilitychange'));
};

describe('resync registry', () => {
  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
    _resetResyncForTests();
  });
  afterEach(() => vi.useRealTimers());

  it('runs every registered resync', async () => {
    const a = vi.fn().mockResolvedValue();
    const b = vi.fn().mockResolvedValue();
    registerResync('a', a);
    registerResync('b', b);
    await resyncAll();
    expect(a).toHaveBeenCalledTimes(1);
    expect(b).toHaveBeenCalledTimes(1);
  });

  it('keeps running the others when one fails', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    const ok = vi.fn().mockResolvedValue();
    registerResync('bad', () => Promise.reject(new Error('boom')));
    registerResync('ok', ok);
    await expect(resyncAll()).resolves.toBeDefined();
    expect(ok).toHaveBeenCalled();
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });

  it('replaces a resync registered under the same name and can unregister', async () => {
    const first = vi.fn();
    const second = vi.fn();
    registerResync('x', first);
    const off = registerResync('x', second);
    await resyncAll({ force: true });
    expect(first).not.toHaveBeenCalled();
    expect(second).toHaveBeenCalledTimes(1);
    off();
    await resyncAll({ force: true });
    expect(second).toHaveBeenCalledTimes(1);
  });

  it('skips calls inside the minimum interval unless forced', async () => {
    const fn = vi.fn().mockResolvedValue();
    registerResync('a', fn);
    await resyncAll();
    await resyncAll();
    expect(fn).toHaveBeenCalledTimes(1);

    await resyncAll({ force: true });
    expect(fn).toHaveBeenCalledTimes(2);

    vi.advanceTimersByTime(MIN_RESYNC_INTERVAL_MS + 1);
    await resyncAll();
    expect(fn).toHaveBeenCalledTimes(3);
  });

  it('shares one run between concurrent calls', async () => {
    let release;
    const fn = vi.fn(() => new Promise((r) => (release = r)));
    registerResync('slow', fn);
    const p1 = resyncAll({ force: true });
    const p2 = resyncAll({ force: true });
    release();
    await Promise.all([p1, p2]);
    expect(fn).toHaveBeenCalledTimes(1);
  });
});

describe('installVisibilityResync', () => {
  let fn;
  let cleanup;

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(new Date('2026-01-01T00:00:00Z'));
    _resetResyncForTests();
    setHidden(false);
    fn = vi.fn().mockResolvedValue();
    registerResync('a', fn);
  });
  afterEach(() => {
    cleanup?.();
    vi.useRealTimers();
  });

  it('does not resync when the tab was hidden only briefly', () => {
    cleanup = installVisibilityResync();
    setHidden(true);
    vi.advanceTimersByTime(DEFAULT_HIDDEN_THRESHOLD_MS - 1000);
    setHidden(false);
    expect(fn).not.toHaveBeenCalled();
  });

  it('resyncs when the tab was hidden past the threshold', () => {
    cleanup = installVisibilityResync();
    setHidden(true);
    vi.advanceTimersByTime(DEFAULT_HIDDEN_THRESHOLD_MS + 1000);
    setHidden(false);
    expect(fn).toHaveBeenCalledTimes(1);
  });

  it('does not resync while the socket is not open', () => {
    cleanup = installVisibilityResync({ isSocketOpen: () => false });
    setHidden(true);
    vi.advanceTimersByTime(DEFAULT_HIDDEN_THRESHOLD_MS + 1000);
    setHidden(false);
    expect(fn).not.toHaveBeenCalled();
  });

  it('does not resync on becoming visible without a prior hide', () => {
    cleanup = installVisibilityResync();
    setHidden(false);
    expect(fn).not.toHaveBeenCalled();
  });

  it('stops listening after cleanup', () => {
    cleanup = installVisibilityResync({ hiddenThresholdMs: 0 });
    cleanup();
    setHidden(true);
    setHidden(false);
    expect(fn).not.toHaveBeenCalled();
  });
});

import { get } from '@vueuse/core';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import { HistoricalBalanceProcessingPhase } from '@/modules/core/messaging/types/status-types';
import { useHistoricalBalanceProcessingStore } from '@/modules/history/balances/use-historical-balance-processing-store';

describe('useHistoricalBalanceProcessingStore', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should start with no completed processing', () => {
    const store = useHistoricalBalanceProcessingStore();

    expect(get(store.historicalBalanceProcessingCompleted)).toBe(0);
    expect(get(store.processingRunning)).toBe(false);
    expect(get(store.processingFailed)).toBe(false);
  });

  it('should count every completed processing run and clear running, progress, and failure state', () => {
    const store = useHistoricalBalanceProcessingStore();

    store.notifyHistoricalBalanceProcessingProgressed(HistoricalBalanceProcessingPhase.BALANCES, { current: 4, total: 10 });
    expect(get(store.processingRunning)).toBe(true);
    expect(get(store.processingProgress)).toStrictEqual({ current: 4, total: 10 });

    store.notifyHistoricalBalanceProcessingCompleted();
    store.notifyHistoricalBalanceProcessingCompleted();

    expect(get(store.historicalBalanceProcessingCompleted)).toBe(2);
    expect(get(store.processingRunning)).toBe(false);
    expect(get(store.processingPhase)).toBeUndefined();
    expect(get(store.processingProgress)).toBeUndefined();
    expect(get(store.processingFailed)).toBe(false);
  });

  it('should record failure and clear progress when a processing run fails, then clear failure on next start', () => {
    const store = useHistoricalBalanceProcessingStore();

    store.notifyHistoricalBalanceProcessingStarted();
    store.notifyHistoricalBalanceProcessingProgressed(HistoricalBalanceProcessingPhase.COST_BASIS, { current: 2, total: 5 });
    store.notifyHistoricalBalanceProcessingFailed('db locked');

    expect(get(store.processingRunning)).toBe(false);
    expect(get(store.processingPhase)).toBeUndefined();
    expect(get(store.processingProgress)).toBeUndefined();
    expect(get(store.processingFailed)).toBe(true);
    expect(get(store.processingError)).toBe('db locked');
    expect(get(store.historicalBalanceProcessingFailed)).toBe(1);

    store.notifyHistoricalBalanceProcessingStarted();
    expect(get(store.processingRunning)).toBe(true);
    expect(get(store.processingFailed)).toBe(false);
    expect(get(store.processingError)).toBeUndefined();

    store.notifyHistoricalBalanceProcessingStopped();
    expect(get(store.processingRunning)).toBe(false);
  });

  it('should count completed current balance detections apart from processing runs', () => {
    const store = useHistoricalBalanceProcessingStore();

    store.notifyCurrentBalanceDetectionCompleted();

    expect(get(store.currentBalanceDetectionCompleted)).toBe(1);
    expect(get(store.historicalBalanceProcessingCompleted)).toBe(0);
  });
});

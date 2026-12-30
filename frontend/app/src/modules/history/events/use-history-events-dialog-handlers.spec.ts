import { withSetup } from '@test/utils/with-setup';
import { createPinia, setActivePinia } from 'pinia';
import { describe, expect, it, vi } from 'vitest';
import { useHistoryEventsDialogHandlers } from './use-history-events-dialog-handlers';
import '@test/i18n';

describe('useHistoryEventsDialogHandlers', () => {
  it('should refresh an imported transaction and only re-fetch on an explicit re-decode', async () => {
    setActivePinia(createPinia());
    const fetchDataAndLocations = vi.fn();
    const forceRedecodeEvmEvents = vi.fn();
    const { result: { onRedecodeTransaction, onTransactionAdded } } = withSetup(() => useHistoryEventsDialogHandlers({
      checkMissingEventsAndRedecode: vi.fn(),
      fetchDataAndLocations,
      forceRedecodeEvmEvents,
      redecodeAllEvents: vi.fn(),
      refreshTransactions: vi.fn(),
    }));
    const transaction = { location: 'base', txRef: '0xabc' };
    await onTransactionAdded?.(transaction);
    expect(fetchDataAndLocations).toHaveBeenCalledOnce();
    expect(forceRedecodeEvmEvents).not.toHaveBeenCalled();
    await onRedecodeTransaction?.(transaction);
    expect(forceRedecodeEvmEvents).toHaveBeenCalledExactlyOnceWith({ transactions: [transaction] });
  });
});

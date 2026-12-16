import type { AccountingHealth } from '@/modules/history/data-issues/schemas';
import type { DataIssueError } from '@/modules/history/data-issues/types';
import { set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { ref } from 'vue';

/**
 * Shared accounting health snapshot for the data issues page, summary bar, and side panel.
 * Async fetches live in `useDataIssuesHealth`; this store stays synchronous and state-only.
 */
export const useDataIssuesHealthStore = defineStore('history/data-issues-health', () => {
  const health = ref<AccountingHealth>();
  const checkedPass = ref<number>();
  /** The last health check failed, so a zero-issue list cannot affirm accounting health. */
  const healthFailed = ref<boolean>(false);
  const healthError = ref<DataIssueError>();

  function setHealth(snapshot: AccountingHealth, pass: number): void {
    set(checkedPass, pass);
    set(health, snapshot);
    set(healthFailed, false);
    set(healthError, undefined);
  }

  function markHealthFailed(error: DataIssueError): void {
    set(healthFailed, true);
    set(healthError, error);
  }

  return {
    checkedPass,
    health,
    healthError,
    healthFailed,
    markHealthFailed,
    setHealth,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useDataIssuesHealthStore, import.meta.hot));

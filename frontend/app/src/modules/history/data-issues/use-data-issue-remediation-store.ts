import { get, set } from '@vueuse/shared';
import { acceptHMRUpdate, defineStore } from 'pinia';
import { ref } from 'vue';

/**
 * State-only record of the periodic auto-remediation job.
 *
 * The websocket progress handler bumps the counter when a run finishes and the inbox reacts to
 * it: the list and its badge reload then, since that run is what resolves or re-states the issues.
 * A counter rather than a boolean, so two runs ending back to back both reload.
 */
export const useDataIssueRemediationStore = defineStore('history/data-issue-remediation', () => {
  const investigating = ref<number>();
  const investigationsCompleted = ref<number>(0);
  const remediationCompleted = ref<number>(0);

  function setInvestigation(issueId?: number): void {
    set(investigating, issueId);
  }

  /** A batch changes the evidence on existing issues, leaving counts and reports intact. */
  function notifyInvestigationsCompleted(): void {
    setInvestigation();
    set(investigationsCompleted, get(investigationsCompleted) + 1);
  }

  function notifyRemediationCompleted(): void {
    set(remediationCompleted, get(remediationCompleted) + 1);
  }

  return {
    investigating,
    investigationsCompleted,
    remediationCompleted,
    notifyInvestigationsCompleted,
    notifyRemediationCompleted,
    setInvestigation,
  };
});

if (import.meta.hot)
  import.meta.hot.accept(acceptHMRUpdate(useDataIssueRemediationStore, import.meta.hot));

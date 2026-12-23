import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import DataIssueSummaryBar from '@/modules/history/data-issues/components/DataIssueSummaryBar.vue';
import { IssueState } from '@/modules/history/data-issues/constants';
import { emptyCounts, type StateCounts } from '@/modules/history/data-issues/use-data-issues-inbox-store';
import { createRuiPlugin } from '@/plugins/rui';

function counts(overrides: Partial<StateCounts> = {}): StateCounts {
  return { ...emptyCounts(), ...overrides };
}

function createWrapper(props: {
  counts: StateCounts;
  activeStates: string[];
  confirmedActive?: boolean;
  confirmedCount?: number;
  failed?: boolean;
  ready?: boolean;
}): VueWrapper<InstanceType<typeof DataIssueSummaryBar>> {
  return mount(DataIssueSummaryBar, {
    global: {
      plugins: [createRuiPlugin({})],
    },
    props,
  });
}

describe('dataIssueSummaryBar', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should render one card per non-terminal summary state plus the confirmed card', () => {
    const wrapper = createWrapper({ activeStates: [], confirmedCount: 3, counts: counts() });

    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.OPEN}"]`).exists()).toBe(true);
    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.AUTO_REMEDIATING}"]`).exists()).toBe(true);
    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.UNRESOLVED}"]`).exists()).toBe(true);
    expect(wrapper.find('[data-testid=data-issue-summary-card][data-key="confirmed"]').text()).toContain('3');
    // generic resolved/dismissed states never get a card.
    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.RESOLVED}"]`).exists()).toBe(false);
  });

  it('should show the per-state counts', () => {
    const wrapper = createWrapper({ activeStates: [], counts: counts({ [IssueState.OPEN]: 4 }) });

    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.OPEN}"]`).text()).toContain('4');
  });

  it('should group the digits of large counts', () => {
    const wrapper = createWrapper({ activeStates: [], counts: counts({ [IssueState.OPEN]: 7182 }) });

    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.OPEN}"]`).text()).toContain('7,182');
  });

  it('should show a dash, not a zero, when the counts could not be loaded', () => {
    const wrapper = createWrapper({ activeStates: [], counts: counts({ [IssueState.UNRESOLVED]: 2 }), failed: true });

    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.OPEN}"]`).text()).toContain('-');
    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.UNRESOLVED}"]`).text()).toContain('2');
  });

  it('should mark a card active only when it is the single selected state', () => {
    const wrapper = createWrapper({ activeStates: [IssueState.OPEN], counts: counts() });

    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.OPEN}"]`).attributes('aria-pressed')).toBe('true');
    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.UNRESOLVED}"]`).attributes('aria-pressed')).toBe('false');
  });

  it('should not mark any card active when several states are selected', () => {
    const wrapper = createWrapper({ activeStates: [IssueState.OPEN, IssueState.UNRESOLVED], counts: counts() });

    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.OPEN}"]`).attributes('aria-pressed')).toBe('false');
  });

  it('should emit the state when a card is clicked', async () => {
    const wrapper = createWrapper({ activeStates: [], counts: counts() });

    await wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.UNRESOLVED}"]`).trigger('click');

    expect(wrapper.emitted('select')?.[0]).toStrictEqual([IssueState.UNRESOLVED]);
  });

  it('should offer triage only when at least one issue count is positive', async () => {
    const wrapper = createWrapper({ activeStates: [], confirmedCount: 2, counts: counts() });
    expect(wrapper.text()).not.toContain('ai_assistant.triage');
    await wrapper.setProps({ failed: true, ready: true });
    expect(wrapper.text()).not.toContain('ai_assistant.triage');
    expect(wrapper.text()).not.toContain('data_issues.summary.all_clear');

    for (const state of [IssueState.OPEN, IssueState.AUTO_REMEDIATING, IssueState.UNRESOLVED]) {
      await wrapper.setProps({ counts: counts({ [state]: 1 }) });
      expect(wrapper.text()).toContain('ai_assistant.triage');
    }
  });

  it('should show the all-clear hint only when ready and every summary count is zero', async () => {
    const wrapper = createWrapper({ activeStates: [], counts: counts(), ready: true });
    expect(wrapper.text()).toContain('data_issues.summary.all_clear');

    await wrapper.setProps({ counts: counts({ [IssueState.OPEN]: 1 }) });
    expect(wrapper.text()).not.toContain('data_issues.summary.all_clear');
  });

  it('should not claim all clear before history processing is ready', () => {
    const wrapper = createWrapper({ activeStates: [], counts: counts() });

    expect(wrapper.text()).not.toContain('data_issues.summary.all_clear');
  });

  it('should emit select-confirmed and mark only the confirmed card active when confirmedActive is true', async () => {
    const wrapper = createWrapper({ activeStates: [IssueState.OPEN], confirmedActive: true, confirmedCount: 2, counts: counts() });

    expect(wrapper.find('[data-testid=data-issue-summary-card][data-key="confirmed"]').attributes('aria-pressed')).toBe('true');
    expect(wrapper.find(`[data-testid=data-issue-summary-card][data-key="${IssueState.OPEN}"]`).attributes('aria-pressed')).toBe('false');

    await wrapper.find('[data-testid=data-issue-summary-card][data-key="confirmed"]').trigger('click');

    expect(wrapper.emitted('select-confirmed')).toHaveLength(1);
  });

  it('should not claim all clear when the counts could not be refreshed', () => {
    const wrapper = createWrapper({ activeStates: [], counts: counts(), failed: true, ready: true });

    expect(wrapper.text()).not.toContain('data_issues.summary.all_clear');
  });
});

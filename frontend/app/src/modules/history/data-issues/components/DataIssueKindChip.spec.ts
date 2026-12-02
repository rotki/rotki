import { RuiIconStub } from '@test/stubs/RuiIcon';
import { mount } from '@vue/test-utils';
import { describe, expect, it } from 'vitest';
import DataIssueKindChip from '@/modules/history/data-issues/components/DataIssueKindChip.vue';
import { IssueKind } from '@/modules/history/data-issues/constants';

describe('dataIssueKindChip', () => {
  it('should render translated label and kind icon for known issue kinds', () => {
    const wrapper = mount(DataIssueKindChip, {
      global: { stubs: { RuiIcon: RuiIconStub } },
      props: { kind: IssueKind.NEGATIVE_BALANCE },
    });

    expect(wrapper.get('[data-testid="data-issue-kind-chip"]').text()).toContain('data_issues.kind.negative_balance');
    expect(wrapper.get('.rui-icon').text()).toBe('lu-trending-down');
  });

  it('should render humanized label and fallback icon for unrecognized persisted kinds', () => {
    const wrapper = mount(DataIssueKindChip, {
      global: { stubs: { RuiIcon: RuiIconStub } },
      props: { kind: 'tracked_address_transfer' },
    });

    expect(wrapper.get('[data-testid="data-issue-kind-chip"]').text()).toContain('Tracked address transfer');
    expect(wrapper.get('.rui-icon').text()).toBe('lu-circle-alert');
  });
});

import type { StatusCounts } from '@/modules/history/reconciliation/schemas';
import { mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { beforeEach, describe, expect, it } from 'vitest';
import ReconciliationHeader from '@/modules/history/reconciliation/components/ReconciliationHeader.vue';
import { createRuiPlugin } from '@/plugins/rui';

function createWrapper(totals: Partial<StatusCounts>): VueWrapper<InstanceType<typeof ReconciliationHeader>> {
  return mount(ReconciliationHeader, {
    global: { plugins: [createRuiPlugin({})] },
    props: {
      lastComparedAt: null,
      totals: { blocked: 0, mismatch: 0, notCompared: 0, pending: 0, reconciled: 0, ...totals },
    },
  });
}

describe('reconciliation-header', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
  });

  it('should leave the blocked count out of the subline when the headline states it', () => {
    const wrapper = createWrapper({ blocked: 156, pending: 3672 });

    expect(wrapper.get('[data-testid="reconciliation-headline"]').text()).toContain('156');
    expect(wrapper.get('[data-testid="reconciliation-subline"]').text()).toBe('data_issues.reconciliation.subline.not_checked::3,672');
  });

  it('should keep the blocked count in the subline when the headline is about mismatches', () => {
    const wrapper = createWrapper({ blocked: 156, mismatch: 2 });

    expect(wrapper.get('[data-testid="reconciliation-subline"]').text()).toBe('data_issues.reconciliation.subline.blocked::156');
  });
});

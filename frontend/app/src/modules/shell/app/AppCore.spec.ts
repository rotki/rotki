import { bigNumberify } from '@rotki/common';
import { createMock } from '@test/utils/create-mock';
import { shallowMount } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import { useRoute } from 'vue-router';
import { useSessionAuthStore } from '@/modules/auth/use-session-auth-store';
import AppCore from '@/modules/shell/app/AppCore.vue';
import { useInterop } from '@/modules/shell/app/use-electron-interop';
import { useStatisticsStore } from '@/modules/statistics/use-statistics-store';

vi.mock('@/modules/statistics/init-graph', () => ({ initGraph: vi.fn() }));

describe('app tray updates', () => {
  it('should clear the previous trend without a baseline and stop updates on logout', async () => {
    setActivePinia(createPinia());
    const session = useSessionAuthStore();
    session.logged = true;
    const statistics = useStatisticsStore();
    const updateTray = vi.spyOn(useInterop(), 'updateTray');
    vi.mocked(useRoute).mockReturnValueOnce(createMock<ReturnType<typeof useRoute>>({ meta: {} }));
    shallowMount(AppCore);

    const times = [Math.floor(Date.now() / 1000) - 1];
    statistics.netValue = { data: [bigNumberify(100)], times };
    await nextTick();
    expect(updateTray).toHaveBeenLastCalledWith(expect.objectContaining({ up: false }));

    statistics.netValue = { data: [bigNumberify(0)], times };
    await nextTick();
    expect(updateTray).toHaveBeenLastCalledWith(expect.objectContaining({ percentage: '-', up: undefined }));

    session.logged = false;
    statistics.netValue = { data: [bigNumberify(50)], times };
    await nextTick();
    expect(updateTray).toHaveBeenCalledTimes(2);
  });
});

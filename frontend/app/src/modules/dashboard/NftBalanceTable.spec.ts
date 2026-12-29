import type { NativeActivitySpec, TaskOutcome } from '@/modules/task-center/use-native-task';
import { flushPromises, mount, RouterLinkStub } from '@vue/test-utils';
import { ok } from 'plainfp/result';
import { describe, expect, it, vi } from 'vitest';
import { ref } from 'vue';
import { nftMetadataActivity } from '@/modules/assets/assets.activity';
import NftBalanceTable from '@/modules/dashboard/NftBalanceTable.vue';

const { invalidateNftMetadata, fetchData, submitTask } = vi.hoisted(() => ({
  invalidateNftMetadata: vi.fn<(key: string) => void>(),
  fetchData: vi.fn<() => Promise<void>>(),
  submitTask: vi.fn<(spec: NativeActivitySpec<string>) => Promise<TaskOutcome<string>>>(),
}));

vi.mock('@/modules/assets/use-asset-info-cache', () => ({
  useAssetInfoCache: (): object => ({ invalidateNftMetadata }),
}));

vi.mock('@/modules/task-center/use-native-task', () => ({
  useNativeTask: (): object => ({ submitTask }),
}));

vi.mock('@/modules/balances/non-fungible/use-nft-data', () => ({
  useNftData: (): object => ({
    data: ['failed', 'missing', 'fetched', 'blocked', null].map(metadataStatus => ({ id: `_nft_0x1234_${metadataStatus}`, metadataStatus })),
    fetchData,
    found: ref<number>(5),
    refreshNonFungibleBalances: vi.fn<() => Promise<void>>(),
    sectionLoading: ref<boolean>(false),
  }),
}));

describe('modules/dashboard/NftBalanceTable', () => {
  it('should offer retry only on unavailable rows and refresh the selected NFT after recovery', async () => {
    const wrapper = mount(NftBalanceTable, {
      global: {
        stubs: {
          DashboardExpandableTable: { template: '<section><slot /></section>' },
          NftDetails: true,
          RouterLink: RouterLinkStub,
          RuiDataTable: {
            props: ['rows'],
            template: '<div><slot v-for="row in rows" name="item.name" :row="row" /></div>',
          },
          RuiTooltip: { template: '<div><slot name="activator" /><slot /></div>' },
        },
      },
    });
    await flushPromises();
    fetchData.mockClear();
    const buttons = wrapper.findAll('[data-testid=nft-retry-metadata]');
    expect(buttons).toHaveLength(2);
    expect(buttons[1].attributes('aria-label')).toBe('nft_gallery.retry_metadata');
    expect(wrapper.text()).toContain('nft_gallery.retry_metadata');
    const blocked = wrapper.getComponent(RouterLinkStub);
    expect(blocked.text()).toContain('nft_balance_table.metadata_blocked');
    expect(blocked.props('to')).toEqual({ name: '/nfts/', query: { collection: '0x1234' } });

    submitTask.mockResolvedValueOnce(ok('missing')).mockResolvedValueOnce(ok('fetched'));
    await buttons[0].trigger('click');
    await flushPromises();
    expect(submitTask).toHaveBeenCalledWith(expect.objectContaining({ id: nftMetadataActivity.id('_nft_0x1234_failed') }));
    expect(wrapper.get('[role=alert]').text()).toBe('nft_gallery.metadata_unavailable');
    expect(fetchData).not.toHaveBeenCalled();

    await buttons[1].trigger('click');
    await flushPromises();
    expect(invalidateNftMetadata).toHaveBeenCalledExactlyOnceWith('_nft_0x1234_missing');
    expect(fetchData).toHaveBeenCalledOnce();
  });
});

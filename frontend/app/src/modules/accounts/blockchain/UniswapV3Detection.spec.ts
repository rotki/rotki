import { server } from '@test/setup-files/server';
import { runSpecWith } from '@test/utils/mocks/native-task';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { http, HttpResponse } from 'msw';
import { err, ok } from 'plainfp/result';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { RefreshMode } from '@/modules/balances/types/refresh-mode';
import { Cancelled, TaskFailed } from '@/modules/core/tasks/task-result';
import UniswapV3Detection from './UniswapV3Detection.vue';

const address = '0x0000000000000000000000000000000000000123';
const button = '[data-testid=uniswap-v3-detect]';
const refresh = vi.fn<() => Promise<void>>();
const runTask = vi.fn();
const submitTask = vi.fn(runSpecWith(runTask));

vi.mock('@/modules/task-center/use-native-task', async () => ({
  ...await import('@/modules/core/tasks/task-result'),
  useNativeTask: (): { submitTask: typeof submitTask } => ({ submitTask }),
}));

vi.mock('@/modules/balances/use-blockchain-balances', () => ({
  useBlockchainBalances: (): { refreshBlockchainBalances: typeof refresh } => ({ refreshBlockchainBalances: refresh }),
}));

vi.mock('@/modules/core/common/use-supported-chains', () => ({
  useSupportedChains: (): { getChainName: (chain: string) => string } => ({ getChainName: (chain: string): string => chain }),
}));

vi.mock('@/modules/settings/general/disabled-chain-queries/use-disabled-chains', () => ({
  useDisabledChains: (): { isAddressExcluded: (chain: string) => boolean } => ({ isAddressExcluded: (chain: string): boolean => chain === 'optimism' }),
}));

function render(chains: string[], disabled = false): VueWrapper {
  return mount(UniswapV3Detection, {
    global: { stubs: { ChainIcon: true } },
    props: { address, chains, disabled },
  });
}

describe('modules/accounts/blockchain/UniswapV3Detection', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    runTask.mockReset();
  });

  it('should hide unsupported and excluded chains and disable the action during other scans', () => {
    expect(render(['gnosis', 'optimism']).find(button).exists()).toBe(false);
    expect(render(['base'], true).get(button).attributes('disabled')).toBeDefined();
  });

  it('should search only the selected account and chain and refresh their balances', async () => {
    const wrapper = render(['eth', 'base', 'optimism', 'gnosis']);
    let body: unknown;
    server.use(http.post(`${process.env.VITE_BACKEND_URL}/api/1/blockchains/base/uniswap/v3/positions/detect`, async ({ request }) => {
      body = await request.json();
      return HttpResponse.json({ message: '', result: { task_id: 23 } });
    }));
    runTask.mockResolvedValueOnce(ok({ count: 2 }));
    await wrapper.get(button).trigger('click');
    expect(submitTask).not.toHaveBeenCalled();
    expect(wrapper.findAll('[data-testid^=uniswap-v3-chain-]')).toHaveLength(2);
    await wrapper.get('[data-testid=uniswap-v3-chain-base]').trigger('click');
    await flushPromises();

    expect(submitTask).toHaveBeenCalledWith(expect.objectContaining({ id: `token-detection:base:${address}:uniswap-v3`, lane: 'detect:base' }));
    expect(await runTask.mock.calls[0][0]()).toEqual({ taskId: 23 });
    expect(body).toEqual({ address, async_query: true });
    expect(wrapper.get('[role=status]').text()).toContain('account_balances.detect_uniswap_v3.found');
    expect(refresh).toHaveBeenCalledExactlyOnceWith({ addresses: [address], blockchain: 'base' }, RefreshMode.USER);
  });

  it('should show progress and refresh even when no positions remain', async () => {
    const wrapper = render(['base']);
    let complete!: () => void;
    const promise = new Promise<ReturnType<typeof ok<{ count: number }>>>((resolve) => {
      complete = (): void => resolve(ok({ count: 0 }));
    });
    runTask.mockReturnValueOnce(promise);
    await wrapper.get(button).trigger('click');
    expect(wrapper.get('[role=status]').text()).toContain('account_balances.detect_uniswap_v3.searching');
    expect(wrapper.get(button).attributes('disabled')).toBeDefined();
    complete();
    await flushPromises();
    expect(wrapper.get('[role=status]').text()).toContain('account_balances.detect_uniswap_v3.empty');
    expect(refresh).toHaveBeenCalledOnce();
  });

  it('should show the failure inline, allow retry and clear feedback on cancellation', async () => {
    const wrapper = render(['base']);
    runTask.mockResolvedValueOnce(err(TaskFailed({ message: 'RPC timed out' })));
    await wrapper.get(button).trigger('click');
    await flushPromises();
    expect(wrapper.get('[role=alert]').text()).toBe('RPC timed out');

    runTask.mockResolvedValueOnce(err(Cancelled({ message: 'Cancelled' })));
    await wrapper.get(button).trigger('click');
    await flushPromises();
    expect(wrapper.find('[role=alert]').exists()).toBe(false);
    expect(wrapper.find('[role=status]').exists()).toBe(false);
    expect(refresh).not.toHaveBeenCalled();
  });
});

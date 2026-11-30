import type { AssetUpdateConflictResult } from '@/modules/assets/types';
import { EvmTokenKind } from '@rotki/common';
import { I18nTStub } from '@test/stubs/I18nT';
import { createMock } from '@test/utils/create-mock';
import { mount, type VueWrapper } from '@vue/test-utils';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick } from 'vue';
import AssetConflictStage from './AssetConflictStage.vue';
import '@test/i18n';

const copy = vi.fn();

vi.mock('@/modules/core/common/use-clipboard', () => ({
  useSharedClipboard: (): { copy: typeof copy } => ({ copy }),
}));

function conflict(identifier: string, localName: string, remoteName: string): AssetUpdateConflictResult {
  return {
    identifier,
    local: { identifier, isRebasing: false, name: localName, symbol: 'TKN' },
    remote: { identifier, isRebasing: false, name: remoteName, symbol: 'TKN' },
  };
}

const CONFLICTS = [conflict('eip155:1/erc20:0xa', 'Mine A', 'Token A'), conflict('eip155:1/erc20:0xb', 'Mine B', 'Token B')];

function mountStage(conflicts = CONFLICTS, options: { attachTo?: HTMLElement } = {}): VueWrapper<InstanceType<typeof AssetConflictStage>> {
  return mount(AssetConflictStage, {
    ...options,
    global: { stubs: { ConflictAssetIcon: true, DateDisplay: true, I18nT: I18nTStub } },
    props: { conflicts, version: 42 },
  });
}

async function choose(wrapper: VueWrapper, value: string): Promise<void> {
  await wrapper.get(`[data-testid=asset-conflicts-choice] input[value=${value}]`).setValue(true);
}

async function apply(wrapper: VueWrapper): Promise<void> {
  await wrapper.get('[data-testid=asset-conflicts-apply]').trigger('click');
}

describe('modules/auth/unlock-flow/AssetConflictStage', () => {
  it('should say how many assets conflict with which version', () => {
    expect(mountStage().get('[data-testid=stage-subtitle]').text()).toBe('unlock_flow.asset_update.conflicts.subtitle::2, 42');
  });

  it('should use the update for every asset unless told otherwise', async () => {
    const wrapper = mountStage();
    await apply(wrapper);

    expect(wrapper.emitted('resolve')).toEqual([[{ 'eip155:1/erc20:0xa': 'remote', 'eip155:1/erc20:0xb': 'remote' }]]);
  });

  it('should keep every local edit when chosen', async () => {
    const wrapper = mountStage();
    await choose(wrapper, 'local');
    await apply(wrapper);

    expect(wrapper.emitted('resolve')).toEqual([[{ 'eip155:1/erc20:0xa': 'local', 'eip155:1/erc20:0xb': 'local' }]]);
  });

  it('should list only the fields that differ when choosing per asset', async () => {
    const wrapper = mountStage();
    expect(wrapper.find('[data-testid=asset-conflicts-list]').exists()).toBe(false);

    await choose(wrapper, 'manual');
    const first = wrapper.findAll('[data-testid=asset-conflict]')[0];

    expect(first.text()).toContain('Token A (TKN)');
    expect(first.findAll('[data-testid=asset-conflict-field]').map(label => label.text())).toStrictEqual(['conflict_dialog.fields.name']);
  });

  it('should apply a per-asset choice and count it', async () => {
    const wrapper = mountStage();
    await choose(wrapper, 'manual');
    await wrapper.findAll('[data-testid=asset-conflict]')[1].get('[role=radio][data-side=local]').trigger('click');

    expect(wrapper.get('[data-testid=asset-conflicts-summary]').text()).toBe('unlock_flow.asset_update.conflicts.review.summary::1, 1');
    await apply(wrapper);

    expect(wrapper.emitted('resolve')).toEqual([[{ 'eip155:1/erc20:0xa': 'remote', 'eip155:1/erc20:0xb': 'local' }]]);
  });

  it('should pick a side with the keyboard and mark it checked', async () => {
    const wrapper = mountStage();
    await choose(wrapper, 'manual');
    const local = wrapper.get('[data-testid=asset-conflict] [role=radio][data-side=local]');
    await local.trigger('keydown', { key: 'Enter' });

    expect(local.attributes('aria-checked')).toBe('true');
    expect(wrapper.get('[data-testid=asset-conflict] [role=radio][data-side=remote]').attributes('aria-checked')).toBe('false');
  });

  it('should copy an address inside a column without picking that column', async () => {
    const identifier = 'eip155:1/erc20:0xa';
    const wrapper = mountStage([{
      identifier,
      local: { address: '0x1111111111111111111111111111111111111111', identifier, isRebasing: false, name: 'A' },
      remote: { address: '0x2222222222222222222222222222222222222222', identifier, isRebasing: false, name: 'A' },
    }]);
    await choose(wrapper, 'manual');
    const local = wrapper.get('[data-testid=asset-conflict] [role=radio][data-side=local]');
    await local.get('[data-testid=conflict-copy]').trigger('click');

    expect(copy).toHaveBeenCalledWith('0x1111111111111111111111111111111111111111');
    expect(local.attributes('aria-checked')).toBe('false');
  });

  it('should show the total, and how many match while searching', async () => {
    const many = Array.from({ length: 12 }, (_, index) => conflict(`eip155:1/erc20:0x${index}`, `Mine ${index}`, `Token ${index}`));
    const wrapper = mountStage(many);
    await choose(wrapper, 'manual');
    expect(wrapper.get('[data-testid=asset-conflicts-total]').text()).toBe('unlock_flow.asset_update.conflicts.review.total::12');

    await wrapper.get('[data-testid=asset-conflicts-search] input').setValue('token 1');
    expect(wrapper.get('[data-testid=asset-conflicts-total]').text()).toBe('unlock_flow.asset_update.conflicts.review.matching::3, 12');
  });

  it('should skip the update without resolving', async () => {
    const wrapper = mountStage();
    await wrapper.get('[data-testid=asset-conflicts-skip]').trigger('click');

    expect(wrapper.emitted('skip')).toHaveLength(1);
    expect(wrapper.emitted('resolve')).toBeUndefined();
  });

  it('should warn about an identifier that arrived twice', () => {
    const warning = mountStage([...CONFLICTS, CONFLICTS[0]]).get('[data-testid=asset-conflicts-duplicate]');

    expect(warning.get('strong').text()).toBe('eip155:1/erc20:0xa');
    expect(mountStage().find('[data-testid=asset-conflicts-duplicate]').exists()).toBe(false);
  });

  it('should list and count an identifier that arrived twice once', async () => {
    const wrapper = mountStage([...CONFLICTS, CONFLICTS[0]]);
    await choose(wrapper, 'manual');

    expect(wrapper.findAll('[data-testid=asset-conflict]')).toHaveLength(2);
    expect(wrapper.get('[data-testid=asset-conflicts-summary]').text()).toBe('unlock_flow.asset_update.conflicts.review.summary::0, 2');
  });

  it('should not list identical underlying tokens as a difference', async () => {
    const token = { address: '0x1', tokenKind: EvmTokenKind.ERC20, weight: '50' };
    const lp = conflict('eip155:1/erc20:0xc', 'Mine LP', 'LP');
    lp.local.underlyingTokens = [{ ...token }];
    lp.remote.underlyingTokens = [{ ...token }];
    const wrapper = mountStage([lp]);
    await choose(wrapper, 'manual');

    expect(wrapper.get('[data-testid=asset-conflict]').findAll('[data-testid=asset-conflict-field]').map(label => label.text())).toStrictEqual(['conflict_dialog.fields.name']);
  });

  describe('long lists', () => {
    const MANY = Array.from({ length: 45 }, (_, index) => conflict(`eip155:1/erc20:0x${index}`, `Mine ${index}`, `Token ${index}`));
    /** Every observer the stage made, with the elements each one watches. */
    let observers: { callback: IntersectionObserverCallback; targets: Set<Element> }[];

    beforeEach(() => {
      observers = [];
      vi.stubGlobal('IntersectionObserver', class {
        private readonly targets = new Set<Element>();

        constructor(callback: IntersectionObserverCallback) {
          observers.push({ callback, targets: this.targets });
        }

        observe(target: Element): void {
          this.targets.add(target);
        }

        disconnect(): void {
          this.targets.clear();
        }

        unobserve(target: Element): void {
          this.targets.delete(target);
        }
      });
    });

    afterEach(() => {
      vi.unstubAllGlobals();
    });

    /** Reports the element to the observers watching it, as near the viewport or far from it. */
    function report(target: Element, isIntersecting: boolean, height = 0): void {
      const entry: IntersectionObserverEntry = {
        boundingClientRect: DOMRectReadOnly.fromRect({ height }),
        intersectionRatio: isIntersecting ? 1 : 0,
        intersectionRect: DOMRectReadOnly.fromRect({}),
        isIntersecting,
        rootBounds: null,
        target,
        time: 0,
      };
      for (const { callback, targets } of observers) {
        if (targets.has(target))
          callback([entry], createMock<IntersectionObserver>());
      }
    }

    function reachEnd(wrapper: VueWrapper): void {
      report(wrapper.get('[data-testid=asset-conflicts-more]').element, true);
    }

    it('should render the rows in batches as the list scrolls', async () => {
      const wrapper = mountStage(MANY);
      await choose(wrapper, 'manual');
      expect(wrapper.findAll('[data-testid=asset-conflict]')).toHaveLength(20);

      reachEnd(wrapper);
      await nextTick();
      expect(wrapper.findAll('[data-testid=asset-conflict]')).toHaveLength(40);

      reachEnd(wrapper);
      await nextTick();
      expect(wrapper.findAll('[data-testid=asset-conflict]')).toHaveLength(45);
      expect(wrapper.find('[data-testid=asset-conflicts-more]').exists()).toBe(false);
    });

    it('should swap a row far from view for a placeholder of its height, and back', async () => {
      const wrapper = mountStage(MANY);
      await choose(wrapper, 'manual');
      const first = wrapper.get('[data-testid=asset-conflict]');
      expect(first.text()).toContain('Token 0');

      report(first.element, false, 184);
      await nextTick();
      expect(wrapper.findAll('[data-testid=asset-conflict]')).toHaveLength(19);
      const placeholder = wrapper.get('[data-testid=asset-conflict-placeholder]');
      expect(placeholder.attributes('style')).toBe('height: 184px;');

      report(placeholder.element, true);
      await nextTick();
      expect(wrapper.find('[data-testid=asset-conflict-placeholder]').exists()).toBe(false);
      expect(wrapper.findAll('[data-testid=asset-conflict]')).toHaveLength(20);
      expect(wrapper.get('[data-testid=asset-conflict]').text()).toContain('Token 0');
    });

    it('should keep a row that holds focus mounted when it scrolls away', async () => {
      const wrapper = mountStage(MANY, { attachTo: document.body });
      await choose(wrapper, 'manual');
      const first = wrapper.get('[data-testid=asset-conflict]');
      first.get<HTMLElement>('[role=radio][data-side=local]').element.focus();

      report(first.element, false, 184);
      await nextTick();
      expect(wrapper.find('[data-testid=asset-conflict-placeholder]').exists()).toBe(false);
      wrapper.unmount();
    });

    it('should keep the choice of a row that was swapped out', async () => {
      const wrapper = mountStage(MANY);
      await choose(wrapper, 'manual');
      await wrapper.get('[data-testid=asset-conflict] [role=radio][data-side=local]').trigger('click');
      const first = wrapper.get('[data-testid=asset-conflict]');

      report(first.element, false, 184);
      await nextTick();
      report(wrapper.get('[data-testid=asset-conflict-placeholder]').element, true);
      await nextTick();

      expect(wrapper.get('[data-testid=asset-conflict] [role=radio][data-side=local]').attributes('aria-checked')).toBe('true');
    });

    it('should still resolve the rows that have not rendered yet', async () => {
      const wrapper = mountStage(MANY);
      await choose(wrapper, 'manual');
      await apply(wrapper);

      expect(Object.keys(wrapper.emitted<[Record<string, string>]>('resolve')![0][0])).toHaveLength(45);
    });

    it('should find an asset by name, symbol or identifier', async () => {
      const wrapper = mountStage(MANY);
      await choose(wrapper, 'manual');
      await wrapper.get('[data-testid=asset-conflicts-search] input').setValue('token 42');

      expect(wrapper.findAll('[data-testid=asset-conflict]').map(row => row.text())).toStrictEqual([expect.stringContaining('Token 42 (TKN)')]);

      await wrapper.get('[data-testid=asset-conflicts-search] input').setValue('nothing like this');
      expect(wrapper.find('[data-testid=asset-conflicts-no-match]').exists()).toBe(true);
    });

    it('should not offer a search for a short list', async () => {
      const wrapper = mountStage();
      await choose(wrapper, 'manual');

      expect(wrapper.find('[data-testid=asset-conflicts-search]').exists()).toBe(false);
    });
  });

  it('should list underlying tokens by weight and mark the ones that changed', async () => {
    const kept = { address: '0x1', tokenKind: EvmTokenKind.ERC20, weight: '50' };
    const moved = { address: '0x2', tokenKind: EvmTokenKind.ERC20, weight: '50' };
    const lp = conflict('eip155:1/erc20:0xc', 'LP', 'LP');
    lp.local.underlyingTokens = [{ ...kept }, { ...moved }];
    lp.remote.underlyingTokens = [{ ...kept }, { ...moved, weight: '40' }];
    const wrapper = mountStage([lp]);
    await choose(wrapper, 'manual');

    const row = wrapper.get('[data-testid=asset-conflict]');
    expect(row.get('[data-testid=asset-conflict-field]').text()).toBe('conflict_dialog.fields.underlying_tokens');

    const tokens = (side: string): [string, string | undefined][] =>
      row.get(`[role=radio][data-side=${side}]`).findAll('li').map(item => [item.get('span').text(), item.attributes('data-changed')]);
    expect(tokens('local')).toStrictEqual([['conflict_dialog.token_weight::50', 'false'], ['conflict_dialog.token_weight::50', 'true']]);
    expect(tokens('remote')).toStrictEqual([['conflict_dialog.token_weight::50', 'false'], ['conflict_dialog.token_weight::40', 'true']]);
  });

  it('should keep the stage width when switching to choosing per asset', async () => {
    const wrapper = mountStage();
    const width = (): string => wrapper.get('[data-testid=asset-conflicts]').classes().join(' ');
    const before = width();
    await choose(wrapper, 'manual');

    expect(width()).toBe(before);
  });
});

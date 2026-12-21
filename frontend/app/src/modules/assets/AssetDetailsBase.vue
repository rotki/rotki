<script setup lang="ts">
import type { NftAsset } from '@/modules/assets/nfts';
import type { AssetActions, AssetDisplay, AssetResolution } from '@/modules/assets/types';
import { RuiButton, RuiIcon, RuiMenu } from '@rotki/ui-library';
import { startPromise } from '@shared/utils';
import { createReusableTemplate } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { omit } from 'es-toolkit';
import { computed, type HTMLAttributes, onBeforeUpdate, ref, shallowRef, useTemplateRef, type VNode, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import AssetDetailsMenuContent from '@/modules/assets/AssetDetailsMenuContent.vue';
import { useAssetInfoCache } from '@/modules/assets/use-asset-info-cache';
import { useAssetPageNavigation } from '@/modules/assets/use-asset-page-navigation';
import { useNftMediaSource } from '@/modules/balances/nft/use-nft-media';
import { useSetting } from '@/modules/settings/use-setting';
import AppImage from '@/modules/shell/components/AppImage.vue';
import AssetIcon from '@/modules/shell/components/AssetIcon.vue';
import ListItem from '@/modules/shell/components/ListItem.vue';

interface Props {
  asset: NftAsset;
  display?: AssetDisplay;
  actions?: AssetActions;
  resolution?: AssetResolution;
}

defineOptions({
  inheritAttrs: false,
});

const {
  actions,
  asset,
  display,
  resolution,
} = defineProps<Props & /* @vue-ignore */ Omit<HTMLAttributes, keyof Props>>();

const emit = defineEmits<{
  refresh: [];
}>();

/**
 * Read through the returned object: the list items render inside reusable templates, where
 * `$slots` resolves to the template's own (empty) slots, not this component's.
 */
const slots = defineSlots<{
  /** Takes the place of the asset's name on the second line, for a short status word. */
  'subtitle'?: () => VNode[];
  /** Goes after the symbol, for a short status word that pairs with `display.ring`. */
  'title-suffix'?: () => VNode[];
}>();

/**
 * Counts this component's re-renders, so the title notices a suffix slot that arrives later.
 *
 * @remarks
 * The list item renders inside the menu's activator slot, which does not re-render, and slots are
 * not reactive. A suffix added after the first render (a spam estimate that loads late) would never
 * show. Reading this counter in `TitleSuffix` gives the title a reactive dependency that changes
 * whenever the parent hands over new slots.
 */
const renders = shallowRef<number>(0);
onBeforeUpdate(() => {
  set(renders, get(renders) + 1);
});

/**
 * Renders the suffix slot through one stable component. The slot function itself is a new closure
 * on every parent render; used as a component it would remount the suffix each time, closing a
 * popover the user has open.
 */
function TitleSuffix(): VNode[] | undefined {
  return get(renders) >= 0 ? slots['title-suffix']?.() : undefined;
}

/** The subtitle slot, kept current the same way as {@link TitleSuffix}. */
function SubtitleSlot(): VNode[] | undefined {
  return get(renders) >= 0 ? slots.subtitle?.() : undefined;
}

const hasSubtitleSlot = computed<boolean>(() => get(renders) >= 0 && slots.subtitle !== undefined);

const { t } = useI18n({ useScope: 'global' });

const menuOpened = ref<boolean>(false);
const menuContentRef = useTemplateRef<InstanceType<typeof AssetDetailsMenuContent>>('menuContentRef');

const { isPending } = useAssetInfoCache();
const shouldShowAmount = useSetting('shouldShowAmount');
const loading = isPending(() => asset.identifier);

const { onMediaError, source: image } = useNftMediaSource(() => asset.imageUrl);

const dense = computed<boolean>(() => display?.dense ?? false);
const inline = computed<boolean>(() => display?.inline ?? false);
const iconOnly = computed<boolean>(() => display?.iconOnly ?? false);
const size = computed<string>(() => display?.size ?? '30px');
const optimizeForVirtualScroll = computed<boolean>(() => display?.optimizeForVirtualScroll ?? false);

const hideMenu = computed<boolean>(() => actions?.hideMenu ?? false);
const hideActions = computed<boolean>(() => actions?.hideActions ?? false);

const enableAssociation = computed<boolean>(() => resolution?.enableAssociation ?? true);
const isCollectionParent = computed<boolean>(() => resolution?.isCollectionParent ?? false);
const forceChain = computed<string | undefined>(() => resolution?.forceChain);

const showChain = computed<boolean>(() => !get(isCollectionParent));

/** An asset rotki has no symbol for shows its identifier, so its row is never only an icon. */
const title = computed<string>(() => (asset.isCustomAsset ? asset.name : asset.symbol) || asset.identifier);

/** Left out when it only repeats the title, as for ETH, whose name is its symbol. */
const subtitle = computed<string>(() => {
  const text = (asset.isCustomAsset ? asset.customAssetType : asset.name) ?? '';
  return text.toLowerCase() === get(title).toLowerCase() ? '' : text;
});

const { navigateToDetails } = useAssetPageNavigation(() => asset.identifier, () => get(isCollectionParent));

const [DefineImage, ReuseImage] = createReusableTemplate();
const [DefineTitle, ReuseTitle] = createReusableTemplate();
const [DefineActivator, ReuseActivator] = createReusableTemplate<{ attrs: Record<string, unknown> }>();

function openMenuHandler(event: MouseEvent): void {
  event.preventDefault();
  event.stopPropagation();
  set(menuOpened, !get(menuOpened));
}

function useContextMenu(attrs: Record<string, unknown>) {
  return {
    ...omit(attrs, ['onClick']),
    onClick: (): void => startPromise(navigateToDetails()),
    oncontextmenu: openMenuHandler,
  };
}

watch(menuOpened, (menuOpened) => {
  if (!menuOpened) {
    get(menuContentRef)?.setConfirm(false);
  }
});
</script>

<template>
  <DefineImage>
    <AppImage
      v-if="image"
      fit="contain"
      :size="size"
      :src="image"
      @error="onMediaError()"
    />
    <AssetIcon
      v-else
      :size="size"
      :identifier="asset.identifier"
      :resolution-options="{ associate: enableAssociation }"
      :show-chain="showChain"
      :force-chain="forceChain"
      :optimize-for-virtual-scroll="optimizeForVirtualScroll"
      :ring="display?.ring"
    />
  </DefineImage>
  <DefineTitle>
    <span class="flex items-baseline gap-1.5 min-w-0">
      <span class="truncate">{{ title }}</span>
      <TitleSuffix />
    </span>
  </DefineTitle>
  <DefineActivator #default="{ attrs }">
    <ReuseImage
      v-if="iconOnly"
      v-bind="{ ...$attrs, ...useContextMenu(attrs) }"
    />
    <div
      v-else
      class="w-max max-w-full min-w-0 flex items-center gap-1 cursor-pointer group"
    >
      <ListItem
        no-padding
        no-hover
        class="max-w-80"
        :class="inline ? 'py-0.5' : 'py-2'"
        v-bind="{ ...$attrs, ...useContextMenu(attrs) }"
        :size="dense ? 'sm' : 'md'"
        :inline="inline"
        :loading="loading"
        :blur-content="!shouldShowAmount"
        :title="title"
        :subtitle="subtitle"
      >
        <template #avatar>
          <ReuseImage />
        </template>
        <template #title>
          <ReuseTitle />
        </template>
        <template
          v-if="hasSubtitleSlot"
          #subtitle
        >
          <SubtitleSlot />
        </template>
      </ListItem>

      <RuiButton
        variant="text"
        icon
        size="sm"
        class="shrink-0 text-rui-text-secondary! transition-opacity opacity-0 group-hover:opacity-100 [tr:hover_&]:opacity-100 focus-visible:opacity-100 motion-reduce:transition-none"
        :class="{ 'opacity-100': menuOpened }"
        :aria-label="t('common.actions.more')"
        v-bind="attrs"
        @click.stop="openMenuHandler($event)"
      >
        <RuiIcon
          name="lu-ellipsis-vertical"
          :size="16"
        />
      </RuiButton>
    </div>
  </DefineActivator>
  <ReuseImage
    v-if="hideMenu && iconOnly"
    v-bind="$attrs"
  />
  <ListItem
    v-else-if="hideMenu"
    no-padding
    no-hover
    class="max-w-80"
    :class="inline ? 'py-0.5' : 'py-2'"
    v-bind="$attrs"
    :size="dense ? 'sm' : 'md'"
    :inline="inline"
    :loading="loading"
    :blur-content="!shouldShowAmount"
    :title="title"
    :subtitle="subtitle"
  >
    <template #avatar>
      <ReuseImage />
    </template>
    <template #title>
      <ReuseTitle />
    </template>
    <template
      v-if="hasSubtitleSlot"
      #subtitle
    >
      <SubtitleSlot />
    </template>
  </ListItem>
  <RuiMenu
    v-else
    :key="asset.identifier"
    v-model="menuOpened"
    lazy
    class="flex min-w-0"
    :class-names="{ menu: 'w-64 max-w-[90%]' }"
    :options="{ placement: 'bottom-start' }"
  >
    <template #activator="{ attrs }">
      <ReuseActivator :attrs="attrs" />
    </template>

    <AssetDetailsMenuContent
      ref="menuContentRef"
      :asset="asset"
      :icon-only="iconOnly"
      :hide-actions="hideActions"
      :is-collection-parent="isCollectionParent"
      @refresh="emit('refresh')"
    />
  </RuiMenu>
</template>

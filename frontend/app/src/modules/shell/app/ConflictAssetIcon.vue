<script setup lang="ts">
import { watchImmediate } from '@vueuse/core';
import { set } from '@vueuse/shared';
import { onScopeDispose, ref } from 'vue';
import { useBlockie } from '@/modules/accounts/use-blockie';
import { useAssetIconCheck } from '@/modules/assets/use-asset-icon-check';
import { useAssetsStore } from '@/modules/assets/use-assets-store';
import GeneratedIcon from '@/modules/shell/components/GeneratedIcon.vue';

/**
 * An asset icon that needs no session.
 *
 * @remarks
 * The asset conflicts show before the user is logged in, when the asset name lookup that
 * `AssetIcon` relies on answers 401. The icon service answers without a session, so this asks it
 * directly and falls back to the symbol, or to a blockie of the address when there is no symbol.
 */
const { address, identifier, size, symbol } = defineProps<{
  identifier: string;
  size: string;
  symbol?: string | null;
  /** Seeds the fallback blockie for a token known only by its address. */
  address?: string | null;
}>();

const { getAssetIconUrl } = useAssetsStore();
const { checkIfAssetExists } = useAssetIconCheck();
const { getBlockie } = useBlockie();

const found = ref<boolean>(false);
let controller: AbortController | undefined;

watchImmediate(() => identifier, async (current) => {
  controller?.abort();
  controller = new AbortController();
  set(found, false);
  set(found, await checkIfAssetExists(current, { abortController: controller }));
});

onScopeDispose(() => controller?.abort());
</script>

<template>
  <img
    v-if="found"
    :src="getAssetIconUrl(identifier)"
    :style="{ width: size, height: size }"
    class="shrink-0 object-contain"
    alt=""
    @error="found = false"
  />
  <GeneratedIcon
    v-else
    class="shrink-0"
    :size="size"
    :asset="symbol ?? ''"
    :identifier="identifier"
    :blockie="!symbol && address ? getBlockie(address) : undefined"
  />
</template>

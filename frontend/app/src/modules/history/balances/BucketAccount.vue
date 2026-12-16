<script setup lang="ts">
import { computed } from 'vue';
import { useSupportedChains } from '@/modules/core/common/use-supported-chains';
import HashLink from '@/modules/shell/components/HashLink.vue';

/**
 * The account a balance bucket belongs to, as compact text that follows the privacy settings.
 *
 * @remarks
 * Outside a chain the account is a name the user chose (`Kraken 1`), so it is neither shortened nor
 * scrambled. Without a location it is treated as an address, which is the private choice.
 */
const { account, location } = defineProps<{
  account: string;
  location?: string;
}>();

const { matchChain } = useSupportedChains();

const isNamedAccount = computed<boolean>(() => !!location && !matchChain(location));
</script>

<template>
  <HashLink
    :text="account"
    :location="location"
    display-mode="text"
    :no-scramble="isNamedAccount"
    :truncate-length="isNamedAccount ? 0 : 4"
    data-testid="bucket-account"
  />
</template>

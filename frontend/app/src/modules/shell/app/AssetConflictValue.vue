<script setup lang="ts">
import { EvmTokenKind, type UnderlyingToken } from '@rotki/common';
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import ConflictAssetIcon from '@/modules/shell/app/ConflictAssetIcon.vue';
import ConflictCopyText from '@/modules/shell/app/ConflictCopyText.vue';
import DateDisplay from '@/modules/shell/components/display/DateDisplay.vue';

type Value = string | number | boolean | null | UnderlyingToken[];

const { field, other, parent, value } = defineProps<{
  field: string;
  value?: Value;
  /** The same field on the other side, which marks the underlying tokens that changed. */
  other?: Value;
  /** The identifier of the asset the value belongs to, whose chain the underlying tokens share. */
  parent?: string;
}>();

const { t } = useI18n({ useScope: 'global' });

const DATE_FIELDS = new Set<string>(['started', 'ended']);

interface TokenRow {
  token: UnderlyingToken;
  /** The identifier the icon service knows the token by, when the parent names its chain. */
  identifier?: string;
  /** Whether the other side lacks this token at this weight and kind. */
  changed: boolean;
}

function sameToken(a: UnderlyingToken, b: UnderlyingToken): boolean {
  return a.address.toLowerCase() === b.address.toLowerCase();
}

/** `eip155:1` out of `eip155:1/erc20:0x...`, which the underlying tokens live on as well. */
const chainPrefix = computed<string | undefined>(() => {
  if (!parent?.startsWith('eip155:'))
    return undefined;
  const end = parent.indexOf('/');
  return end === -1 ? undefined : parent.slice(0, end);
});

const date = computed<number | undefined>(() => (DATE_FIELDS.has(field) && typeof value === 'number' ? value : undefined));
const address = computed<string | undefined>(() => (field === 'address' && typeof value === 'string' ? value : undefined));

const tokens = computed<TokenRow[] | undefined>(() => {
  if (!Array.isArray(value) || value.length === 0)
    return undefined;
  const others = Array.isArray(other) ? other : [];
  const prefix = get(chainPrefix);
  return value.map(token => ({
    changed: !others.some(candidate => sameToken(candidate, token) && candidate.weight === token.weight && candidate.tokenKind === token.tokenKind),
    identifier: prefix ? `${prefix}/${token.tokenKind}:${token.address}` : undefined,
    token,
  }));
});

const numeric = computed<boolean>(() => typeof value === 'number');

/** A date, address or list field without a usable value reads as not set, like a missing one. */
const empty = computed<boolean>(() => {
  if (DATE_FIELDS.has(field) || field === 'address' || Array.isArray(value))
    return true;
  return value === undefined || value === null || value === '';
});
</script>

<template>
  <DateDisplay
    v-if="date"
    class="tabular-nums"
    :timestamp="date"
    no-time
  />
  <ConflictCopyText
    v-else-if="address"
    :text="address"
  />
  <ul
    v-else-if="tokens"
    class="flex flex-col gap-1 m-0 p-0 list-none"
  >
    <li
      v-for="row in tokens"
      :key="row.token.address"
      class="flex items-center gap-1.5 min-w-0"
      :class="{ 'opacity-60': !row.changed }"
      :data-changed="row.changed"
    >
      <span class="w-9 shrink-0 text-right tabular-nums">
        {{ t('conflict_dialog.token_weight', { weight: row.token.weight }) }}
      </span>
      <ConflictAssetIcon
        v-if="row.identifier"
        :identifier="row.identifier"
        :address="row.token.address"
        size="16px"
      />
      <ConflictCopyText :text="row.token.address" />
      <span
        v-if="row.token.tokenKind !== EvmTokenKind.ERC20"
        class="text-caption text-rui-text-secondary uppercase"
      >
        {{ row.token.tokenKind }}
      </span>
    </li>
  </ul>
  <span
    v-else-if="empty"
    class="italic text-rui-text-disabled"
  >
    {{ t('conflict_dialog.not_set') }}
  </span>
  <span
    v-else
    class="break-words"
    :class="{ 'tabular-nums': numeric }"
  >
    {{ value }}
  </span>
</template>

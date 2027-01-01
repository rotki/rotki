<script setup lang="ts">
import { RuiIcon } from '@rotki/ui-library';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { McpPrivacyMode, type McpPrivacyMode as Mode } from '@/modules/settings/types/mcp';
import { type SampleValue, swapSample } from './mcp-privacy-samples';

const { mode } = defineProps<{ mode: Mode }>();

const { t } = useI18n({ useScope: 'global' });

interface ComparisonRow {
  label: string;
  source: string;
  shared: SampleValue;
}

const original = swapSample(McpPrivacyMode.RAW);
const rows = computed<ComparisonRow[]>(() => {
  const shared = swapSample(mode);
  return [
    {
      label: t('backend_settings.settings.mcp_server.privacy_mode.example.address'),
      shared: shared.address,
      source: original.address.text,
    },
    {
      label: t('backend_settings.settings.mcp_server.privacy_mode.example.transaction'),
      shared: shared.transaction,
      source: original.transaction.text,
    },
    {
      label: t('backend_settings.settings.mcp_server.privacy_mode.example.description'),
      shared: shared.description,
      source: original.description.text,
    },
    {
      label: t('backend_settings.settings.mcp_server.privacy_mode.example.note'),
      shared: shared.note,
      source: original.note.text,
    },
  ];
});
</script>

<template>
  <div
    class="overflow-hidden rounded-xl border border-default bg-rui-surface"
    data-testid="mcp-comparison"
  >
    <div class="flex flex-wrap items-center justify-between gap-2 border-b border-default px-5 py-4">
      <h3 class="font-medium">
        {{ t('backend_settings.settings.mcp_server.privacy_mode.example.title') }}
      </h3>
      <span class="text-sm text-rui-text-secondary">
        {{ t('backend_settings.settings.mcp_server.privacy_mode.example.amount', { amount: '1.25 ETH', chain: 'Ethereum' }) }}
      </span>
    </div>
    <div
      class="grid grid-cols-2 text-sm"
      aria-live="polite"
    >
      <div class="px-5 pt-4 font-medium">
        {{ t('backend_settings.settings.mcp_server.privacy_mode.example.original') }}
      </div>
      <div class="flex items-center gap-2 bg-rui-primary/5 px-5 pt-4 font-medium">
        <RuiIcon
          name="lu-bot"
          size="18"
        />
        {{ t('backend_settings.settings.mcp_server.privacy_mode.example.assistant') }}
      </div>
      <template
        v-for="row in rows"
        :key="row.label"
      >
        <div class="min-w-0 px-5 py-2.5">
          <div class="text-xs text-rui-text-secondary">
            {{ row.label }}
          </div>
          <div class="mt-1 wrap-anywhere">
            {{ row.source }}
          </div>
        </div>
        <div
          class="flex min-w-0 items-baseline gap-1.5 bg-rui-primary/5 px-5 pt-7.5 pb-2.5"
          data-testid="mcp-shared-value"
        >
          <RuiIcon
            v-if="row.shared.kind !== 'plain'"
            class="shrink-0 self-start mt-0.5 text-rui-text-secondary"
            name="lu-lock-keyhole"
            size="14"
          />
          <span
            class="wrap-anywhere"
            :class="{ 'font-mono text-xs/5': row.shared.kind === 'hash' }"
          >
            {{ row.shared.kind === 'redacted' ? t('backend_settings.settings.mcp_server.privacy_mode.example.hidden') : row.shared.text }}
          </span>
        </div>
      </template>
    </div>
  </div>
</template>

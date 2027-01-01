<script setup lang="ts">
import { get } from '@vueuse/shared';
import { computed } from 'vue';
import { useI18n } from 'vue-i18n';
import { type McpPrivacyMode, McpPrivacyMode as PrivacyMode } from '@/modules/settings/types/mcp';
import { commonRows, modeRows, type PreviewRow, type PreviewValue } from './mcp-privacy-samples';

const { mode } = defineProps<{
  mode: McpPrivacyMode;
}>();

const { t } = useI18n({ useScope: 'global' });

/** A row flattened to the column order the table renders, so each cell binds to a narrowable alias. */
interface PreviewLine {
  readonly field: string;
  readonly cells: readonly (PreviewValue | undefined)[];
}

function toLines(rows: PreviewRow[]): PreviewLine[] {
  return rows.map(({ deposit, field, swap }) => ({ cells: [swap, deposit], field }));
}

// The split is the point: what every mode sends, then what the chosen mode decides.
const groups = computed<{ label: string; lines: PreviewLine[] }[]>(() => [
  {
    label: t('backend_settings.settings.mcp_server.privacy_mode.preview.group_always'),
    lines: toLines(commonRows),
  },
  {
    label: t('backend_settings.settings.mcp_server.privacy_mode.preview.group_affected'),
    lines: toLines(modeRows(mode)),
  },
]);

const footers = computed<Record<McpPrivacyMode, string>>(() => ({
  [PrivacyMode.BALANCED]: t('backend_settings.settings.mcp_server.privacy_mode.preview.footer.balanced'),
  [PrivacyMode.RAW]: t('backend_settings.settings.mcp_server.privacy_mode.preview.footer.raw'),
  [PrivacyMode.STRICT]: t('backend_settings.settings.mcp_server.privacy_mode.preview.footer.strict'),
}));
const footer = computed<string>(() => get(footers)[mode]);
</script>

<template>
  <div class="overflow-hidden rounded-lg border border-default bg-rui-grey-50 dark:bg-rui-grey-900">
    <div class="overflow-x-auto">
      <table class="w-full min-w-150 table-fixed text-left font-mono text-xs">
        <colgroup>
          <col class="w-46" />
          <col />
          <col />
        </colgroup>
        <thead class="text-rui-text-secondary">
          <tr class="border-b border-default">
            <th
              scope="col"
              class="px-4 py-2 font-medium"
            >
              {{ t('backend_settings.settings.mcp_server.privacy_mode.preview.field') }}
            </th>
            <th
              scope="col"
              class="px-4 py-2 font-medium"
            >
              {{ t('backend_settings.settings.mcp_server.privacy_mode.preview.swap') }}
            </th>
            <th
              scope="col"
              class="px-4 py-2 font-medium"
            >
              {{ t('backend_settings.settings.mcp_server.privacy_mode.preview.deposit') }}
            </th>
          </tr>
        </thead>
        <tbody
          v-for="group in groups"
          :key="group.label"
        >
          <tr>
            <td
              colspan="3"
              class="border-b border-default px-4 pb-1 pt-3 font-sans text-caption-2 font-medium uppercase tracking-wider text-rui-text-secondary"
            >
              {{ group.label }}
            </td>
          </tr>
          <tr
            v-for="line in group.lines"
            :key="line.field"
            class="h-9 border-b border-default last:border-b-0"
          >
            <th
              scope="row"
              class="whitespace-nowrap px-4 align-middle font-medium text-rui-text-secondary"
            >
              {{ line.field }}
            </th>
            <td
              v-for="(value, index) in line.cells"
              :key="index"
              class="wrap-anywhere px-4 py-1.5 align-middle"
            >
              <span
                v-if="!value"
                class="italic text-rui-text-secondary"
              >
                {{ t('backend_settings.settings.mcp_server.privacy_mode.preview.not_set') }}
              </span>
              <span
                v-else-if="value.kind === 'absent'"
                class="italic text-rui-text-secondary"
              >
                {{ t('backend_settings.settings.mcp_server.privacy_mode.preview.not_sent') }}
              </span>
              <span
                v-else
                class="flex flex-col items-start gap-1"
              >
                <span
                  v-if="value.kind !== 'plain'"
                  class="rounded-sm bg-rui-grey-200 px-1.5 py-0.5 text-rui-text dark:bg-rui-grey-800"
                >
                  {{ value.text }}
                </span>
                <span v-else>{{ value.text }}</span>
                <span
                  v-if="value.kind !== 'hash' && value.flag"
                  class="text-rui-success"
                >
                  {{ value.flag }}
                </span>
              </span>
            </td>
          </tr>
        </tbody>
      </table>
    </div>
    <p class="min-h-16 border-t border-default px-4 py-3 font-sans text-sm text-rui-text-secondary">
      {{ footer }}
    </p>
  </div>
</template>

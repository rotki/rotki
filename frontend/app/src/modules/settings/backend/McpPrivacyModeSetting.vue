<script setup lang="ts">
import { RuiAccordion, RuiAccordions, RuiAlert, RuiButton, RuiIcon, type RuiIcons } from '@rotki/ui-library';
import { useTimeoutFn } from '@vueuse/core';
import { get, set } from '@vueuse/shared';
import { computed, ref, useId, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { anchorId } from '@/modules/settings/settings-actions';
import { useSettingsWriter } from '@/modules/settings/settings-writer';
import { McpPrivacyMode, type McpPrivacyMode as Mode } from '@/modules/settings/types/mcp';
import { useSetting } from '@/modules/settings/use-setting';
import McpPrivacyComparison from './McpPrivacyComparison.vue';
import McpPrivacyPreview from './McpPrivacyPreview.vue';

const { t } = useI18n({ useScope: 'global' });
const groupName = useId();
const draft = ref<Mode>();
const pending = ref<boolean>(false);
const error = ref<string>();
const saved = ref<boolean>(false);

const active = useSetting('mcpPrivacyMode');
const { write } = useSettingsWriter();
const { start: hideSaved } = useTimeoutFn(() => set(saved, false), 4000, { immediate: false });

interface PrivacyModeOption {
  description: string;
  icon: RuiIcons;
  title: string;
}

const options = computed<Record<Mode, PrivacyModeOption>>(() => ({
  [McpPrivacyMode.STRICT]: {
    description: t('backend_settings.settings.mcp_server.privacy_mode.strict.description'),
    icon: 'lu-shield-check',
    title: t('backend_settings.settings.mcp_server.privacy_mode.strict.title'),
  },
  [McpPrivacyMode.BALANCED]: {
    description: t('backend_settings.settings.mcp_server.privacy_mode.balanced.description'),
    icon: 'lu-scale',
    title: t('backend_settings.settings.mcp_server.privacy_mode.balanced.title'),
  },
  [McpPrivacyMode.RAW]: {
    description: t('backend_settings.settings.mcp_server.privacy_mode.raw.description'),
    icon: 'lu-shield-off',
    title: t('backend_settings.settings.mcp_server.privacy_mode.raw.title'),
  },
}));

const preview = computed<Mode>(() => get(draft) ?? get(active));
const changed = computed<boolean>(() => get(preview) !== get(active));

function select(mode: Mode): void {
  set(draft, mode === get(active) ? undefined : mode);
  set(error, undefined);
  set(saved, false);
}

async function apply(): Promise<void> {
  if (!get(changed) || get(pending))
    return;

  set(pending, true);
  set(error, undefined);
  const result = await write('mcpPrivacyMode', get(preview));
  set(pending, false);
  if (!result.success) {
    set(error, result.message);
    return;
  }

  set(draft, undefined);
  set(saved, true);
  hideSaved();
}

watch(active, () => {
  set(draft, undefined);
  set(error, undefined);
});
</script>

<template>
  <section
    :id="anchorId('mcpPrivacyMode')"
    class="mx-auto flex w-full max-w-6xl flex-col gap-5"
  >
    <div class="grid items-start gap-6 lg:grid-cols-5 lg:gap-10">
      <div class="flex flex-col gap-4 lg:col-span-2">
        <div>
          <div class="flex flex-wrap items-center justify-between gap-2">
            <h2 class="text-h6 font-semibold">
              {{ t('backend_settings.settings.mcp_server.privacy_mode.label') }}
            </h2>
            <span
              role="status"
              class="text-sm text-rui-success"
            >
              <template v-if="saved">
                {{ t('backend_settings.settings.mcp_server.privacy_mode.success') }}
              </template>
            </span>
          </div>
          <p class="mt-1 text-sm text-rui-text-secondary">
            {{ t('backend_settings.settings.mcp_server.privacy_mode.hint') }}
          </p>
        </div>

        <fieldset
          data-testid="mcp-privacy-mode"
          class="flex min-w-0 flex-col gap-2"
          :aria-label="t('backend_settings.settings.mcp_server.privacy_mode.label')"
          :disabled="pending"
        >
          <label
            v-for="(option, mode) in options"
            :key="mode"
            class="grid cursor-pointer grid-cols-[auto_1fr_auto] items-center gap-x-3 gap-y-1 rounded-xl border px-4 py-3 text-sm has-focus-visible:focus-ring has-disabled:cursor-wait"
            :class="preview === mode ? 'border-rui-primary bg-rui-primary/5' : 'border-default bg-rui-surface hover:bg-rui-grey-100 dark:hover:bg-rui-grey-900'"
          >
            <input
              type="radio"
              class="sr-only"
              :value="mode"
              :name="groupName"
              :checked="preview === mode"
              @change="select(mode)"
            />
            <RuiIcon
              :name="option.icon"
              :class="preview === mode ? 'text-rui-primary dark:text-rui-primary-lighter' : 'text-rui-text-secondary'"
              size="20"
            />
            <span class="flex flex-wrap items-center gap-x-2 font-medium">
              {{ option.title }}
              <span
                v-if="mode === McpPrivacyMode.BALANCED"
                class="text-xs font-normal text-rui-text-secondary"
              >
                {{ t('backend_settings.settings.mcp_server.privacy_mode.default') }}
              </span>
            </span>
            <span
              v-if="active === mode"
              class="flex items-center gap-1 text-xs"
              data-testid="mcp-active-mode"
            >
              <RuiIcon
                name="lu-check"
                size="14"
              />
              {{ t('backend_settings.settings.mcp_server.privacy_mode.active') }}
            </span>
            <span
              v-else-if="preview === mode"
              class="text-xs font-medium"
            >
              {{ t('backend_settings.settings.mcp_server.privacy_mode.previewing') }}
            </span>
            <span class="col-span-2 col-start-2 text-rui-text-secondary">{{ option.description }}</span>
          </label>
        </fieldset>
      </div>
      <McpPrivacyComparison
        class="lg:col-span-3"
        :mode="preview"
      />
    </div>

    <RuiAlert
      v-if="error !== undefined"
      type="error"
    >
      {{ t('backend_settings.settings.mcp_server.privacy_mode.error', { message: error }) }}
    </RuiAlert>
    <div
      v-if="changed || active === McpPrivacyMode.RAW"
      class="flex flex-col gap-4 md:flex-row md:items-center"
    >
      <RuiAlert
        v-if="preview === McpPrivacyMode.RAW || active === McpPrivacyMode.RAW"
        class="flex-1"
        type="warning"
      >
        <strong>{{ t('backend_settings.settings.mcp_server.privacy_mode.raw_warning.title') }}</strong>
        {{ t('backend_settings.settings.mcp_server.privacy_mode.raw_warning.description') }}
      </RuiAlert>
      <span
        v-else
        class="flex-1 text-sm text-rui-text-secondary"
      >
        {{ t('backend_settings.settings.mcp_server.privacy_mode.reload') }}
      </span>
      <div
        v-if="changed"
        class="flex flex-wrap items-center justify-end gap-3"
      >
        <RuiButton
          data-testid="mcp-cancel"
          variant="text"
          :disabled="pending"
          @click="select(active)"
        >
          {{ t('common.actions.cancel') }}
        </RuiButton>
        <RuiButton
          data-testid="mcp-apply"
          :color="preview === McpPrivacyMode.RAW ? 'warning' : 'primary'"
          :loading="pending"
          :disabled="pending"
          @click="apply()"
        >
          {{ t('backend_settings.settings.mcp_server.privacy_mode.apply', { mode: options[preview].title }) }}
        </RuiButton>
      </div>
    </div>

    <RuiAccordions>
      <RuiAccordion
        data-testid="mcp-preview"
        :class-names="{ header: 'py-2 text-sm font-medium' }"
      >
        <template #header>
          {{ t('backend_settings.settings.mcp_server.privacy_mode.preview.title', { mode: options[preview].title }) }}
        </template>
        <McpPrivacyPreview :mode="preview" />
      </RuiAccordion>
    </RuiAccordions>
  </section>
</template>

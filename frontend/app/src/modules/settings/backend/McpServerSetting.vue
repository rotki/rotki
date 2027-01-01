<script setup lang="ts">
import type { McpToken } from '@/modules/settings/types/mcp';
import { RuiAlert, RuiButton, RuiChip, RuiIcon, RuiSwitch } from '@rotki/ui-library';
import { externalLinks } from '@shared/external-links';
import { StarlingServiceStatus } from '@shared/ipc';
import { StarlingService } from '@shared/starling/starling-protocol';
import { startPromise } from '@shared/utils';
import { get, set } from '@vueuse/shared';
import { computed, onBeforeMount, ref, watch } from 'vue';
import { useI18n } from 'vue-i18n';
import { getErrorMessage } from '@/modules/core/common/logging/error-handling';
import { useControl } from '@/modules/core/control/use-control';
import { PremiumFeature, useFeatureAccess } from '@/modules/premium/use-feature-access';
import { useMcpApi } from '@/modules/settings/api/use-mcp-api';
import { anchorId } from '@/modules/settings/settings-actions';
import { useInterop } from '@/modules/shell/app/use-electron-interop';
import GetPremiumPlaceholder from '@/modules/shell/components/GetPremiumPlaceholder.vue';
import McpAssistantSetup from './McpAssistantSetup.vue';
import McpCopyButton from './McpCopyButton.vue';
import McpPrivacyModeSetting from './McpPrivacyModeSetting.vue';
import { useMcpServerState } from './use-mcp-server-state';

const { t } = useI18n({ useScope: 'global' });
const isDocker = import.meta.env.VITE_DOCKER === 'true';

const { getMcpServerStatus, isPackaged } = useInterop();
const { available, probe, serviceInfo, setServiceAutostart, setServiceRunning } = useControl();
const { generateMcpToken } = useMcpApi();
const { allowed: mcpAllowed, minimumTier: mcpMinimumTier, premium } = useFeatureAccess(PremiumFeature.MCP);

const setupOpen = ref<boolean>(isDocker);
const state = ref<StarlingServiceStatus>();
const autoStart = ref<boolean>(false);
const serverError = ref<string>();
const loading = ref<boolean>(true);
const token = ref<McpToken>();
const tokenError = ref<string>();
const tokenVisible = ref<boolean>(false);
const mcpServerState = useMcpServerState();

const transitioningStates: ReadonlySet<StarlingServiceStatus> = new Set([
  StarlingServiceStatus.RESTARTING,
  StarlingServiceStatus.SPAWNING,
  StarlingServiceStatus.STOPPING,
  StarlingServiceStatus.WAITING_READY,
]);

/**
 * The address an MCP client connects to.
 *
 * @remarks
 * Docker reaches MCP through the proxy on this page's own origin, so it is known up front. The
 * desktop binds it on loopback, and only Electron knows which address it settled on, so that one
 * stays empty until {@link loadStatus} asks.
 */
const endpoint = ref<string>(isDocker ? `${window.location.origin}/mcp` : '');

const isRunning = computed<boolean>(() => get(state) === StarlingServiceStatus.READY);
const tokenDisplay = computed<string>(() => (
  get(tokenVisible) ? get(token)?.accessToken ?? '' : '••••••••••••••••'
));
const tokenVisibilityLabel = computed<string>(() => (
  get(tokenVisible)
    ? t('backend_settings.settings.mcp_server.hide_token')
    : t('backend_settings.settings.mcp_server.reveal_token')
));
const statusLabels = computed<Record<StarlingServiceStatus, string>>(() => ({
  [StarlingServiceStatus.DEGRADED]: t('backend_settings.settings.mcp_server.status.failed'),
  [StarlingServiceStatus.FAILED]: t('backend_settings.settings.mcp_server.status.failed'),
  [StarlingServiceStatus.IDLE]: t('backend_settings.settings.mcp_server.status.stopped'),
  [StarlingServiceStatus.READY]: t('backend_settings.settings.mcp_server.status.running'),
  [StarlingServiceStatus.RESTARTING]: t('backend_settings.settings.mcp_server.status.starting'),
  [StarlingServiceStatus.SPAWNING]: t('backend_settings.settings.mcp_server.status.starting'),
  [StarlingServiceStatus.STOPPED]: t('backend_settings.settings.mcp_server.status.stopped'),
  [StarlingServiceStatus.STOPPING]: t('backend_settings.settings.mcp_server.status.stopping'),
  [StarlingServiceStatus.UNAVAILABLE]: t('backend_settings.settings.mcp_server.status.unavailable'),
  [StarlingServiceStatus.WAITING_READY]: t('backend_settings.settings.mcp_server.status.starting'),
}));
const isLifecycleDisabled = computed<boolean>(() => {
  const current = get(state);
  return current === undefined
    || current === StarlingServiceStatus.UNAVAILABLE
    || transitioningStates.has(current);
});
/**
 * Whether the auto-start preference can be written right now.
 *
 * @remarks
 * A preference is settable mid-transition, unlike start and stop, but not when the supervisor does
 * not manage MCP at all: it refuses the write, and the user is shown its raw "invalid service".
 */
const isAutoStartDisabled = computed<boolean>(() => {
  const current = get(state);
  return get(loading) || current === undefined || current === StarlingServiceStatus.UNAVAILABLE;
});
/**
 * Why there is nothing here to drive the server with.
 *
 * @remarks
 * In the plain web build that is simply the truth, as no supervisor is reachable. In docker it means
 * the deployment configured no session cookie, so starling never mounted `/_control`.
 */
const unavailableMessage = computed<string>(() => (
  isPackaged || isDocker
    ? t('backend_settings.settings.mcp_server.control_unavailable')
    : t('backend_settings.settings.mcp_server.desktop_only')
));
/**
 * The heading of the premium gate, which asks for the step the viewer actually has to take: a
 * subscriber on too low a tier upgrades, while someone with no subscription subscribes.
 */
const gateTitle = computed<string>(() => (
  get(premium)
    ? t('backend_settings.settings.mcp_server.premium_plan_title')
    : t('backend_settings.settings.mcp_server.premium_title')
));

function statusLabel(current: StarlingServiceStatus | undefined): string {
  if (!current && get(loading))
    return t('backend_settings.settings.mcp_server.status.loading');
  return get(statusLabels)[current ?? StarlingServiceStatus.UNAVAILABLE];
}

/**
 * Takes the supervisor's own view of the service and applies it to the panel.
 *
 * @remarks
 * Read back after a write rather than trusting what was clicked. A refused write leaves the control
 * showing what is stored, and one the supervisor applied but could not persist shows the new value
 * beside the error saying it will not survive a restart. Both facts come from a single snapshot, so
 * the status chip cannot go stale across a toggle.
 */
async function applyServiceSnapshot(): Promise<void> {
  const info = await serviceInfo(StarlingService.MCP);
  set(state, info.state);
  set(autoStart, info.autostart);
}

/**
 * Loads the panel's initial view of the server.
 *
 * @remarks
 * Runs regardless of the premium gate. The probe is what decides whether a supervisor exists at all,
 * and that answer is shown ahead of any upsell; gating it on the entitlement would leave a user who
 * unlocks mid-session with controls and no state to act on.
 */
async function loadStatus(): Promise<void> {
  set(loading, true);
  set(serverError, undefined);
  try {
    if (!await probe())
      return;

    await applyServiceSnapshot();
    if (isPackaged)
      set(endpoint, (await getMcpServerStatus()).endpoint);
  }
  catch (error_: unknown) {
    set(serverError, getErrorMessage(error_));
  }
  finally {
    set(loading, false);
  }
}

async function updateAutoStart(enabled: boolean): Promise<void> {
  set(loading, true);
  set(serverError, undefined);
  let failure: string | undefined;
  try {
    await setServiceAutostart(StarlingService.MCP, enabled);
  }
  catch (error_: unknown) {
    failure = getErrorMessage(error_);
  }

  try {
    await applyServiceSnapshot();
  }
  catch (error_: unknown) {
    failure ??= getErrorMessage(error_);
  }

  set(serverError, failure);
  set(loading, false);
}

async function toggleServer(): Promise<void> {
  set(loading, true);
  set(serverError, undefined);
  try {
    set(state, await setServiceRunning(StarlingService.MCP, !get(isRunning)));
  }
  catch (error_: unknown) {
    const message = getErrorMessage(error_);
    await loadStatus();
    set(serverError, message);
  }
  finally {
    set(loading, false);
  }
}

async function createToken(): Promise<void> {
  set(loading, true);
  set(tokenError, undefined);
  try {
    set(token, await generateMcpToken());
    set(tokenVisible, false);
  }
  catch (error_: unknown) {
    set(tokenError, getErrorMessage(error_));
  }
  finally {
    set(loading, false);
  }
}

function toggleSetup(): void {
  set(setupOpen, !get(setupOpen));
  set(tokenVisible, false);
}

function toggleTokenVisibility(): void {
  set(tokenVisible, !get(tokenVisible));
}

watch(mcpServerState, (pushed) => {
  if (pushed)
    set(state, pushed);
});

onBeforeMount(() => {
  startPromise(loadStatus());
});
</script>

<template>
  <section
    :id="anchorId('mcpServer')"
    class="mx-auto w-full max-w-6xl pt-4"
    :aria-label="t('backend_settings.settings.mcp_server.label')"
  >
    <RuiAlert
      v-if="!available && !loading"
      type="info"
    >
      {{ unavailableMessage }}
    </RuiAlert>

    <div
      v-else-if="!loading && !mcpAllowed"
      class="max-w-2xl rounded-lg border border-default bg-rui-grey-50 dark:bg-rui-grey-900 px-4 py-5"
      data-testid="mcp-premium-gate"
    >
      <GetPremiumPlaceholder
        :title="gateTitle"
        :description="t('backend_settings.settings.mcp_server.premium_description')"
        :minimum-tier="mcpMinimumTier"
        :premium-url="externalLinks.mcpPremium"
      />
    </div>

    <div
      v-else
      class="flex flex-col gap-4"
    >
      <div class="flex flex-wrap items-center justify-between gap-4 border-b border-default pb-5">
        <div class="flex min-w-0 items-center gap-4">
          <div class="grid size-12 shrink-0 place-items-center rounded-xl bg-rui-primary/10 text-rui-primary dark:text-rui-primary-lighter">
            <RuiIcon
              name="lu-server"
              size="24"
            />
          </div>
          <div class="min-w-0">
            <div class="flex flex-wrap items-center gap-3">
              <h2 class="text-h6 font-semibold">
                {{ t('backend_settings.settings.mcp_server.label') }}
              </h2>
              <RuiChip
                data-testid="mcp-status"
                size="sm"
                variant="tonal"
                role="status"
                :color="isRunning ? 'success' : 'secondary'"
              >
                {{ statusLabel(state) }}
              </RuiChip>
            </div>
            <div
              v-if="endpoint"
              class="flex items-center gap-1 text-rui-text-secondary"
            >
              <code class="break-all font-mono text-sm">{{ endpoint }}</code>
              <McpCopyButton
                :value="endpoint"
                :label="t('backend_settings.settings.mcp_server.copy_url')"
              />
            </div>
          </div>
        </div>
        <div class="flex flex-wrap items-center gap-3">
          <RuiSwitch
            data-testid="mcp-auto-start"
            :model-value="autoStart"
            :disabled="isAutoStartDisabled"
            details="hidden"
            color="primary"
            :label="t('backend_settings.settings.mcp_server.auto_start')"
            @update:model-value="updateAutoStart($event)"
          />
          <RuiButton
            data-testid="mcp-lifecycle"
            :color="isRunning ? 'error' : 'primary'"
            :variant="isRunning ? 'outlined' : 'default'"
            :disabled="isLifecycleDisabled"
            :loading="loading"
            @click="toggleServer()"
          >
            {{ isRunning
              ? t('backend_settings.settings.mcp_server.actions.stop')
              : t('backend_settings.settings.mcp_server.actions.start') }}
          </RuiButton>
          <RuiButton
            v-if="endpoint && mcpAllowed"
            data-testid="mcp-setup"
            color="primary"
            :variant="isRunning ? 'default' : 'outlined'"
            :aria-expanded="setupOpen"
            :disabled="isDocker && loading"
            @click="toggleSetup()"
          >
            {{ t('ai_assistant.connect') }}
            <template #append>
              <RuiIcon
                :name="setupOpen ? 'lu-chevron-up' : 'lu-chevron-down'"
                size="16"
              />
            </template>
          </RuiButton>
        </div>
      </div>

      <RuiAlert
        v-if="serverError"
        type="error"
      >
        {{ t('backend_settings.settings.mcp_server.error', { message: serverError }) }}
      </RuiAlert>

      <div
        v-if="setupOpen && endpoint && mcpAllowed"
        class="flex flex-col gap-4 rounded-xl border border-default bg-rui-surface p-5"
      >
        <McpAssistantSetup
          :docker="isDocker"
          :endpoint="endpoint"
        />
        <template v-if="isDocker">
          <RuiAlert
            v-if="tokenError"
            type="error"
          >
            {{ t('backend_settings.settings.mcp_server.token_error', { message: tokenError }) }}
          </RuiAlert>

          <RuiButton
            data-testid="mcp-generate-token"
            class="self-start"
            type="button"
            color="primary"
            :loading="loading"
            @click="createToken()"
          >
            {{ t('backend_settings.settings.mcp_server.generate_token') }}
          </RuiButton>

          <div
            v-if="token"
            class="flex flex-col gap-1"
          >
            <span class="text-sm text-rui-text-secondary">
              {{ t('backend_settings.settings.mcp_server.token') }}
            </span>
            <div class="flex items-center gap-2 rounded-sm border border-default bg-rui-grey-50 dark:bg-rui-grey-900 p-3">
              <code
                data-testid="mcp-token"
                class="flex-1 min-w-0 text-sm break-all font-mono"
              >
                {{ tokenDisplay }}
              </code>
              <RuiButton
                data-testid="mcp-toggle-token"
                icon
                variant="text"
                color="primary"
                size="sm"
                :aria-label="tokenVisibilityLabel"
                @click="toggleTokenVisibility()"
              >
                <RuiIcon
                  :name="tokenVisible ? 'lu-eye-off' : 'lu-eye'"
                  size="16"
                />
              </RuiButton>
              <McpCopyButton
                :value="token.accessToken"
                :label="t('backend_settings.settings.mcp_server.copy_token')"
              />
            </div>
            <span class="text-xs text-rui-text-secondary">
              {{ t('backend_settings.settings.mcp_server.token_expires', {
                timestamp: new Date(token.expiresAt * 1000).toLocaleString(),
              }) }}
            </span>
            <RuiAlert type="warning">
              {{ t('backend_settings.settings.mcp_server.token_expiry_hint') }}
            </RuiAlert>
          </div>
        </template>
      </div>
    </div>
  </section>

  <McpPrivacyModeSetting v-if="available && mcpAllowed" />
</template>

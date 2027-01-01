import type { useSettingsWriter } from '@/modules/settings/settings-writer';
import type { useInterop } from '@/modules/shell/app/use-electron-interop';
import { assert } from '@rotki/common';
import { externalLinks } from '@shared/external-links';
import { type McpServerStatus, StarlingServiceStatus } from '@shared/ipc';
import { createMock } from '@test/utils/create-mock';
import { neverSettles } from '@test/utils/never-settles';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { set } from '@vueuse/shared';
import { createPinia, setActivePinia, storeToRefs } from 'pinia';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { nextTick, ref } from 'vue';
import { usePremiumStore } from '@/modules/premium/use-premium-store';
import { PremiumFeature } from '@/modules/session/types';
import McpServerSetting from '@/modules/settings/backend/McpServerSetting.vue';
import { setMcpServerState } from '@/modules/settings/backend/use-mcp-server-state';
import { useSettingsRepo } from '@/modules/settings/settings-repo';
import { McpPrivacyMode } from '@/modules/settings/types/mcp';

const write = vi.hoisted(() => vi.fn<ReturnType<typeof useSettingsWriter>['write']>());
vi.mock('@/modules/settings/settings-writer', () => ({ useSettingsWriter: (): { write: typeof write } => ({ write }) }));

const mocks = vi.hoisted(() => ({
  getMcpServerStatus: vi.fn(),
  isPackaged: true,
  setMcpAutoStart: vi.fn(),
  startMcpServer: vi.fn(),
  stopMcpServer: vi.fn(),
}));

/** Token minting is an API call, not an interop member. */
const mcpApi = vi.hoisted(() => ({ generateMcpToken: vi.fn() }));

/**
 * The component drives the supervisor through the control client, never through
 * a runtime check of its own, so the transport is what gets stubbed here.
 */
const control = vi.hoisted(() => ({
  available: vi.fn(),
  probe: vi.fn(),
  serviceInfo: vi.fn(),
  setServiceAutostart: vi.fn(),
  setServiceRunning: vi.fn(),
  supportsOptions: true,
}));

vi.mock('@/modules/settings/api/use-mcp-api', () => ({
  useMcpApi: (): Record<string, unknown> => ({
    generateMcpToken: mcpApi.generateMcpToken,
  }),
}));

vi.mock('@/modules/shell/app/use-electron-interop', () => ({
  useInterop: (): ReturnType<typeof useInterop> => createMock<ReturnType<typeof useInterop>>({
    ...mocks,
  }),
}));

vi.mock('@/modules/core/control/use-control', () => ({
  useControl: (): Record<string, unknown> => ({
    available: control.available(),
    probe: control.probe,
    serviceInfo: control.serviceInfo,
    setServiceAutostart: control.setServiceAutostart,
    setServiceRunning: control.setServiceRunning,
    supportsOptions: control.supportsOptions,
  }),
}));

const stoppedStatus: McpServerStatus = {
  autoStart: false,
  endpoint: 'http://127.0.0.1:4445/mcp',
  state: StarlingServiceStatus.IDLE,
};

/** Control exists and answers; the ordinary case for desktop and docker alike. */
function controlAvailable(supportsOptions: boolean): void {
  control.supportsOptions = supportsOptions;
  control.available.mockReturnValue(ref(true));
  control.probe.mockResolvedValue(true);
}

/** No supervisor to talk to: the plain web build, or docker with no session key. */
function controlUnavailable(): void {
  control.supportsOptions = false;
  control.available.mockReturnValue(ref(false));
  control.probe.mockResolvedValue(false);
}

function createWrapper(): VueWrapper<InstanceType<typeof McpServerSetting>> {
  return mount(McpServerSetting, {
    global: {
      stubs: {
        CopyTooltip: {
          props: ['value'],
          template: '<div class="copy-tooltip" :data-value="value"><slot /><slot name="label" /></div>',
        },
        RuiAlert: {
          template: '<div class="rui-alert"><slot /></div>',
        },
        RuiButton: {
          emits: ['click'],
          props: ['disabled'],
          template: '<button v-bind="$attrs" :disabled="disabled" @click="$emit(\'click\')"><slot /></button>',
        },
        RuiChip: {
          template: '<span class="rui-chip"><slot /></span>',
        },
        RuiIcon: true,
        RuiSwitch: {
          emits: ['update:modelValue'],
          props: ['disabled', 'modelValue'],
          template: '<button v-bind="$attrs" class="rui-switch" :data-model-value="modelValue" :disabled="disabled" @click="$emit(\'update:modelValue\', !modelValue)" />',
        },
        GetPremiumPlaceholder: {
          props: ['description', 'minimumTier', 'premiumUrl', 'title'],
          template: '<div class="get-premium-placeholder" :data-minimum-tier="minimumTier" :data-premium-url="premiumUrl">{{ title }}{{ description }}</div>',
        },
      },
    },
  });
}

async function toggleDetails(
  wrapper: VueWrapper<InstanceType<typeof McpServerSetting>>,
  section: 'mcp-setup' | 'mcp-preview',
): Promise<void> {
  const toggle = wrapper.get(`[data-testid="${section}"]`);
  await (section === 'mcp-setup' ? toggle : toggle.get('[role="button"]')).trigger('click');
}

/**
 * The privacy preview's cells for one field, as [on-chain swap, exchange deposit]. Anchored on the
 * field name rather than a row index so a reordered preview fails loudly instead of silently
 * asserting the wrong row.
 */
function previewRow(wrapper: VueWrapper<InstanceType<typeof McpServerSetting>>, field: string): string[] {
  const row = wrapper.findAll('tbody tr').find((entry) => {
    const header = entry.find('th');
    return header.exists() && header.text() === field;
  });
  assert(row, `the privacy preview has no ${field} row`);
  return row.findAll('td').map(cell => cell.text());
}

/** Every column name the preview claims the assistant receives, in render order. */
function previewFields(wrapper: VueWrapper<InstanceType<typeof McpServerSetting>>): string[] {
  return wrapper.findAll('tbody tr th').map(header => header.text());
}

/** What the auto-start switch is actually bound to, rather than what was clicked. */
function autoStartValue(wrapper: VueWrapper<InstanceType<typeof McpServerSetting>>): boolean {
  return wrapper.find('[data-testid="mcp-auto-start"]').attributes('data-model-value') === 'true';
}

function grantMcpAccess(enabled: boolean, minimumTier = 'Basic'): void {
  const { capabilities, premium } = storeToRefs(usePremiumStore());
  set(premium, true);
  set(capabilities, {
    currentTier: enabled ? 'Basic' : 'Supporter',
    [PremiumFeature.MCP]: { enabled, minimumTier },
  });
}

function revokePremium(): void {
  const { capabilities, premium } = storeToRefs(usePremiumStore());
  set(premium, false);
  set(capabilities, undefined);
}

describe('mcpServerSetting', () => {
  let storedAutoStart = false;

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    vi.stubEnv('VITE_DOCKER', 'false');
    grantMcpAccess(true);
    mocks.isPackaged = true;
    controlAvailable(true);
    storedAutoStart = false;
    control.serviceInfo.mockImplementation(async () => ({
      autostart: storedAutoStart,
      state: StarlingServiceStatus.IDLE,
    }));
    control.setServiceAutostart.mockImplementation(async (_service: string, autostart: boolean) => {
      storedAutoStart = autostart;
    });
    control.setServiceRunning.mockImplementation(
      async (_service: string, running: boolean) =>
        (running ? StarlingServiceStatus.READY : StarlingServiceStatus.IDLE),
    );
    mcpApi.generateMcpToken.mockResolvedValue({
      accessToken: 'generated-mcp-token',
      expiresAt: 1_800_000_000,
      tokenType: 'Bearer',
    });
    setMcpServerState(undefined);
    mocks.getMcpServerStatus.mockResolvedValue(stoppedStatus);
  });

  it('should show the managed endpoint and stopped state by default', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.find('code').text()).toBe(stoppedStatus.endpoint);
    expect(wrapper.find('.copy-tooltip').attributes('data-value')).toBe(stoppedStatus.endpoint);
    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.status.stopped');
  });

  it('should keep setup commands and examples collapsed until opened independently', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.text()).not.toContain('codex mcp add');
    expect(wrapper.text()).not.toContain('claude mcp add');
    expect(wrapper.find('table').exists()).toBe(false);

    await toggleDetails(wrapper, 'mcp-setup');
    expect(wrapper.text()).toContain(`codex mcp add rotki --url ${stoppedStatus.endpoint}`);
    expect(wrapper.text()).toContain(`claude mcp add --transport http rotki ${stoppedStatus.endpoint}`);
    expect(wrapper.find('table').exists()).toBe(false);

    await toggleDetails(wrapper, 'mcp-preview');
    expect(wrapper.text()).toContain('codex mcp add');
    expect(wrapper.find('table').exists()).toBe(true);
    await toggleDetails(wrapper, 'mcp-setup');
    expect(wrapper.text()).not.toContain('codex mcp add');
    expect(wrapper.find('table').exists()).toBe(true);
  });

  it('should offer every privacy mode with an explanation', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    const selector = wrapper.find('[data-testid="mcp-privacy-mode"]');
    expect(selector.exists()).toBe(true);
    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.privacy_mode.label');
    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.privacy_mode.hint');
    expect(selector.text()).toContain('backend_settings.settings.mcp_server.privacy_mode.strict.description');
    expect(selector.text()).toContain('backend_settings.settings.mcp_server.privacy_mode.balanced.description');
    expect(selector.text()).toContain('backend_settings.settings.mcp_server.privacy_mode.raw.description');
    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.privacy_mode.preview.title');
    await toggleDetails(wrapper, 'mcp-preview');
    expect(previewRow(wrapper, 'location_label')).toStrictEqual([
      'backend_settings.settings.mcp_server.privacy_mode.preview.not_set',
      'kraken',
    ]);
    expect(previewRow(wrapper, 'location_label_hash')).toStrictEqual([
      'anon_5c4efe77c7146ef8',
      'anon_b43a5d4cd838add9',
    ]);
    expect(selector.findAll('input[type="radio"]')).toHaveLength(3);
  });

  it('should preview a mode without sharing more data until it is applied', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    const shared = (): string[] => wrapper.findAll('[data-testid="mcp-shared-value"]').map(field => field.text());
    expect(shared()).toContain('Swap 1.25 ETH for 4381.25 USDC');
    expect(shared()).not.toContain('quarterly rebalance');
    await wrapper.get('input[value="strict"]').setValue();
    expect(shared()).not.toContain('Swap 1.25 ETH for 4381.25 USDC');
    expect(shared()).toContain('anon_5c4efe77c7146ef8');
    await wrapper.get('input[value="raw"]').setValue();
    expect(shared()).toContain('quarterly rebalance');
    expect(shared()).toContain('0x9C5083…5dAC5');
    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.privacy_mode.raw_warning.title');
    expect(wrapper.get('[data-testid="mcp-active-mode"]').element.closest('label')?.textContent).toContain('balanced.title');
    expect(write).not.toHaveBeenCalled();

    await wrapper.get('[data-testid="mcp-cancel"]').trigger('click');
    expect(shared()).not.toContain('quarterly rebalance');
    expect(wrapper.find('[data-testid="mcp-apply"]').exists()).toBe(false);
    expect(write).not.toHaveBeenCalled();

    write.mockImplementationOnce(async () => {
      const repo = useSettingsRepo();
      repo.updateGeneral({ ...repo.general, mcpPrivacyMode: McpPrivacyMode.RAW });
      return { success: true };
    });
    await wrapper.get('input[value="raw"]').setValue();
    await wrapper.get('[data-testid="mcp-apply"]').trigger('click');
    await flushPromises();
    expect(write).toHaveBeenCalledExactlyOnceWith('mcpPrivacyMode', McpPrivacyMode.RAW);
    expect(wrapper.get('[data-testid="mcp-active-mode"]').element.closest('label')?.textContent).toContain('raw.title');
    expect(wrapper.find('[data-testid="mcp-apply"]').exists()).toBe(false);
    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.privacy_mode.success');
  });

  it('should keep the active Raw warning and allow a retry if applying Strict fails', async () => {
    const repo = useSettingsRepo();
    repo.updateGeneral({ ...repo.general, mcpPrivacyMode: McpPrivacyMode.RAW });
    write.mockResolvedValueOnce({ message: 'Save refused', success: false });
    const wrapper = createWrapper();
    await flushPromises();

    await wrapper.get('input[value="strict"]').setValue();
    await wrapper.get('[data-testid="mcp-apply"]').trigger('click');
    await flushPromises();

    expect(wrapper.text()).toContain('Save refused');
    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.privacy_mode.raw_warning.title');
    expect(wrapper.get('[data-testid="mcp-apply"]').attributes('disabled')).toBeUndefined();
    expect(wrapper.get('[data-testid="mcp-active-mode"]').element.closest('label')?.textContent).toContain('raw.title');
    write.mockReturnValueOnce(neverSettles());
    await wrapper.get('[data-testid="mcp-apply"]').trigger('click');
    expect(write).toHaveBeenCalledTimes(2);
    expect(wrapper.get('[data-testid="mcp-apply"]').attributes('disabled')).toBeDefined();
    expect(wrapper.get('[data-testid="mcp-privacy-mode"]').attributes('disabled')).toBeDefined();
  });

  /**
   * The one field that separates balanced from strict. `READABLE_LOCATION_LABELS` in
   * rotkehlchen/mcp/analytics.py lets a location label through only when it is exactly a rotki
   * location name, so the exchange row stays readable in balanced and is hashed in strict; the
   * on-chain row is address-shaped and is hashed in both.
   */
  it('should report the label as not sent in strict mode, which omits the column entirely', async () => {
    const repo = useSettingsRepo();
    repo.updateGeneral({ ...repo.general, mcpPrivacyMode: McpPrivacyMode.STRICT });

    const wrapper = createWrapper();
    await flushPromises();

    await toggleDetails(wrapper, 'mcp-preview');
    expect(previewRow(wrapper, 'location_label')).toStrictEqual([
      'backend_settings.settings.mcp_server.privacy_mode.preview.not_sent',
      'backend_settings.settings.mcp_server.privacy_mode.preview.not_sent',
    ]);
    expect(previewRow(wrapper, 'location_label_hash')).toStrictEqual([
      'anon_5c4efe77c7146ef8',
      'anon_b43a5d4cd838add9',
    ]);
  });

  /**
   * Outside raw an identifier moves to `<column>_hash` and its own column is dropped, so a preview
   * that still labelled the hash `tx_hash` would send someone to write SQL against a column the
   * assistant never received.
   */
  it('should name masked identifier columns as the assistant sees them', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    await toggleDetails(wrapper, 'mcp-preview');
    const fields = previewFields(wrapper);
    expect(fields).toContain('tx_hash_hash');
    expect(fields).not.toContain('tx_hash');
  });

  it('should warn and preview unmasked fields in raw mode', async () => {
    const repo = useSettingsRepo();
    repo.updateGeneral({ ...repo.general, mcpPrivacyMode: McpPrivacyMode.RAW });

    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.text()).toContain(
      'backend_settings.settings.mcp_server.privacy_mode.raw_warning.title',
    );
    expect(wrapper.find('table').exists()).toBe(false);
    await toggleDetails(wrapper, 'mcp-preview');
    expect(wrapper.text()).toContain('0x9C5083…5dAC5');
    expect(wrapper.text()).toContain('quarterly rebalance');
  });

  it('should persist auto-start without starting the server', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    expect(autoStartValue(wrapper)).toBe(false);

    await wrapper.find('[data-testid="mcp-auto-start"]').trigger('click');
    await flushPromises();

    expect(control.setServiceAutostart).toHaveBeenCalledWith('mcp', true);
    expect(control.setServiceRunning).not.toHaveBeenCalled();
    // Read back from the supervisor, not from the click.
    expect(autoStartValue(wrapper)).toBe(true);
  });

  it('should leave the auto-start switch where it was when the write is refused', async () => {
    control.setServiceAutostart.mockRejectedValueOnce(new Error('read-only file system'));
    const wrapper = createWrapper();
    await flushPromises();

    await wrapper.find('[data-testid="mcp-auto-start"]').trigger('click');
    await flushPromises();

    expect(autoStartValue(wrapper)).toBe(false);
    expect(wrapper.text()).toContain('read-only file system');
  });

  it('should start and stop the server on demand', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    const lifecycleButton = wrapper.find('[data-testid="mcp-lifecycle"]');
    expect(lifecycleButton.attributes('color')).toBe('primary');

    await lifecycleButton.trigger('click');
    await flushPromises();
    expect(control.setServiceRunning).toHaveBeenLastCalledWith('mcp', true);
    expect(wrapper.find('[data-testid="accounting-assistant-toggle"]').exists()).toBe(false);
    expect(lifecycleButton.attributes('color')).toBe('error');

    await lifecycleButton.trigger('click');
    await flushPromises();
    expect(control.setServiceRunning).toHaveBeenLastCalledWith('mcp', false);
    expect(lifecycleButton.attributes('color')).toBe('primary');
  });

  it('should disable lifecycle control when MCP is unavailable', async () => {
    control.serviceInfo.mockResolvedValueOnce({ autostart: false, state: StarlingServiceStatus.UNAVAILABLE });
    const wrapper = createWrapper();
    await flushPromises();

    const lifecycleButton = wrapper.find('[data-testid="mcp-lifecycle"]');
    expect(lifecycleButton.attributes('disabled')).toBeDefined();
    await lifecycleButton.trigger('click');

    expect(control.setServiceRunning).not.toHaveBeenCalled();
  });

  it('should not offer the auto-start switch when the supervisor does not manage MCP', async () => {
    control.serviceInfo.mockResolvedValue({ autostart: false, state: StarlingServiceStatus.UNAVAILABLE });
    const wrapper = createWrapper();
    await flushPromises();

    const toggle = wrapper.find('[data-testid="mcp-auto-start"]');
    expect(toggle.attributes('disabled')).toBeDefined();
    await toggle.trigger('click');
    await flushPromises();

    expect(control.setServiceAutostart).not.toHaveBeenCalled();
  });

  it('should keep the status chip current across an auto-start toggle', async () => {
    const wrapper = createWrapper();
    await flushPromises();
    control.serviceInfo.mockResolvedValue({ autostart: true, state: StarlingServiceStatus.READY });

    await wrapper.find('[data-testid="mcp-auto-start"]').trigger('click');
    await flushPromises();

    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.status.running');
  });

  it('should show a failed state when the managed MCP service crashes', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    setMcpServerState(StarlingServiceStatus.FAILED);
    await nextTick();

    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.status.failed');
  });

  it('should show lifecycle errors and refresh the service state', async () => {
    control.setServiceRunning.mockRejectedValueOnce(new Error('start failed'));
    const wrapper = createWrapper();
    await flushPromises();

    await wrapper.find('[data-testid="mcp-lifecycle"]').trigger('click');
    await flushPromises();

    expect(control.serviceInfo).toHaveBeenCalledTimes(2);
    expect(wrapper.text()).toContain('start failed');
  });

  it('should show a loading state before the initial status resolves', async () => {
    control.serviceInfo.mockReturnValueOnce(neverSettles());

    const wrapper = createWrapper();
    await nextTick();

    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.status.loading');
  });

  it('should show the desktop-only message in the plain web build', async () => {
    mocks.isPackaged = false;
    controlUnavailable();

    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.desktop_only');
    expect(control.serviceInfo).not.toHaveBeenCalled();
  });

  it('should explain the absent control endpoint in an unauthenticated Docker deployment', async () => {
    vi.stubEnv('VITE_DOCKER', 'true');
    mocks.isPackaged = false;
    controlUnavailable();

    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.control_unavailable');
    expect(wrapper.find('[data-testid="mcp-lifecycle"]').exists()).toBe(false);
    expect(control.serviceInfo).not.toHaveBeenCalled();
  });

  it('should drive the MCP lifecycle in Docker, not just describe it', async () => {
    vi.stubEnv('VITE_DOCKER', 'true');
    mocks.isPackaged = false;
    controlAvailable(false);

    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.find('code').text()).toBe(`${window.location.origin}/mcp`);
    await wrapper.find('[data-testid="mcp-lifecycle"]').trigger('click');
    await flushPromises();

    expect(control.setServiceRunning).toHaveBeenCalledWith('mcp', true);
    expect(mocks.getMcpServerStatus).not.toHaveBeenCalled();
  });

  it('should let a Docker deployment opt out of starting MCP with the tree', async () => {
    vi.stubEnv('VITE_DOCKER', 'true');
    mocks.isPackaged = false;
    controlAvailable(false);
    storedAutoStart = true;

    const wrapper = createWrapper();
    await flushPromises();

    expect(autoStartValue(wrapper)).toBe(true);
    await wrapper.find('[data-testid="mcp-auto-start"]').trigger('click');
    await flushPromises();

    expect(control.setServiceAutostart).toHaveBeenCalledWith('mcp', false);
    expect(autoStartValue(wrapper)).toBe(false);
    // The preference belongs to the supervisor here, not to Electron.
    expect(mocks.setMcpAutoStart).not.toHaveBeenCalled();
  });

  it('should generate and display a bearer token in Docker', async () => {
    vi.stubEnv('VITE_DOCKER', 'true');
    mocks.isPackaged = false;
    controlAvailable(false);

    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.text()).not.toContain('backend_settings.settings.mcp_server.desktop_only');

    await wrapper.find('[data-testid="mcp-generate-token"]').trigger('click');
    await flushPromises();

    expect(mcpApi.generateMcpToken).toHaveBeenCalledOnce();
    expect(wrapper.text()).toContain('ai_assistant.docker');
    expect(wrapper.text()).not.toContain('codex mcp add');
    expect(wrapper.find('[data-testid="mcp-token"]').text()).toBe('••••••••••••••••');
    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.token_expiry_hint');

    await wrapper.find('[data-testid="mcp-toggle-token"]').trigger('click');
    expect(wrapper.find('[data-testid="mcp-token"]').text()).toBe('generated-mcp-token');
    await toggleDetails(wrapper, 'mcp-setup');
    expect(wrapper.find('[data-testid="mcp-token"]').exists()).toBe(false);
    await toggleDetails(wrapper, 'mcp-setup');
    expect(wrapper.get('[data-testid="mcp-token"]').text()).toBe('••••••••••••••••');
  });

  it('should show token generation errors separately in Docker', async () => {
    vi.stubEnv('VITE_DOCKER', 'true');
    mocks.isPackaged = false;
    controlAvailable(false);
    mcpApi.generateMcpToken.mockRejectedValueOnce(new Error('token failed'));

    const wrapper = createWrapper();
    await flushPromises();
    await wrapper.find('[data-testid="mcp-generate-token"]').trigger('click');
    await flushPromises();

    expect(wrapper.text()).toContain(
      'backend_settings.settings.mcp_server.token_error',
    );
    expect(wrapper.text()).toContain('token failed');
    expect(wrapper.text()).not.toContain('backend_settings.settings.mcp_server.error');
  });

  it('should not show the premium gate when MCP is unlocked', async () => {
    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.find('[data-testid="mcp-premium-gate"]').exists()).toBe(false);
  });

  it('should tell a premium user their plan is insufficient, with the required tier', async () => {
    grantMcpAccess(false);

    const wrapper = createWrapper();
    await flushPromises();

    const gate = wrapper.find('[data-testid="mcp-premium-gate"]');
    expect(gate.exists()).toBe(true);
    expect(gate.text()).toContain('backend_settings.settings.mcp_server.premium_plan_title');
    expect(gate.text()).not.toContain('backend_settings.settings.mcp_server.premium_title');
    expect(gate.find('.get-premium-placeholder').attributes('data-minimum-tier')).toBe('Basic');
    expect(gate.find('.get-premium-placeholder').attributes('data-premium-url')).toBe(
      externalLinks.mcpPremium,
    );
  });

  it('should ask a user without a subscription to subscribe', async () => {
    revokePremium();

    const wrapper = createWrapper();
    await flushPromises();

    const gate = wrapper.find('[data-testid="mcp-premium-gate"]');
    expect(gate.exists()).toBe(true);
    expect(gate.text()).toContain('backend_settings.settings.mcp_server.premium_title');
    expect(gate.text()).not.toContain('backend_settings.settings.mcp_server.premium_plan_title');
    // no capabilities are fetched without a subscription, so there is no tier to name
    expect(gate.text()).toContain('backend_settings.settings.mcp_server.premium_description');
  });

  it('should hide the lifecycle controls when MCP is locked', async () => {
    grantMcpAccess(false);

    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.find('[data-testid="mcp-lifecycle"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="mcp-auto-start"]').exists()).toBe(false);
    expect(wrapper.find('[data-testid="mcp-privacy-mode"]').exists()).toBe(false);
  });

  it('should hide token generation in Docker when MCP is locked', async () => {
    vi.stubEnv('VITE_DOCKER', 'true');
    mocks.isPackaged = false;
    grantMcpAccess(false);

    const wrapper = createWrapper();
    await flushPromises();

    expect(wrapper.find('[data-testid="mcp-premium-gate"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="mcp-generate-token"]').exists()).toBe(false);
    expect(wrapper.text()).not.toContain('backend_settings.settings.mcp_server.docker_description');
  });

  it('should show the desktop-only message instead of the gate in the web build', async () => {
    grantMcpAccess(false);
    mocks.isPackaged = false;
    controlUnavailable();

    const wrapper = createWrapper();
    await flushPromises();

    // there is no server to run here for anyone, so the answer is "not here", not "buy premium"
    expect(wrapper.text()).toContain('backend_settings.settings.mcp_server.desktop_only');
    expect(wrapper.find('[data-testid="mcp-premium-gate"]').exists()).toBe(false);
  });

  it('should reveal working controls once capabilities unlock MCP after mount', async () => {
    grantMcpAccess(false);

    const wrapper = createWrapper();
    await flushPromises();
    expect(wrapper.find('[data-testid="mcp-lifecycle"]').exists()).toBe(false);

    grantMcpAccess(true);
    await flushPromises();

    expect(wrapper.find('[data-testid="mcp-lifecycle"]').exists()).toBe(true);
    expect(wrapper.find('[data-testid="mcp-lifecycle"]').attributes('disabled')).toBeUndefined();
  });
});

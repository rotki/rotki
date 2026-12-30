import type { ActionStatus } from '@/modules/core/common/action';
import type { useNotifications } from '@/modules/core/notifications/use-notifications';
import type { usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import type { useInterop } from '@/modules/shell/app/use-electron-interop';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { createMock } from '@test/utils/create-mock';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { createPinia, setActivePinia } from 'pinia';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import PnlExportPanel from '@/modules/history/pnl/components/PnlExportPanel.vue';
import {
  ALL_PNL_EXPORT_FILES,
  DEFAULT_PNL_EXPORT_FILES,
  type PnlExportCounts,
  type PnlExportDirectoryRequest,
  type PnlExportDirectoryResponse,
  type PnlExportDownloadRequest,
  PnlExportFile,
} from '@/modules/history/pnl/types';
import { CostBasisMethod } from '@/modules/settings/types/user-settings';
import { createRuiPlugin } from '@/plugins/rui';

const {
  appSessionState,
  downloadPnlReport,
  exportPnlReportToDirectory,
  notifyInfo,
  openDirectory,
} = vi.hoisted(() => ({
  appSessionState: { value: false },
  downloadPnlReport: vi.fn<(payload: PnlExportDownloadRequest, filename: string) => Promise<ActionStatus>>(),
  exportPnlReportToDirectory: vi.fn<(payload: PnlExportDirectoryRequest) => Promise<PnlExportDirectoryResponse>>(),
  notifyInfo: vi.fn<(title: string, message: string) => void>(),
  openDirectory: vi.fn<(title: string) => Promise<string | undefined>>(),
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: (): ReturnType<typeof useNotifications> =>
    createMock<ReturnType<typeof useNotifications>>({
      notifyInfo,
    }),
}));

vi.mock('@/modules/shell/app/use-electron-interop', () => ({
  useInterop: (): ReturnType<typeof useInterop> =>
    createMock<ReturnType<typeof useInterop>>({
      appSession: appSessionState.value,
      openDirectory,
    }),
}));

vi.mock(import('@/modules/history/pnl/use-pnl-report-api'), async importOriginal => ({
  ...await importOriginal(),
  usePnlReportApi: (): ReturnType<typeof usePnlReportApi> =>
    createMock<ReturnType<typeof usePnlReportApi>>({
      downloadPnlReport,
      exportPnlReportToDirectory,
    }),
}));

function makeCounts(overrides: Partial<PnlExportCounts> = {}): PnlExportCounts {
  return {
    [PnlExportFile.PNL_EVENTS]: 42,
    [PnlExportFile.LOT_DISPOSALS]: 68,
    [PnlExportFile.SUMMARY]: 19,
    [PnlExportFile.RULES_AND_SETTINGS]: 27,
    [PnlExportFile.ACQUISITIONS_AND_TRANSFERS]: 15,
    ...overrides,
  };
}

function mountPanel(props: Partial<InstanceType<typeof PnlExportPanel>['$props']> = {}): VueWrapper {
  return mount(PnlExportPanel, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: {
        RuiIcon: RuiIconStub,
      },
    },
    props: {
      exportCounts: makeCounts(),
      fromTimestamp: 1735689600,
      method: CostBasisMethod.FIFO,
      periodLabel: 'Jan 1, 2025 – Dec 31, 2025 · UTC',
      profitCurrency: 'USD',
      toTimestamp: 1767225599,
      ...props,
    },
  });
}

function isFileChecked(wrapper: VueWrapper, file: PnlExportFile): boolean {
  const { element } = wrapper.get(`[data-testid="pnl-export-checkbox-${file}"] input[type="checkbox"]`);
  assert(element instanceof HTMLInputElement);
  return element.checked;
}

async function setFileChecked(wrapper: VueWrapper, file: PnlExportFile, checked: boolean): Promise<void> {
  const input = wrapper.get(`[data-testid="pnl-export-checkbox-${file}"] input[type="checkbox"]`);
  await input.setValue(checked);
}

describe('pnlExportPanel', () => {
  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    appSessionState.value = false;
    downloadPnlReport.mockResolvedValue({ success: true });
    exportPnlReportToDirectory.mockResolvedValue({ files: ['/tmp/out/pnl_events.csv'] });
    openDirectory.mockResolvedValue('/tmp/out');
  });

  it('should use the country name in the French report summary', () => {
    const wrapper = mountPanel({ method: CostBasisMethod.FRANCE, profitCurrency: 'EUR' });
    expect(wrapper.get('[data-testid=pnl-export-period-summary]').text()).toContain('account_settings.cost_basis_method_settings.france · EUR');
  });

  it('should name Canada in the export summary', () => {
    const wrapper = mountPanel({ method: CostBasisMethod.CANADA });
    expect(wrapper.get('[data-testid="pnl-export-period-summary"]').text()).toContain('account_settings.cost_basis_method_settings.canada.name · USD');
  });

  it('should export the same protocol and account selection on web and desktop', async () => {
    const filter = { counterparties: ['gas'], locationLabels: ['alice'] };
    await mountPanel({ filter }).get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();
    expect(downloadPnlReport).toHaveBeenCalledWith(expect.objectContaining(filter), expect.any(String));
    appSessionState.value = true;
    await mountPanel({ filter }).get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();
    expect(exportPnlReportToDirectory).toHaveBeenCalledWith(expect.objectContaining(filter));
  });

  it('should select the 4 core CSV files by default and leave acquisitions_and_transfers unchecked', () => {
    const wrapper = mountPanel();

    for (const file of DEFAULT_PNL_EXPORT_FILES)
      expect(isFileChecked(wrapper, file)).toBe(true);
    expect(isFileChecked(wrapper, PnlExportFile.ACQUISITIONS_AND_TRANSFERS)).toBe(false);

    const counts = makeCounts();
    for (const file of ALL_PNL_EXPORT_FILES)
      expect(wrapper.get(`[data-testid="pnl-export-count-${file}"]`).text()).toBe(`history.pnl.export.rows_count::${counts[file]}`);

    const outputInfo = wrapper.get('[data-testid="pnl-export-output-info"]');
    expect(outputInfo.text()).toContain('rotki_pnl_2025_usd_fifo.zip');
    expect(outputInfo.classes()).toContain('dark:bg-rui-grey-900');

    // Filename & description live inside RuiCheckbox's label so clicking row text toggles the checkbox
    const checkboxLabel = wrapper.get(`[data-testid="pnl-export-checkbox-${PnlExportFile.PNL_EVENTS}"] label`);
    expect(checkboxLabel.text()).toContain('pnl_events.csv');
    expect(wrapper.get(`[data-testid="pnl-export-row-${PnlExportFile.ACQUISITIONS_AND_TRANSFERS}"]`).text()).toContain('common.optional');
  });

  it('should disable export when no files are selected and switch filename to single CSV when one file is selected', async () => {
    const wrapper = mountPanel();

    await setFileChecked(wrapper, PnlExportFile.LOT_DISPOSALS, false);
    await setFileChecked(wrapper, PnlExportFile.SUMMARY, false);
    await setFileChecked(wrapper, PnlExportFile.RULES_AND_SETTINGS, false);

    expect(wrapper.get('[data-testid="pnl-export-output-info"]').text()).toContain('pnl_events.csv');
    expect(wrapper.get('[data-testid="pnl-export-submit"]').attributes('disabled')).toBeUndefined();

    await setFileChecked(wrapper, PnlExportFile.PNL_EVENTS, false);
    expect(wrapper.get('[data-testid="pnl-export-submit"]').attributes('disabled')).toBeDefined();
    expect(wrapper.find('[data-testid="pnl-export-output-info"]').exists()).toBe(false);
  });

  it('should download the selected files in web mode, show loading state, and close on success', async () => {
    let resolveDownload!: (status: ActionStatus) => void;
    downloadPnlReport.mockReturnValue(new Promise<ActionStatus>((resolve) => {
      resolveDownload = resolve;
    }));

    const wrapper = mountPanel();
    await setFileChecked(wrapper, PnlExportFile.ACQUISITIONS_AND_TRANSFERS, true);

    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');

    expect(wrapper.get('[data-testid="pnl-export-submit"]').attributes('disabled')).toBeDefined();
    expect(downloadPnlReport).toHaveBeenCalledWith(
      {
        files: [...ALL_PNL_EXPORT_FILES],
        fromTimestamp: 1735689600,
        toTimestamp: 1767225599,
      },
      'rotki_pnl_2025_usd_fifo.zip',
    );

    resolveDownload({ success: true });
    await flushPromises();

    expect(wrapper.emitted('close')).toHaveLength(1);
    expect(wrapper.find('[data-testid="pnl-export-error"]').exists()).toBe(false);
  });

  it('should show the backend, fallback or thrown error in place when a web download fails', async () => {
    downloadPnlReport.mockResolvedValueOnce({ message: 'Cost basis is stale', success: false });
    const wrapper = mountPanel();

    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(wrapper.get('[data-testid="pnl-export-error"]').text()).toContain('Cost basis is stale');
    expect(wrapper.emitted('close')).toBeUndefined();
    // Outside the scrolling list, so a scrolled list cannot hide it.
    expect(wrapper.find('[data-testid="pnl-export-body"] [data-testid="pnl-export-error"]').exists()).toBe(false);

    downloadPnlReport.mockResolvedValueOnce({ message: '', success: false });
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(wrapper.get('[data-testid="pnl-export-error"]').text()).toContain('history.pnl.export.download_failed');

    downloadPnlReport.mockRejectedValueOnce(new Error('Network interrupted'));
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(wrapper.get('[data-testid="pnl-export-error"]').text()).toContain('Network interrupted');
    expect(wrapper.emitted('close')).toBeUndefined();
  });

  it('should write files to the chosen directory in Electron mode and notify on success', async () => {
    appSessionState.value = true;
    openDirectory.mockResolvedValue('/Users/alice/tax-2025');
    exportPnlReportToDirectory.mockResolvedValue({
      files: ['/Users/alice/tax-2025/pnl_events.csv', '/Users/alice/tax-2025/summary.csv'],
    });

    const wrapper = mountPanel();
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(openDirectory).toHaveBeenCalledWith('common.select_directory');
    expect(exportPnlReportToDirectory).toHaveBeenCalledWith({
      directoryPath: '/Users/alice/tax-2025',
      files: [...DEFAULT_PNL_EXPORT_FILES],
      fromTimestamp: 1735689600,
      toTimestamp: 1767225599,
    });
    expect(notifyInfo).toHaveBeenCalledWith(
      'history.pnl.export.success_title',
      'history.pnl.export.success_directory::2, /Users/alice/tax-2025',
    );
    expect(wrapper.emitted('close')).toHaveLength(1);
  });

  it('should abort cleanly without API calls or errors when Electron directory selection is cancelled', async () => {
    appSessionState.value = true;
    openDirectory.mockResolvedValue(undefined);

    const wrapper = mountPanel();
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(exportPnlReportToDirectory).not.toHaveBeenCalled();
    expect(wrapper.find('[data-testid="pnl-export-error"]').exists()).toBe(false);
    expect(wrapper.emitted('close')).toBeUndefined();
  });

  it('should show the error in place and stay open when an Electron export throws', async () => {
    appSessionState.value = true;
    exportPnlReportToDirectory.mockRejectedValue(new Error('Permission denied writing CSV'));

    const wrapper = mountPanel();
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(wrapper.get('[data-testid="pnl-export-error"]').text()).toContain('Permission denied writing CSV');
    expect(wrapper.emitted('close')).toBeUndefined();
  });

  it('should refuse to export and say why while the report is blocked', async () => {
    const wrapper = mountPanel({ blockedReason: 'history.pnl.updating' });

    expect(wrapper.get('[data-testid="pnl-export-blocked"]').text()).toBe('history.pnl.updating');
    expect(wrapper.get('[data-testid="pnl-export-submit"]').attributes('disabled')).toBeDefined();
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();
    expect(downloadPnlReport).not.toHaveBeenCalled();

    await wrapper.setProps({ blockedReason: undefined });
    expect(wrapper.find('[data-testid="pnl-export-blocked"]').exists()).toBe(false);
    expect(wrapper.get('[data-testid="pnl-export-submit"]').attributes('disabled')).toBeUndefined();
  });

  it('should ask to close when cancel is clicked', async () => {
    const wrapper = mountPanel();
    await wrapper.get('[data-testid="pnl-export-cancel"]').trigger('click');
    expect(wrapper.emitted('close')).toHaveLength(1);
  });

  it('should release the export state when it is removed while an export runs', async () => {
    downloadPnlReport.mockReturnValue(new Promise(() => {}));
    const onUpdate = vi.fn<(exporting: boolean) => void>();
    const wrapper = mountPanel({ 'onUpdate:exporting': onUpdate });
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    expect(onUpdate).toHaveBeenLastCalledWith(true);

    wrapper.unmount();
    expect(onUpdate).toHaveBeenLastCalledWith(false);
  });
});

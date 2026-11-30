import type { ActionStatus } from '@/modules/core/common/action';
import type { useNotifications } from '@/modules/core/notifications/use-notifications';
import type { usePnlReportApi } from '@/modules/history/pnl/use-pnl-report-api';
import type { useInterop } from '@/modules/shell/app/use-electron-interop';
import { RuiIconStub } from '@test/stubs/RuiIcon';
import { createMock } from '@test/utils/create-mock';
import { flushPromises, mount, type VueWrapper } from '@vue/test-utils';
import { assert, beforeEach, describe, expect, it, vi } from 'vitest';
import { defineComponent } from 'vue';
import PnlExportDialog from '@/modules/history/pnl/components/PnlExportDialog.vue';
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
  notifyError,
  notifyInfo,
  openDirectory,
} = vi.hoisted(() => ({
  appSessionState: { value: false },
  downloadPnlReport: vi.fn<(payload: PnlExportDownloadRequest, filename: string) => Promise<ActionStatus>>(),
  exportPnlReportToDirectory: vi.fn<(payload: PnlExportDirectoryRequest) => Promise<PnlExportDirectoryResponse>>(),
  notifyError: vi.fn<(title: string, message: string) => void>(),
  notifyInfo: vi.fn<(title: string, message: string) => void>(),
  openDirectory: vi.fn<(title: string) => Promise<string | undefined>>(),
}));

vi.mock('@/modules/core/notifications/use-notifications', () => ({
  useNotifications: (): ReturnType<typeof useNotifications> =>
    createMock<ReturnType<typeof useNotifications>>({
      notifyError,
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

const RuiDialogStub = defineComponent({
  name: 'RuiDialog',
  inheritAttrs: false,
  props: {
    modelValue: { default: false, type: Boolean },
    persistent: { default: false, type: Boolean },
  },
  emits: ['update:modelValue'],
  template: '<div v-if="modelValue" data-testid="rui-dialog-stub"><slot /></div>',
});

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

function mountDialog(props: Partial<InstanceType<typeof PnlExportDialog>['$props']> = {}): VueWrapper {
  return mount(PnlExportDialog, {
    global: {
      plugins: [createRuiPlugin({})],
      stubs: {
        RuiDialog: RuiDialogStub,
        RuiIcon: RuiIconStub,
      },
    },
    props: {
      exportCounts: makeCounts(),
      fromTimestamp: 1735689600,
      method: CostBasisMethod.FIFO,
      modelValue: true,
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

describe('pnlExportDialog', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    appSessionState.value = false;
    downloadPnlReport.mockResolvedValue({ success: true });
    exportPnlReportToDirectory.mockResolvedValue({ files: ['/tmp/out/pnl_events.csv'] });
    openDirectory.mockResolvedValue('/tmp/out');
  });

  it('should select the 4 core CSV files by default and leave acquisitions_and_transfers unchecked', () => {
    const wrapper = mountDialog();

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
    const wrapper = mountDialog();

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

    const wrapper = mountDialog();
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

    expect(wrapper.emitted('update:modelValue')).toContainEqual([false]);
    expect(notifyError).not.toHaveBeenCalled();
  });

  it('should notify with exact error message, fallback message, or thrown error when web download fails', async () => {
    downloadPnlReport.mockResolvedValueOnce({ message: 'Cost basis is stale', success: false });
    const wrapper = mountDialog();

    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(notifyError).toHaveBeenCalledWith('history.pnl.export.error_title', 'Cost basis is stale');
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();

    downloadPnlReport.mockResolvedValueOnce({ message: '', success: false });
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(notifyError).toHaveBeenLastCalledWith('history.pnl.export.error_title', 'history.pnl.export.download_failed');

    downloadPnlReport.mockRejectedValueOnce(new Error('Network interrupted'));
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(notifyError).toHaveBeenLastCalledWith('history.pnl.export.error_title', 'Network interrupted');
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();
  });

  it('should write files to the chosen directory in Electron mode and notify on success', async () => {
    appSessionState.value = true;
    openDirectory.mockResolvedValue('/Users/alice/tax-2025');
    exportPnlReportToDirectory.mockResolvedValue({
      files: ['/Users/alice/tax-2025/pnl_events.csv', '/Users/alice/tax-2025/summary.csv'],
    });

    const wrapper = mountDialog();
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
    expect(wrapper.emitted('update:modelValue')).toContainEqual([false]);
  });

  it('should abort cleanly without API calls or errors when Electron directory selection is cancelled', async () => {
    appSessionState.value = true;
    openDirectory.mockResolvedValue(undefined);

    const wrapper = mountDialog();
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(exportPnlReportToDirectory).not.toHaveBeenCalled();
    expect(notifyError).not.toHaveBeenCalled();
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();
  });

  it('should notify with the error message and keep the dialog open when Electron export throws', async () => {
    appSessionState.value = true;
    exportPnlReportToDirectory.mockRejectedValue(new Error('Permission denied writing CSV'));

    const wrapper = mountDialog();
    await wrapper.get('[data-testid="pnl-export-submit"]').trigger('click');
    await flushPromises();

    expect(notifyError).toHaveBeenCalledWith('history.pnl.export.error_title', 'Permission denied writing CSV');
    expect(wrapper.emitted('update:modelValue')).toBeUndefined();
  });

  it('should close when cancel is clicked and reset selected files back to defaults whenever re-opened', async () => {
    const wrapper = mountDialog({ modelValue: true });
    await setFileChecked(wrapper, PnlExportFile.ACQUISITIONS_AND_TRANSFERS, true);
    await setFileChecked(wrapper, PnlExportFile.SUMMARY, false);

    expect(isFileChecked(wrapper, PnlExportFile.ACQUISITIONS_AND_TRANSFERS)).toBe(true);
    expect(isFileChecked(wrapper, PnlExportFile.SUMMARY)).toBe(false);

    await wrapper.get('[data-testid="pnl-export-cancel"]').trigger('click');
    expect(wrapper.emitted('update:modelValue')).toContainEqual([false]);

    await wrapper.setProps({ modelValue: false });
    await wrapper.setProps({ modelValue: true });

    expect(isFileChecked(wrapper, PnlExportFile.ACQUISITIONS_AND_TRANSFERS)).toBe(false);
    expect(isFileChecked(wrapper, PnlExportFile.SUMMARY)).toBe(true);
  });
});

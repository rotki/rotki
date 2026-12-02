import type { Activity } from '@/modules/task-center/core/types';
import type { useTaskCenter } from '@/modules/task-center/use-task-center';
import type { useTaskController } from '@/modules/task-center/use-task-controller';
import type { useReportsPage } from '@/pages/reports/use-reports-page';
import { createMock } from '@test/utils/create-mock';
import { libraryDefaults } from '@test/utils/provide-defaults';
import { mount, type VueWrapper } from '@vue/test-utils';
import { get, set } from '@vueuse/shared';
import { createPinia, setActivePinia } from 'pinia';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import { computed, nextTick, type Ref, shallowRef } from 'vue';
import ReportGenerator from '@/modules/reports/ReportGenerator.vue';
import ReportReadinessBanner from '@/modules/reports/ReportReadinessBanner.vue';
import ErrorScreen from '@/modules/shell/components/error/ErrorScreen.vue';
import ProgressScreen from '@/modules/shell/components/ProgressScreen.vue';
import ReportsIndexPage from '@/pages/reports/index.vue';

interface PageState {
  accountingUpdateEnabled: boolean;
  isRunning: boolean;
  /** Filled in by the mocked composable on every mount; see the mock below. */
  modelReportDebugData?: Ref<File | undefined>;
}

const { cancel, clearError, exportData, generate, handleImportComplete, pageState, reportActivity, storeState } = await vi.hoisted(async () => {
  const { shallowRef: shallowRefFn } = await import('vue');
  const { ok } = await import('plainfp/result');
  const pageState: PageState = { accountingUpdateEnabled: true, isRunning: false };
  return {
    cancel: vi.fn<ReturnType<typeof useTaskController>['cancel']>(async () => ok(undefined)),
    clearError: vi.fn(),
    exportData: vi.fn(async (): Promise<void> => {}),
    generate: vi.fn(async (): Promise<void> => {}),
    handleImportComplete: vi.fn(async (): Promise<void> => {}),
    pageState,
    reportActivity: shallowRefFn<Activity>(),
    storeState: { error: '', message: '', processingState: '', progress: '' },
  };
});

vi.mock('@/modules/core/common/feature-flags', () => ({
  isAccountingUpdateEnabled: (): boolean => pageState.accountingUpdateEnabled,
}));

vi.mock('@/modules/task-center/use-task-center', () => ({
  useTaskCenter: (): Pick<ReturnType<typeof useTaskCenter>, 'useActivity'> => ({
    useActivity: () => computed<Activity | undefined>(() => get(reportActivity)),
  }),
}));

vi.mock('@/modules/task-center/use-task-controller', () => ({
  useTaskController: (): Pick<ReturnType<typeof useTaskController>, 'cancel'> => ({ cancel }),
}));

/**
 * The page is a seam over `useReportsPage`, so the composable is mocked and the assertions are
 * about which screen shows and what each child is handed.
 */
vi.mock('@/pages/reports/use-reports-page', async () => {
  const { computed: computedFn, shallowRef: shallowRefFn } = await import('vue');
  return {
    useReportsPage: (): ReturnType<typeof useReportsPage> => {
      pageState.modelReportDebugData = shallowRefFn<File | undefined>(undefined);
      return {
        exportData,
        generate,
        handleImportComplete,
        importDataLoading: computedFn(() => false),
        isRunning: computedFn(() => pageState.isRunning),
        modelImportDataDialog: shallowRefFn(false),
        modelReportDebugData: pageState.modelReportDebugData,
        navigateToReport: vi.fn(),
      };
    },
  };
});

vi.mock('@/modules/reports/use-reports-store', () => ({
  useReportsStore: (): {
    clearError: typeof clearError;
    processingState: string;
    progress: string;
    reportError: ReturnType<typeof shallowRef<{ error: string; message: string }>>;
  } => ({
    clearError,
    processingState: storeState.processingState,
    progress: storeState.progress,
    reportError: shallowRef({ error: storeState.error, message: storeState.message }),
  }),
}));

vi.mock('pinia', async importOriginal => ({
  ...(await importOriginal<typeof import('pinia')>()),
  storeToRefs: (store: Record<string, unknown>): Record<string, unknown> => store,
}));

describe('pages/reports/index', () => {
  let wrapper: VueWrapper<InstanceType<typeof ReportsIndexPage>>;

  /** The debug-data model the mocked composable published on the last mount. */
  function debugDataModel(): Ref<File | undefined> {
    const model = pageState.modelReportDebugData;
    if (!model)
      throw new Error('mount the page before reaching for its debug-data model');

    return model;
  }

  /**
   * The generator and the table are toggled with `v-show`, so they stay in the tree and only the
   * inline style changes. VTU's `isVisible()` reports true for both states on a wrapper that was
   * never attached to the document, so the style is read directly.
   */
  function isHidden(testId: string): boolean {
    return wrapper.find(`[data-testid=${testId}]`).attributes('style')?.includes('display: none') ?? false;
  }

  function mountPage(): VueWrapper<InstanceType<typeof ReportsIndexPage>> {
    return mount(ReportsIndexPage, {
      global: {
        plugins: [createPinia()],
        provide: libraryDefaults,
        stubs: {
          ErrorScreen: { props: ['message', 'error', 'title', 'subtitle'], template: '<div data-testid="error-stub"><slot name="bottom" /></div>' },
          ProgressScreen: { props: ['progress'], template: '<div data-testid="progress-stub"><slot name="message" /><slot /></div>' },
          ReportGenerator: { emits: ['generate', 'export-data', 'import-data', 'update:range'], template: '<div data-testid="generator-stub" />' },
          ReportReadinessBanner: { props: ['startTs', 'endTs'], template: '<div data-testid="readiness-stub" />' },
          ReportsTable: { template: '<div data-testid="table-stub" />' },
          // RuiDialog teleports its contents; a pass-through keeps them in the tree.
          RuiDialog: { props: ['modelValue', 'maxWidth'], template: '<div><slot /></div>' },
        },
      },
    });
  }

  beforeEach(() => {
    setActivePinia(createPinia());
    vi.clearAllMocks();
    pageState.accountingUpdateEnabled = true;
    pageState.isRunning = false;
    storeState.error = '';
    storeState.message = '';
    storeState.processingState = '';
    storeState.progress = '';
    set(reportActivity, undefined);
  });

  afterEach(() => {
    wrapper?.unmount();
  });

  it('should show the generator and the table while idle', () => {
    wrapper = mountPage();

    expect(isHidden('generator-stub')).toBe(false);
    expect(isHidden('table-stub')).toBe(false);
    expect(wrapper.find('[data-testid=progress-stub]').exists()).toBe(false);
  });

  it('should replace them with the progress screen while a report is running', () => {
    pageState.isRunning = true;
    storeState.progress = '40';
    storeState.processingState = 'crunching';

    wrapper = mountPage();

    expect(wrapper.find('[data-testid=progress-stub]').exists()).toBe(true);
    expect(isHidden('generator-stub')).toBe(true);
    expect(isHidden('table-stub')).toBe(true);
  });

  it('should hand the progress and the processing state to the progress screen', () => {
    pageState.isRunning = true;
    storeState.progress = '40';
    storeState.processingState = 'crunching';

    wrapper = mountPage();

    expect(wrapper.findComponent(ProgressScreen).props('progress')).toBe('40');
    expect(wrapper.find('[data-testid=progress-stub]').text()).toContain('crunching');
  });

  describe('when the last report errored', () => {
    beforeEach(() => {
      storeState.message = 'it broke';
      storeState.error = 'stack';
    });

    it('should show the error screen instead of the generator', () => {
      wrapper = mountPage();

      expect(wrapper.findComponent(ErrorScreen).props('message')).toBe('it broke');
      expect(wrapper.findComponent(ErrorScreen).props('error')).toBe('stack');
      expect(isHidden('generator-stub')).toBe(true);
    });

    it('should clear the error from the close button', async () => {
      wrapper = mountPage();

      await wrapper.find('[data-testid=clear-error]').trigger('click');

      expect(clearError).toHaveBeenCalledTimes(1);
    });

    it('should stay on the progress screen when a run is in flight, error or not', () => {
      pageState.isRunning = true;

      wrapper = mountPage();

      expect(wrapper.findComponent(ErrorScreen).exists()).toBe(false);
      expect(wrapper.find('[data-testid=progress-stub]').exists()).toBe(true);
    });
  });

  describe('stopping a running report', () => {
    beforeEach(() => {
      pageState.isRunning = true;
      set(reportActivity, createMock<Activity>({ cancellable: true }));
    });

    async function askToStop(): Promise<void> {
      await wrapper.find('[data-testid=report-generation-cancel]').trigger('click');
    }

    it('should ask in place before stopping', async () => {
      wrapper = mountPage();

      await askToStop();

      expect(wrapper.find('[data-testid=report-generation-stop-confirm]').exists()).toBe(true);
      expect(wrapper.find('[data-testid=report-generation-cancel]').exists()).toBe(false);
      expect(cancel).not.toHaveBeenCalled();
    });

    it('should stop the report once confirmed', async () => {
      wrapper = mountPage();
      await askToStop();

      await wrapper.find('[data-testid=report-generation-stop]').trigger('click');

      expect(cancel).toHaveBeenCalledExactlyOnceWith(get(reportActivity));
      expect(wrapper.find('[data-testid=report-generation-stop-confirm]').exists()).toBe(false);
    });

    it('should keep running and bring the button back on keep running', async () => {
      wrapper = mountPage();
      await askToStop();

      await wrapper.find('[data-testid=report-generation-keep-running]').trigger('click');

      expect(cancel).not.toHaveBeenCalled();
      expect(wrapper.find('[data-testid=report-generation-cancel]').exists()).toBe(true);
    });

    it('should drop the question once the report can no longer be stopped', async () => {
      wrapper = mountPage();
      await askToStop();

      set(reportActivity, createMock<Activity>({ cancellable: false }));
      await nextTick();
      set(reportActivity, createMock<Activity>({ cancellable: true }));
      await nextTick();

      expect(wrapper.find('[data-testid=report-generation-stop-confirm]').exists()).toBe(false);
      expect(wrapper.find('[data-testid=report-generation-cancel]').exists()).toBe(true);
    });
  });

  it('should forward the generator events with their payloads', () => {
    wrapper = mountPage();
    const generator = wrapper.findComponent(ReportGenerator);

    generator.vm.$emit('generate', { end: 2, start: 1 });
    expect(generate).toHaveBeenCalledWith({ end: 2, start: 1 });

    generator.vm.$emit('export-data', { end: 2, start: 1 });
    expect(exportData).toHaveBeenCalledWith({ end: 2, start: 1 });
  });

  it('should keep the import disabled until a file is chosen', async () => {
    wrapper = mountPage();

    const confirm = wrapper.find('[data-testid=confirm-import]');
    expect(confirm.attributes('disabled')).toBeDefined();

    set(debugDataModel(), new File(['{}'], 'debug.json'));
    await nextTick();

    expect(confirm.attributes('disabled')).toBeUndefined();
  });

  it('should run the import from the dialog confirm button', async () => {
    wrapper = mountPage();
    set(debugDataModel(), new File(['{}'], 'debug.json'));
    await nextTick();

    await wrapper.find('[data-testid=confirm-import]').trigger('click');

    expect(handleImportComplete).toHaveBeenCalledTimes(1);
  });

  describe('report readiness banner', () => {
    it('should mount ReportReadinessBanner with the emitted range only after ReportGenerator emits update:range', async () => {
      wrapper = mountPage();
      expect(wrapper.findComponent(ReportReadinessBanner).exists()).toBe(false);

      wrapper.findComponent(ReportGenerator).vm.$emit('update:range', { end: 1710000000, start: 1700000000 });
      await nextTick();

      const banner = wrapper.findComponent(ReportReadinessBanner);
      expect(banner.exists()).toBe(true);
      expect(banner.props()).toStrictEqual({ endTs: 1710000000, startTs: 1700000000 });
    });

    it('should hide ReportReadinessBanner when the accounting update feature flag is off', async () => {
      pageState.accountingUpdateEnabled = false;
      wrapper = mountPage();
      wrapper.findComponent(ReportGenerator).vm.$emit('update:range', { end: 1710000000, start: 1700000000 });
      await nextTick();

      expect(wrapper.findComponent(ReportReadinessBanner).exists()).toBe(false);
    });

    it('should hide ReportReadinessBanner while a report is running or has an error', async () => {
      pageState.isRunning = true;
      wrapper = mountPage();
      wrapper.findComponent(ReportGenerator).vm.$emit('update:range', { end: 1710000000, start: 1700000000 });
      await nextTick();
      expect(wrapper.findComponent(ReportReadinessBanner).exists()).toBe(false);
      wrapper.unmount();

      pageState.isRunning = false;
      storeState.message = 'it broke';
      wrapper = mountPage();
      wrapper.findComponent(ReportGenerator).vm.$emit('update:range', { end: 1710000000, start: 1700000000 });
      await nextTick();
      expect(wrapper.findComponent(ReportReadinessBanner).exists()).toBe(false);
    });
  });
});

import type { LogService } from '@electron/main/log-service';
import type { BackendOptions } from '@shared/ipc';
import { assert } from '@rotki/common';

interface BackendHandlersCallbacks {
  restartSubprocesses: (options: Partial<BackendOptions>) => Promise<void>;
  sendIpcMessage: (channel: string, ...args: any[]) => void;
}

export class BackendHandlers {
  private callbacks: BackendHandlersCallbacks | null = null;
  private restarting = false;
  private startup?: Promise<boolean>;

  private get requireCallbacks(): BackendHandlersCallbacks {
    const callbacks = this.callbacks;
    assert(callbacks);
    return callbacks;
  }

  constructor(private readonly logger: LogService) {}

  initialize(callbacks: BackendHandlersCallbacks): void {
    this.callbacks = callbacks;
  }

  /** A replacement renderer may arrive before, during or after the initial startup IPC. */
  restartBackend = async (options: Partial<BackendOptions>, recovering = false): Promise<boolean> => {
    if (recovering && this.startup)
      return this.startup;

    if (this.restarting)
      return false;

    this.startup = this.start(options);
    const success = await this.startup;
    if (!success)
      this.startup = undefined;
    return success;
  };

  private async start(options: Partial<BackendOptions>): Promise<boolean> {
    this.logger.info(`Restarting backend with options: ${JSON.stringify(options)}`);

    this.restarting = true;
    try {
      this.logger.info('Starting backend process');
      await this.requireCallbacks.restartSubprocesses(options);
      return true;
    }
    catch (error: unknown) {
      this.logger.error(error);
      return false;
    }
    finally {
      this.restarting = false;
    }
  }
}

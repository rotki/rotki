import type { LogService } from '@electron/main/log-service';
import { AddressImportServer } from '@electron/main/address-import-server';
import { LOOPBACK_HOST } from '@shared/loopback';
import { selectPort } from '@shared/port-utils';
import { shell } from 'electron';

type WalletImportResult = { error: string } | { addresses: string[] };

const WALLET_IMPORT_TIMEOUT_MS = 120000;

export class WalletImportHandlers {
  private walletImportTimeout: NodeJS.Timeout | undefined;
  private pendingImport: Promise<WalletImportResult> | undefined;
  private importPageUrl: string | undefined;
  private readonly addressImportServer: AddressImportServer;

  constructor(
    private readonly logger: LogService,
  ) {
    this.addressImportServer = new AddressImportServer(logger);
  }

  /**
   * Opens the address import page and resolves with what it submits.
   *
   * @remarks
   * A call made while an import is pending shares it: the page posts one result, so every caller
   * receives that result, and the page is opened again in case its tab was closed.
   */
  importFromWallet = async (): Promise<WalletImportResult> => {
    if (this.pendingImport) {
      if (this.importPageUrl) {
        shell.openExternal(this.importPageUrl).catch((error) => {
          this.logger.error('Could not reopen the address import page:', error);
        });
      }
      return this.pendingImport;
    }

    this.pendingImport = this.runImport().finally(() => {
      this.pendingImport = undefined;
      this.importPageUrl = undefined;
      this.cleanup();
      this.addressImportServer.stop();
    });
    return this.pendingImport;
  };

  private async runImport(): Promise<WalletImportResult> {
    try {
      const portNumber = await selectPort(40000, LOOPBACK_HOST);
      return await new Promise((resolve) => {
        this.addressImportServer.start(
          addresses => resolve({ addresses }),
          portNumber,
        )
          .then(async (port) => {
            this.importPageUrl = `http://${LOOPBACK_HOST}:${port}`;
            await shell.openExternal(this.importPageUrl);
          })
          .catch((error) => {
            resolve({ error: error.message });
          });

        this.walletImportTimeout = setTimeout(() => {
          resolve({ error: 'waiting timeout' });
        }, WALLET_IMPORT_TIMEOUT_MS);
      });
    }
    catch (error: any) {
      return { error: error.message };
    }
  }

  cleanup(): void {
    if (this.walletImportTimeout) {
      clearTimeout(this.walletImportTimeout);
      this.walletImportTimeout = undefined;
    }
  }
}

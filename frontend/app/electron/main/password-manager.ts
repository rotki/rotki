import type { Credentials } from '@shared/ipc';
import { Buffer } from 'node:buffer';
import path from 'node:path';
import { PasswordStore } from '@electron/main/password-store';
import { app, safeStorage } from 'electron';

const ENCODING = 'latin1';

export class PasswordManager {
  private readonly store = new PasswordStore(path.join(app.getPath('userData'), 'config.json'));
  /** Only the most recent save for each profile may finish after an OS keyring prompt. */
  private readonly pendingSaves = new Map<string, symbol>();

  private readonly getEncryptionAvailability = async (): Promise<boolean> => safeStorage.isAsyncEncryptionAvailable();

  private readonly encryptPassword = async (password: string): Promise<string> =>
    (await safeStorage.encryptStringAsync(password)).toString(ENCODING);

  private readonly clearPassword = () => {
    this.store.clear();
  };

  private readonly hasStoredPassword = (key: string): boolean => Boolean(this.store.get(key));

  private readonly hasAnyStoredPassword = (): boolean => !this.store.isEmpty();

  /**
   * Decrypts a stored password, saving it again when its key has been rotated.
   *
   * @remarks
   * Passwords saved before Electron 45 were written by the synchronous `encryptString`, which the
   * async decrypt still reads.
   */
  private readonly getPassword = async (key: string): Promise<string> => {
    const buffer = this.store.get(key);
    if (!buffer)
      return '';

    const { result, shouldReEncrypt } = await safeStorage.decryptStringAsync(Buffer.from(buffer, ENCODING));
    if (shouldReEncrypt) {
      const rotated = await this.encryptPassword(result);
      if (this.store.get(key) === buffer)
        this.store.set(key, rotated);
    }

    return result;
  };

  async storePassword({ username, password }: Credentials): Promise<boolean> {
    const save = Symbol('password save');
    this.pendingSaves.set(username, save);
    try {
      if (!(await this.getEncryptionAvailability()) || this.pendingSaves.get(username) !== save)
        return false;

      const encrypted = await this.encryptPassword(password);
      if (this.pendingSaves.get(username) !== save)
        return false;

      this.store.set(username, encrypted);
      return true;
    }
    finally {
      if (this.pendingSaves.get(username) === save)
        this.pendingSaves.delete(username);
    }
  }

  /**
   * Reads back a password saved by {@link storePassword}.
   *
   * @remarks
   * The on-disk store is probed before `safeStorage`, because touching `safeStorage` can raise an
   * OS keyring prompt. A user who never opted into saving a password must never see that prompt,
   * so the order of these two guards is the behaviour, not an optimization.
   *
   * @returns the decrypted password, or an empty string when none is stored for this user or the
   * platform cannot decrypt it.
   */
  async retrievePassword(username: string): Promise<string> {
    if (!this.hasStoredPassword(username))
      return '';

    if (!(await this.getEncryptionAvailability()))
      return '';

    return this.getPassword(username);
  }

  /**
   * Removes every saved password.
   *
   * @remarks
   * Clearing the on-disk store needs no `safeStorage`, so the emptiness check keeps a user with
   * nothing saved from being shown an OS keyring prompt on their way out.
   */
  async clearPasswords(): Promise<void> {
    this.pendingSaves.clear();
    if (this.hasAnyStoredPassword())
      this.clearPassword();
  }
}

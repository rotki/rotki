import { Buffer } from 'node:buffer';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { PasswordManager } from './password-manager';

const ENCODING = 'latin1';

interface DecryptResult {
  result: string;
  shouldReEncrypt: boolean;
}

const { isAsyncEncryptionAvailable, encryptStringAsync, decryptStringAsync, backing } = vi.hoisted(() => {
  const backing: { data: Record<string, string> } = { data: {} };
  return {
    isAsyncEncryptionAvailable: vi.fn<() => Promise<boolean>>(),
    encryptStringAsync: vi.fn<(value: string) => Promise<Buffer>>(),
    decryptStringAsync: vi.fn<(buffer: Buffer) => Promise<DecryptResult>>(),
    backing,
  };
});

vi.mock('electron', () => ({
  app: { getPath: vi.fn<() => string>(() => '/tmp/rotki-test-user-data') },
  safeStorage: { isAsyncEncryptionAvailable, encryptStringAsync, decryptStringAsync },
}));

vi.mock('@electron/main/password-store', () => ({
  PasswordStore: class {
    get(key: string): string | undefined {
      return backing.data[key];
    }

    set(key: string, value: string): void {
      backing.data[key] = value;
    }

    isEmpty(): boolean {
      return Object.keys(backing.data).length === 0;
    }

    clear(): void {
      backing.data = {};
    }
  },
}));

describe('passwordManager', () => {
  let manager: PasswordManager;

  beforeEach(() => {
    vi.clearAllMocks();
    backing.data = {};
    manager = new PasswordManager();
  });

  describe('retrievePassword', () => {
    it('should not touch safeStorage when no password is stored for the user', async () => {
      const password = await manager.retrievePassword('alice');

      expect(password).toBe('');
      expect(isAsyncEncryptionAvailable).not.toHaveBeenCalled();
      expect(decryptStringAsync).not.toHaveBeenCalled();
    });

    it('should not touch safeStorage when a different user has a stored password', async () => {
      backing.data.bob = 'encrypted-blob-for-bob';

      const password = await manager.retrievePassword('alice');

      expect(password).toBe('');
      expect(isAsyncEncryptionAvailable).not.toHaveBeenCalled();
      expect(decryptStringAsync).not.toHaveBeenCalled();
    });

    it('should decrypt the stored password when one exists', async () => {
      backing.data.alice = 'encrypted-blob';
      isAsyncEncryptionAvailable.mockResolvedValue(true);
      decryptStringAsync.mockResolvedValue({ result: 's3cret', shouldReEncrypt: false });

      const password = await manager.retrievePassword('alice');

      expect(password).toBe('s3cret');
      expect(isAsyncEncryptionAvailable).toHaveBeenCalledOnce();
      expect(decryptStringAsync).toHaveBeenCalledWith(Buffer.from('encrypted-blob', ENCODING));
      expect(encryptStringAsync).not.toHaveBeenCalled();
      expect(backing.data.alice).toBe('encrypted-blob');
    });

    it('should save the password again when its key was rotated', async () => {
      backing.data.alice = 'old-blob';
      isAsyncEncryptionAvailable.mockResolvedValue(true);
      decryptStringAsync.mockResolvedValue({ result: 's3cret', shouldReEncrypt: true });
      encryptStringAsync.mockResolvedValue(Buffer.from('new-blob', ENCODING));

      const password = await manager.retrievePassword('alice');

      expect(password).toBe('s3cret');
      expect(encryptStringAsync).toHaveBeenCalledWith('s3cret');
      expect(backing.data.alice).toBe('new-blob');
    });

    it('should not decrypt when encryption is unavailable even if a password is stored', async () => {
      backing.data.alice = 'encrypted-blob';
      isAsyncEncryptionAvailable.mockResolvedValue(false);

      const password = await manager.retrievePassword('alice');

      expect(password).toBe('');
      expect(decryptStringAsync).not.toHaveBeenCalled();
    });
  });

  describe('storePassword', () => {
    it('should encrypt and store the password when encryption is available', async () => {
      isAsyncEncryptionAvailable.mockResolvedValue(true);
      encryptStringAsync.mockResolvedValue(Buffer.from('encrypted', ENCODING));

      const success = await manager.storePassword({ username: 'alice', password: 's3cret' });

      expect(success).toBe(true);
      expect(encryptStringAsync).toHaveBeenCalledWith('s3cret');
      expect(backing.data.alice).toBe('encrypted');
    });

    it('should not store the password when encryption is unavailable', async () => {
      isAsyncEncryptionAvailable.mockResolvedValue(false);

      const success = await manager.storePassword({ username: 'alice', password: 's3cret' });

      expect(success).toBe(false);
      expect(encryptStringAsync).not.toHaveBeenCalled();
      expect(backing.data.alice).toBeUndefined();
    });
  });

  describe('clearPasswords', () => {
    it('should not touch safeStorage when there is nothing stored', async () => {
      await manager.clearPasswords();

      expect(isAsyncEncryptionAvailable).not.toHaveBeenCalled();
    });

    it('should clear stored passwords when present', async () => {
      backing.data.alice = 'encrypted-blob';

      await manager.clearPasswords();

      expect(backing.data).toStrictEqual({});
    });
  });
});

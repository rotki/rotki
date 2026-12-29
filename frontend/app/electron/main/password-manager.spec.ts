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

    it('should not restore a saved password cleared during key rotation', async () => {
      backing.data.alice = 'old-blob';
      isAsyncEncryptionAvailable.mockResolvedValue(true);
      decryptStringAsync.mockResolvedValue({ result: 'first', shouldReEncrypt: true });
      encryptStringAsync.mockImplementationOnce(async () => {
        await manager.clearPasswords();
        return Buffer.from('rotated', ENCODING);
      });

      await manager.retrievePassword('alice');

      expect(backing.data).toStrictEqual({});
    });

    it('should keep a replacement saved while the original password was being decrypted', async () => {
      backing.data.alice = 'old-blob';
      isAsyncEncryptionAvailable.mockResolvedValue(true);
      decryptStringAsync.mockImplementationOnce(async () => {
        await manager.storePassword({ username: 'alice', password: 'second' });
        return { result: 'first', shouldReEncrypt: true };
      });
      encryptStringAsync.mockImplementation(async value => Buffer.from(`encrypted-${value}`, ENCODING));

      await manager.retrievePassword('alice');

      expect(backing.data.alice).toBe('encrypted-second');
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
    it('should respect a clear while checking availability for the first save', async () => {
      isAsyncEncryptionAvailable.mockImplementationOnce(async () => {
        await manager.clearPasswords();
        return true;
      });
      encryptStringAsync.mockResolvedValue(Buffer.from('first', ENCODING));

      const saved = await manager.storePassword({ username: 'alice', password: 'first' });

      expect(backing.data).toStrictEqual({});
      expect(saved).toBe(false);
      expect(encryptStringAsync).not.toHaveBeenCalled();
    });

    it('should discard a pending save when passwords are cleared during encryption', async () => {
      isAsyncEncryptionAvailable.mockResolvedValue(true);
      encryptStringAsync.mockImplementationOnce(async () => {
        await manager.clearPasswords();
        return Buffer.from('first', ENCODING);
      });

      const saved = await manager.storePassword({ username: 'alice', password: 'first' });

      expect(backing.data).toStrictEqual({});
      expect(saved).toBe(false);
    });

    it('should keep the latest save per profile regardless of completion order', async () => {
      isAsyncEncryptionAvailable.mockResolvedValue(true);
      encryptStringAsync.mockImplementation(async value => Buffer.from(`encrypted-${value}`, ENCODING));
      encryptStringAsync.mockImplementationOnce(async () => {
        await manager.storePassword({ username: 'alice', password: 'second' });
        return Buffer.from('encrypted-first', ENCODING);
      });

      const [alice, bob] = await Promise.all([
        manager.storePassword({ username: 'alice', password: 'first' }),
        manager.storePassword({ username: 'bob', password: 'other' }),
      ]);

      expect(backing.data).toStrictEqual({ alice: 'encrypted-second', bob: 'encrypted-other' });
      expect(alice).toBe(false);
      expect(bob).toBe(true);
    });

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

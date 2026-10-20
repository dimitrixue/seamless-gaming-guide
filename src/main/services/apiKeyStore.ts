import { readFile, writeFile, mkdir, rm } from 'node:fs/promises';
import { join } from 'node:path';
import type { KeyStatus } from '../../shared/types';
import { UserError } from './errors';
interface CryptoStore { isEncryptionAvailable(): boolean; encryptString(value: string): Buffer; decryptString(value: Buffer): string }
export class ApiKeyStore {
  private key?: string;
  private storage: KeyStatus['storage'] = 'none';
  constructor(private dir: string, private crypto: CryptoStore) {}
  async load(environmentKey?: string) {
    if (environmentKey) { this.key = environmentKey; this.storage = 'environment'; return; }
    if (!this.crypto.isEncryptionAvailable()) return;
    try { this.key = this.crypto.decryptString(await readFile(join(this.dir, 'credential.bin'))); this.storage = 'encrypted'; }
    catch { /* Missing or unreadable encrypted credential: ask for configuration. */ }
  }
  get() { return this.key; }
  status(): KeyStatus { return { configured: !!this.key, storage: this.storage, secureAvailable: this.crypto.isEncryptionAvailable() }; }
  async save(value: unknown) {
    if (typeof value !== 'string' || !/^sk-[A-Za-z0-9_-]{10,200}$/.test(value.trim())) throw new UserError('请输入有效格式的 DeepSeek API Key。');
    const key = value.trim();
    if (this.crypto.isEncryptionAvailable()) {
      try { await mkdir(this.dir, { recursive: true }); await writeFile(join(this.dir, 'credential.bin'), this.crypto.encryptString(key)); }
      catch { throw new UserError('密钥加密保存失败，请重试。'); }
      this.storage = 'encrypted';
    } else { this.storage = 'memory'; }
    this.key = key; return this.status();
  }
  async clear() {
    await rm(join(this.dir, 'credential.bin'), { force: true });
    this.key = undefined; this.storage = 'none'; return this.status();
  }
}

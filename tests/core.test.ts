import { describe, it, expect, vi } from 'vitest';
import { mkdtemp, readFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { AnalysisSession } from '../src/main/services/session';
import { parseHint, requestCompletion, analyzeImage, ENDPOINT, MODEL } from '../src/main/services/deepseekClient';
import { ApiKeyStore } from '../src/main/services/apiKeyStore';
import { detectMime, validateSize } from '../src/main/services/imageValidation';
import { statusError, safeError } from '../src/main/services/errors';
import { offlineHint } from '../src/main/services/offline';
describe('分层会话', () => {
  it('逐级按需调用，L3后拒绝；重新分析回到L1，切图清空', async () => {
    const s = new AnalysisSession(); s.select('a', 'real');
    const provider = vi.fn(async (level: number) => offlineHint(level));
    for (let level = 1; level <= 3; level++) { await s.run(false, provider); expect(s.snapshot().hints.length).toBe(level); }
    await expect(s.run(false, provider)).rejects.toThrow('L3'); expect(provider).toHaveBeenCalledTimes(3);
    await s.run(true, provider); expect(s.snapshot().hints.map(h=>h.hint_level)).toEqual([1]);
    s.select('b','real'); expect(s.snapshot().hints).toEqual([]);
  });
  it('废弃切图后的过期响应，禁止重复点击，失败允许重试同一等级', async () => {
    const s = new AnalysisSession(); s.select('a','real');
    let complete!: (h: ReturnType<typeof offlineHint>) => void;
    const pending = s.run(false, () => new Promise(resolve => { complete = resolve; }));
    await expect(s.run(false, async l => offlineHint(l))).rejects.toThrow('正在进行');
    s.select('b','real'); complete(offlineHint(1)); await expect(pending).rejects.toThrow('丢弃');
    expect(s.snapshot().selected).toBe('b'); expect(s.snapshot().hints).toEqual([]);
    await expect(s.run(false, async () => { throw statusError(429); })).rejects.toThrow('频繁');
    expect(s.snapshot().busy).toBe(false); await s.run(false, async l=>offlineHint(l)); expect(s.snapshot().hints[0].hint_level).toBe(1);
  });
  it('取消请求后返回的结果不写入', async () => {
    const s = new AnalysisSession(); s.select('a','real');
    const pending = s.run(false, async (_l,_p,signal) => { s.cancel(); expect(signal.aborted).toBe(true); return offlineHint(1); });
    await expect(pending).rejects.toThrow('取消'); expect(s.snapshot().hints).toEqual([]);
  });
});
describe('模型响应和真实请求边界', () => {
  it('验证JSON、空内容、枚举与层级；忽略额外字段', () => {
    expect(parseHint(JSON.stringify({...offlineHint(1), secret:'test'}),1)).not.toHaveProperty('secret');
    for (const content of ['',undefined,'not json','{}',JSON.stringify({...offlineHint(1),confidence:'certain'}),JSON.stringify(offlineHint(2))]) expect(()=>parseHint(content,1)).toThrow();
    const {hint_level: _level, ...withoutLevel} = offlineHint(1);
    expect(parseHint(JSON.stringify(withoutLevel),2).hint_level).toBe(2);
  });
  it('无密钥不请求，网络与状态码映射不回显API正文', async () => {
    const fetcher = vi.fn(); const signal = new AbortController().signal;
    await expect(requestCompletion(undefined,[],signal,fetcher)).rejects.toThrow('配置'); expect(fetcher).not.toHaveBeenCalled();
    for (const code of [400,401,402,403,413,422,429,500,503]) {
      fetcher.mockResolvedValueOnce(new Response('private api error',{status:code}));
      await expect(requestCompletion('sk-test',[],signal,fetcher)).rejects.toThrow(statusError(code).message);
    }
    fetcher.mockRejectedValueOnce(new Error('private key in raw error')); await expect(requestCompletion('sk-test',[],signal,fetcher)).rejects.toThrow('网络');
    expect(safeError(new Error('sensitive'))).not.toContain('sensitive');
  });
  it('固定官方endpoint和模型，一次只发送当前等级、历史和JPEG', async () => {
    const fetcher = vi.fn().mockResolvedValue(new Response(JSON.stringify({choices:[{message:{content:JSON.stringify(offlineHint(2))}}]})));
    await analyzeImage('sk-unit-test','data:image/jpeg;base64,dGVzdA==','游戏','背景',2,[offlineHint(1)],new AbortController().signal,fetcher);
    const [url, init] = fetcher.mock.calls[0]; expect(url).toBe(ENDPOINT);
    const body = JSON.parse(init.body); expect(body.model).toBe(MODEL); expect(body.messages[1].content[1].image_url.detail).toBe('high');
    const prompt = JSON.parse(body.messages[1].content[0].text); expect(prompt.requested_level).toBe(2); expect(prompt.previous_hints).toHaveLength(1);
  });
  it('超时和主动取消给出不同友好错误', async () => {
    const controller = new AbortController(); controller.abort();
    await expect(requestCompletion('sk-test',[],controller.signal,vi.fn().mockRejectedValue(new Error()))).rejects.toThrow('取消');
    const pending = requestCompletion('sk-test',[],new AbortController().signal,((_url, init) => new Promise((_resolve,reject) => { init!.signal!.addEventListener('abort',()=>reject(new Error())); })), 5);
    await expect(pending).rejects.toThrow('55 秒');
  });
});
describe('图片与凭据', () => {
  it('依据文件字节识别MIME并拒绝超大或空文件', () => {
    expect(detectMime(Buffer.from([137,80,78,71,13,10,26,10]))).toBe('image/png');
    expect(detectMime(Buffer.from([255,216,255]))).toBe('image/jpeg');
    expect(detectMime(Buffer.from('RIFF0000WEBP'))).toBe('image/webp');
    expect(()=>detectMime(Buffer.from('GIF89a'))).toThrow('格式'); expect(()=>detectMime(Buffer.from('<svg/>'))).toThrow();
    for (const size of [0,16*1024*1024]) expect(()=>validateSize(size)).toThrow(); expect(()=>validateSize(15*1024*1024)).not.toThrow();
  });
  it('加密存储，状态不含密钥，清除删除密文；无系统加密时只留内存', async () => {
    const dir = await mkdtemp(join(tmpdir(),'yinduren-'));
    const secret = 'sk-unit-test-only-123';
    const crypto = { isEncryptionAvailable:()=>true, encryptString:(s:string)=>Buffer.from([...s].reverse().join('')), decryptString:(b:Buffer)=>[...b.toString()].reverse().join('') };
    try {
      const store = new ApiKeyStore(dir,crypto); await store.save(secret);
      expect(JSON.stringify(store.status())).not.toContain(secret); expect((await readFile(join(dir,'credential.bin'))).toString()).not.toBe(secret);
      const loaded = new ApiKeyStore(dir,crypto); await loaded.load(); expect(loaded.get()).toBe(secret);
      await loaded.clear(); expect(loaded.status().configured).toBe(false); await expect(readFile(join(dir,'credential.bin'))).rejects.toThrow();
      const memory = new ApiKeyStore(dir,{...crypto,isEncryptionAvailable:()=>false}); await memory.save(secret); expect(memory.status().storage).toBe('memory'); await expect(readFile(join(dir,'credential.bin'))).rejects.toThrow();
    } finally { await rm(dir,{recursive:true,force:true}); }
  });
});

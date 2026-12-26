using System;
using System.Collections.Concurrent;
using System.IO;
using System.Net.Http;
using System.Text;
using System.Threading;

namespace BannerlordGuideTelemetry
{
    /// <summary>
    /// 双通道遥测发布器：
    ///  - 游戏主线程只调用 TryPublish（有界队列 TryAdd，队列满直接丢弃，绝不阻塞游戏帧）；
    ///  - 独立后台线程消费队列：优先 POST 到统一服务 127.0.0.1:17890/api/v1/telemetry，
    ///    失败静默退避 10 秒（不刷日志、不重试风暴）；
    ///  - 可选节流落盘 telemetry_state.json 供 adapter.py 离线联调。
    ///
    /// 生命周期：队列/令牌源是可变字段，每次 Start() 都重建。
    /// 读档 / 退回主菜单后 OnGameEnd 调用 Stop() 只是结束当前一轮消费；
    /// 下一次 OnGameStart -> Start() 会重新拉起全新队列与后台线程，
    /// 不会出现 BlockingCollection.CompleteAdding() 永久封口导致的遥测失灵。
    /// </summary>
    public static class TelemetryPublisher
    {
        private static readonly object LifecycleLock = new object();
        private static BlockingCollection<string> _queue;
        private static CancellationTokenSource _cts;
        private static Thread _worker;
        private static volatile bool _running;
        private static HttpClient _client;
        private static DateTime _lastDumpUtc = DateTime.MinValue;
        private static string _endpoint = "http://127.0.0.1:17890/api/v1/telemetry";

        public static void Start()
        {
            lock (LifecycleLock)
            {
                if (_running)
                {
                    return;
                }
                _running = true;
                _endpoint = (TelemetryConfig.Instance.ServerUrl ?? "http://127.0.0.1:17890").TrimEnd('/') + "/api/v1/telemetry";
                // 每次启动重建队列与取消令牌：彻底规避 CompleteAdding 后无法再次入队的死局
                var queue = new BlockingCollection<string>(8);
                var cts = new CancellationTokenSource();
                HttpClient client = null;
                try
                {
                    client = new HttpClient
                    {
                        Timeout = TimeSpan.FromMilliseconds(800),
                    };
                }
                catch (Exception)
                {
                    client = null;
                }
                _queue = queue;
                _cts = cts;
                _client = client;
                // 把本次创建的局部 queue/cts/client 通过闭包传给工作线程：
                // Stop() 清空静态字段后，本轮 WorkerLoop 仍持有自己的引用，绝无空引用竞态
                _worker = new Thread(() => WorkerLoop(queue, cts, client))
                {
                    IsBackground = true,
                    Name = "BannerlordGuideTelemetry.Publisher",
                };
                _worker.Start();
            }
        }

        public static void Stop()
        {
            Thread workerToJoin = null;
            BlockingCollection<string> queueToClose = null;
            CancellationTokenSource ctsToCancel = null;
            HttpClient clientToDispose = null;
            lock (LifecycleLock)
            {
                if (!_running)
                {
                    return;
                }
                _running = false;
                workerToJoin = _worker;
                queueToClose = _queue;
                ctsToCancel = _cts;
                clientToDispose = _client;
                _worker = null;
                _queue = null;
                _cts = null;
                _client = null;
            }
            try
            {
                ctsToCancel?.Cancel();
            }
            catch (Exception)
            {
            }
            try
            {
                queueToClose?.CompleteAdding();
            }
            catch (Exception)
            {
            }
            try
            {
                if (workerToJoin != null && workerToJoin.IsAlive && workerToJoin != Thread.CurrentThread)
                {
                    workerToJoin.Join(1500);
                }
            }
            catch (Exception)
            {
            }
            try
            {
                clientToDispose?.Dispose();
            }
            catch (Exception)
            {
            }
            try
            {
                ctsToCancel?.Dispose();
            }
            catch (Exception)
            {
            }
        }

        /// <summary>主线程入队（非阻塞）。返回 false 表示队列满（本帧丢弃，正常降级）。</summary>
        public static bool TryPublish(string frameJson)
        {
            if (!_running || string.IsNullOrEmpty(frameJson))
            {
                return false;
            }
            BlockingCollection<string> queue = _queue;
            if (queue == null || queue.IsAddingCompleted)
            {
                return false;
            }
            try
            {
                return queue.TryAdd(frameJson);
            }
            catch (Exception)
            {
                return false;
            }
        }

        /// <summary>
        /// 工作循环只消费 Start() 通过闭包传入的本轮 queue/cts/client，
        /// 不再读取可能被 Stop() 清空的静态字段（P2 竞态修复）。
        /// </summary>
        private static void WorkerLoop(
            BlockingCollection<string> queue,
            CancellationTokenSource cts,
            HttpClient client)
        {
            DateTime nextNetworkAttemptUtc = DateTime.MinValue;
            while (_running)
            {
                string frame = null;
                try
                {
                    CancellationToken token = cts != null ? cts.Token : CancellationToken.None;
                    if (!queue.TryTake(out frame, 500, token))
                    {
                        continue;
                    }
                }
                catch (OperationCanceledException)
                {
                    return;
                }
                catch (Exception)
                {
                    if (!_running)
                    {
                        return;
                    }
                    Thread.Sleep(200);
                    continue;
                }

                if (frame == null)
                {
                    continue;
                }

                if (client != null && DateTime.UtcNow >= nextNetworkAttemptUtc)
                {
                    bool pushed = false;
                    try
                    {
                        using (var content = new StringContent(frame, Encoding.UTF8, "application/json"))
                        using (var resp = client.PostAsync(_endpoint, content).GetAwaiter().GetResult())
                        {
                            pushed = resp.IsSuccessStatusCode;
                        }
                    }
                    catch (Exception)
                    {
                        pushed = false;
                    }

                    if (!pushed)
                    {
                        // 静默退避：失败后 10 秒内不再尝试网络，避免在游戏内刷错误
                        nextNetworkAttemptUtc = DateTime.UtcNow.AddMilliseconds(10000);
                    }
                }

                DumpIfEnabled(frame);
            }
        }

        private static void DumpIfEnabled(string frame)
        {
            if (!TelemetryConfig.Instance.DumpState)
            {
                return;
            }
            var now = DateTime.UtcNow;
            if ((now - _lastDumpUtc).TotalMilliseconds < 900)
            {
                return;
            }
            _lastDumpUtc = now;
            try
            {
                string path = TelemetryConfig.Instance.ResolvedDumpPath();
                Directory.CreateDirectory(Path.GetDirectoryName(path) ?? ".");
                string tmp = path + ".tmp";
                // 必须使用不带 BOM 的 UTF-8（.NET Framework 的 Encoding.UTF8 会写 BOM，
                // 导致 Python json.load / adapter.py read_raw 直接 JSONDecodeError 断链）
                File.WriteAllText(tmp, frame, new UTF8Encoding(false));
                if (File.Exists(path))
                {
                    File.Replace(tmp, path, null);
                }
                else
                {
                    // 首次落盘目标文件尚不存在：File.Replace 必抛 FileNotFoundException，
                    // 这里直接用 File.Move 避免永远只剩 .tmp 的断链
                    File.Move(tmp, path);
                }
            }
            catch (Exception)
            {
                // 落盘失败静默忽略
            }
        }
    }
}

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
    /// </summary>
    public static class TelemetryPublisher
    {
        private static readonly BlockingCollection<string> Queue = new BlockingCollection<string>(8);
        private static Thread _worker;
        private static volatile bool _running;
        private static HttpClient _client;
        private static DateTime _lastDumpUtc = DateTime.MinValue;
        private static string _endpoint = "http://127.0.0.1:17890/api/v1/telemetry";

        public static void Start()
        {
            if (_running)
            {
                return;
            }
            _running = true;
            _endpoint = (TelemetryConfig.Instance.ServerUrl ?? "http://127.0.0.1:17890").TrimEnd('/') + "/api/v1/telemetry";
            try
            {
                _client = new HttpClient
                {
                    Timeout = TimeSpan.FromMilliseconds(800),
                };
            }
            catch (Exception)
            {
                _client = null;
            }
            _worker = new Thread(WorkerLoop)
            {
                IsBackground = true,
                Name = "BannerlordGuideTelemetry.Publisher",
            };
            _worker.Start();
        }

        public static void Stop()
        {
            _running = false;
            try
            {
                Queue.CompleteAdding();
            }
            catch (Exception)
            {
            }
            try
            {
                if (_worker != null && _worker.IsAlive && _worker != Thread.CurrentThread)
                {
                    _worker.Join(1500);
                }
            }
            catch (Exception)
            {
            }
            _worker = null;
            try
            {
                _client?.Dispose();
            }
            catch (Exception)
            {
            }
            _client = null;
        }

        /// <summary>主线程入队（非阻塞）。返回 false 表示队列满（本帧丢弃，正常降级）。</summary>
        public static bool TryPublish(string frameJson)
        {
            if (!_running || string.IsNullOrEmpty(frameJson))
            {
                return false;
            }
            try
            {
                return Queue.TryAdd(frameJson);
            }
            catch (Exception)
            {
                return false;
            }
        }

        private static void WorkerLoop()
        {
            DateTime nextNetworkAttemptUtc = DateTime.MinValue;
            while (_running)
            {
                string frame = null;
                try
                {
                    if (!Queue.TryTake(out frame, 500))
                    {
                        continue;
                    }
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

                if (_client != null && DateTime.UtcNow >= nextNetworkAttemptUtc)
                {
                    bool pushed = false;
                    try
                    {
                        using (var content = new StringContent(frame, Encoding.UTF8, "application/json"))
                        using (var resp = _client.PostAsync(_endpoint, content).GetAwaiter().GetResult())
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
                File.WriteAllText(tmp, frame, Encoding.UTF8);
                File.Replace(tmp, path, null);
            }
            catch (Exception)
            {
                // 落盘失败静默忽略
            }
        }
    }
}

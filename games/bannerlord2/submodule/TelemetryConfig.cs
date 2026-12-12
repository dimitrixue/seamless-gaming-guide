using System;
using System.IO;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace BannerlordGuideTelemetry
{
    /// <summary>
    /// 可选本地配置文件（与 DLL 同目录，即游戏 Modules/BannerlordGuideTelemetry/BannerlordGuideTelemetry.Settings.json）。
    /// 不存在时使用以下默认值。所有字段均可省略。
    /// </summary>
    public sealed class TelemetryConfig
    {
        public static TelemetryConfig Instance { get; private set; } = new TelemetryConfig();

        /// <summary>统一服务网关（core/server.py）。</summary>
        public string ServerUrl { get; set; } = "http://127.0.0.1:17890";

        /// <summary>总开关；关闭后不采集、不推送（纯只读安全默认）。</summary>
        public bool Enabled { get; set; } = true;

        /// <summary>可选调试落盘 telemetry_state.json（供 games/bannerlord2/adapter.py 文件桥接离线调试）。</summary>
        public bool DumpState { get; set; } = false;

        /// <summary>落盘路径；为空时使用游戏根目录旁的 %LOCALAPPDATA%\BannerlordGuideTelemetry\telemetry_state.json。</summary>
        public string DumpPath { get; set; } = "";

        /// <summary>大地图采样周期（秒）。</summary>
        public double CampaignIntervalSec { get; set; } = 1.0;

        /// <summary>战场/城内采样周期（秒）。</summary>
        public double MissionIntervalSec { get; set; } = 0.25;

        /// <summary>大地图附近实体扫描半径（地图单位）。</summary>
        public double NearbyRadius { get; set; } = 12.0;

        public static void Load()
        {
            try
            {
                string baseDir = AppDomain.CurrentDomain.BaseDirectory;
                string gameRoot = Path.GetFullPath(Path.Combine(baseDir, "..", ".."));
                string path = Path.Combine(gameRoot, "Modules", "BannerlordGuideTelemetry", "BannerlordGuideTelemetry.Settings.json");
                if (File.Exists(path))
                {
                    var cfg = JsonConvert.DeserializeObject<TelemetryConfig>(File.ReadAllText(path, System.Text.Encoding.UTF8));
                    if (cfg != null)
                    {
                        Instance = cfg;
                    }
                }
            }
            catch (Exception)
            {
                // 配置读取失败静默回退默认值，绝不影响游戏运行
            }
        }

        public string ResolvedDumpPath()
        {
            if (!string.IsNullOrWhiteSpace(DumpPath))
            {
                return DumpPath;
            }
            return Path.Combine(
                Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData),
                "BannerlordGuideTelemetry",
                "telemetry_state.json");
        }
    }
}

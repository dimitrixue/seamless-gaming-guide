using System;
using System.IO;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;

namespace BannerlordGuideTelemetry
{
    /// <summary>
    /// 可选本地配置文件（位于模块目录 Modules/BannerlordGuideTelemetry/BannerlordGuideTelemetry.Settings.json）。
    /// 不存在时使用以下默认值。所有字段均可省略。
    /// 字段全部声明 snake_case 的 [JsonProperty] 映射，与 deploy_submodule.ps1 生成的模板键名严格一致；
    /// 缺失该映射时 Newtonsoft.Json 无法匹配下划线键，会静默退回默认值（看似“配置不生效”）。
    /// </summary>
    public sealed class TelemetryConfig
    {
        public static TelemetryConfig Instance { get; private set; } = new TelemetryConfig();

        /// <summary>统一服务网关（core/server.py）。</summary>
        [JsonProperty("server_url")]
        public string ServerUrl { get; set; } = "http://127.0.0.1:17890";

        /// <summary>总开关；关闭后不采集、不推送（纯只读安全默认）。</summary>
        [JsonProperty("enabled")]
        public bool Enabled { get; set; } = true;

        /// <summary>可选调试落盘 telemetry_state.json（供 games/bannerlord2/adapter.py 文件桥接离线调试）。</summary>
        [JsonProperty("dump_state")]
        public bool DumpState { get; set; } = false;

        /// <summary>落盘路径；为空时使用 %LOCALAPPDATA%\BannerlordGuideTelemetry\telemetry_state.json。</summary>
        [JsonProperty("dump_path")]
        public string DumpPath { get; set; } = "";

        /// <summary>大地图采样周期（秒）。</summary>
        [JsonProperty("campaign_interval_sec")]
        public double CampaignIntervalSec { get; set; } = 1.0;

        /// <summary>战场/城内采样周期（秒）。</summary>
        [JsonProperty("mission_interval_sec")]
        public double MissionIntervalSec { get; set; } = 0.25;

        /// <summary>大地图附近实体扫描半径（地图单位）。</summary>
        [JsonProperty("nearby_radius")]
        public double NearbyRadius { get; set; } = 12.0;

        /// <summary>测试环境开关：模块加载时补触发原生命令注册（v1.5.7 发行版移除控制台 UI 后，
        /// CommandLineFunctionality.CollectCommandLineFunctions() 无人调用，BLGM /systemconsole
        /// 的 gm.* 命令因此失效）。默认 false：发布态零额外引擎写入；仅测试环境在 Settings.json 开启。</summary>
        [JsonProperty("enable_console_command_registration")]
        public bool EnableConsoleCommandRegistration { get; set; } = false;

        /// <summary>候选配置路径：按程序集实际位置向上定位模块目录，兼容非默认安装路径/创意工坊路径。</summary>
        private static string[] CandidateConfigPaths()
        {
            var candidates = new System.Collections.Generic.List<string>();
            try
            {
                string asmDir = Path.GetDirectoryName(typeof(TelemetryConfig).Assembly.Location);
                if (!string.IsNullOrEmpty(asmDir))
                {
                    // 标准结构：<模块>\bin\Win64_Shipping_Client\<dll> → 上两级即模块目录
                    string moduleDir = Path.GetFullPath(Path.Combine(asmDir, "..", ".."));
                    candidates.Add(Path.Combine(moduleDir, "BannerlordGuideTelemetry.Settings.json"));
                }
            }
            catch (Exception)
            {
            }
            try
            {
                // 兼容旧版按游戏根目录推路径的方式（非标准部署兜底）
                string baseDir = AppDomain.CurrentDomain.BaseDirectory;
                string gameRoot = Path.GetFullPath(Path.Combine(baseDir, "..", ".."));
                candidates.Add(Path.Combine(gameRoot, "Modules", "BannerlordGuideTelemetry", "BannerlordGuideTelemetry.Settings.json"));
            }
            catch (Exception)
            {
            }
            return candidates.ToArray();
        }

        public static void Load()
        {
            try
            {
                foreach (string path in CandidateConfigPaths())
                {
                    if (string.IsNullOrEmpty(path) || !File.Exists(path))
                    {
                        continue;
                    }
                    var cfg = JsonConvert.DeserializeObject<TelemetryConfig>(File.ReadAllText(path, System.Text.Encoding.UTF8));
                    if (cfg != null)
                    {
                        Instance = cfg;
                        return;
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

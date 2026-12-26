using System;
using TaleWorlds.CampaignSystem;
using TaleWorlds.Core;
using TaleWorlds.MountAndBlade;

namespace BannerlordGuideTelemetry
{
    /// <summary>
    /// BannerlordGuideTelemetry 入口：
    ///  - OnGameStart 注册 CampaignTelemetryBehavior（大地图 1Hz 采集）；
    ///  - OnMissionBehaviorInitialize 注入 BattleTelemetryMissionLogic（战场/城内采集）；
    ///  - OnGameEnd 停止后台发布线程并清理全部缓存，防止切主菜单/读档后残留幽灵实体。
    /// </summary>
    public class GuideSubModule : MBSubModuleBase
    {
        private CampaignTelemetryBehavior _campaignBehavior;

        protected override void OnSubModuleLoad()
        {
            base.OnSubModuleLoad();
            TelemetryConfig.Load();
            TryEnableNativeCommandRegistration();
        }

        /// <summary>
        /// 测试环境辅助（v1.5.7 发行版）：开发者控制台 UI 已被移除，游戏原生
        /// CommandLineFunctionality.CollectCommandLineFunctions() 因此无人调用，
        /// AllFunctions 字典为空，导致 Bannerlord.GameMaster（BLGM）的 gm.* 命令
        /// 全部返回 "Command not found"。仅在 TelemetryConfig.EnableConsoleCommandRegistration
        /// 为 true（Settings.json 显式开启，默认 false）时，于模块加载时手动触发一次
        /// 原生命令注册，使 BLGM 的 /systemconsole 控制台命令可用。
        /// 纯只读、无游戏状态副作用：仅填充命令字典，不注册任何自定义命令。
        /// 默认发布态零额外引擎写入。
        /// </summary>
        private static void TryEnableNativeCommandRegistration()
        {
            try
            {
                if (!TelemetryConfig.Instance.EnableConsoleCommandRegistration)
                {
                    return;
                }
                TaleWorlds.Library.CommandLineFunctionality.CollectCommandLineFunctions();
            }
            catch (Exception)
            {
                // 注册失败静默降级：绝不影响遥测与游戏运行
            }
        }

        protected override void OnGameStart(Game game, IGameStarter gameStarterObject)
        {
            base.OnGameStart(game, gameStarterObject);
            try
            {
                var starter = gameStarterObject as CampaignGameStarter;
                if (starter != null && _campaignBehavior == null)
                {
                    _campaignBehavior = new CampaignTelemetryBehavior();
                    starter.AddBehavior(_campaignBehavior);
                }
            }
            catch (Exception)
            {
                // 注册失败静默降级为仅战场采集，绝不影响游戏启动
            }
            TelemetryPublisher.Start();
        }

        public override void OnGameEnd(Game game)
        {
            base.OnGameEnd(game);
            try
            {
                TelemetryPublisher.Stop();
            }
            catch (Exception)
            {
            }
            try
            {
                CampaignTelemetryBehavior.ClearStaticCaches();
            }
            catch (Exception)
            {
            }
            _campaignBehavior = null;
        }

        public override void OnMissionBehaviorInitialize(Mission mission)
        {
            base.OnMissionBehaviorInitialize(mission);
            try
            {
                if (Campaign.Current != null && mission != null)
                {
                    mission.AddMissionBehavior(new BattleTelemetryMissionLogic());
                }
            }
            catch (Exception)
            {
                // 注入失败静默跳过（如联机/自定义战斗无战役上下文）
            }
        }
    }
}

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

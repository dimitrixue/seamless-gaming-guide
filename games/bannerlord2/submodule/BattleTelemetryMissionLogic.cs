using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using TaleWorlds.CampaignSystem;
using TaleWorlds.CampaignSystem.Settlements;
using TaleWorlds.Core;
using TaleWorlds.MountAndBlade;

namespace BannerlordGuideTelemetry
{
    /// <summary>
    /// 战场/城内场景遥测（MissionLogic，通过 OnMissionBehaviorInitialize 注入）。
    /// 节流：战场 4Hz、城内/竞技场 1Hz。纯只读，全部 try/catch 防切场景崩溃。
    ///
    /// 性能修复：战役宏观上下文（任务/经济/部队标量，含 ClanFinanceModel 全量计算）
    /// 在战斗内不会变化，进入任务后只计算一次并缓存，每帧 DeepClone 复用，
    /// 不再在 3D 战斗主线程 4Hz 全量遍历任务/部队与财政模型。
    /// </summary>
    public class BattleTelemetryMissionLogic : MissionLogic
    {
        private float _elapsedSec;
        private JObject _cachedBase;

        public override void OnMissionTick(float dt)
        {
            try
            {
                if (!TelemetryConfig.Instance.Enabled)
                {
                    return;
                }
                Mission mission = Mission.Current ?? Mission;
                if (mission == null || Campaign.Current == null)
                {
                    return;
                }
                bool battleLike = IsBattleLike(mission);
                double interval = battleLike
                    ? Math.Max(0.1, TelemetryConfig.Instance.MissionIntervalSec)
                    : 1.0;
                _elapsedSec += dt;
                if (_elapsedSec < interval)
                {
                    return;
                }
                _elapsedSec = 0f;

                JObject frame = AcquireCampaignBase(battleLike);
                BuildScenePart(frame, mission, battleLike);
                EnsureSyntheticObjective(frame, battleLike);
                TelemetryPublisher.TryPublish(TelemetryJson.Serialize(frame));
            }
            catch (Exception)
            {
                // 单帧采集失败静默跳过
            }
        }

        /// <summary>获取缓存过的战役上下文基底（缺失或模式变化时重算一次）。</summary>
        private JObject AcquireCampaignBase(bool battleLike)
        {
            JObject cached = _cachedBase;
            if (cached != null)
            {
                try
                {
                    string cachedMode = (string)((JObject)cached["session"])["mode"];
                    string wantMode = battleLike ? "battle" : "settlement";
                    if (cachedMode == wantMode)
                    {
                        // 缓存命中：DeepClone 后必须强制刷新时间戳，否则整场战斗所有帧
                        // 共用开战第 1 帧的 timestamp，会被 adapter 的 ts 去重吞掉（P0 修复）
                        var clone = (JObject)cached.DeepClone();
                        clone["timestamp"] = TelemetryJson.NowUtcTimestamp();
                        return clone;
                    }
                }
                catch (Exception)
                {
                }
            }
            var baseFrame = TelemetryJson.Base(battleLike ? "battle" : "settlement");
            TelemetryCollector.FillCampaignContext(baseFrame);
            _cachedBase = baseFrame;
            return (JObject)baseFrame.DeepClone();
        }

        /// <summary>无真实主线任务 ID 时合成确定性目标 ID，保证 L1 稳定命中 story 节点。</summary>
        private static void EnsureSyntheticObjective(JObject frame, bool battleLike)
        {
            try
            {
                var obj = frame["objective"] as JObject;
                string currentId = obj != null ? (string)obj["current_id"] : null;
                if (!string.IsNullOrEmpty(currentId))
                {
                    return;
                }
                var extensions = (JObject)frame["extensions"];
                int stage = extensions.Value<int>("campaign_stage");
                string mode = battleLike ? "battle" : "settlement";
                TelemetryJson.SetObjective(
                    frame,
                    TelemetryJson.SyntheticObjectiveId(mode, stage),
                    TelemetryJson.SyntheticObjectiveText(mode, stage),
                    obj != null ? obj["sub_objectives"] as JArray : null);
            }
            catch (Exception)
            {
            }
        }

        internal static bool IsBattleLike(Mission mission)
        {
            try
            {
                if (mission.Mode == MissionMode.Battle || mission.Mode == MissionMode.Deployment)
                {
                    return true;
                }
                if (mission.IsFieldBattle || mission.IsSiegeBattle)
                {
                    return true;
                }
            }
            catch (Exception)
            {
            }
            return false;
        }

        private static void BuildScenePart(JObject frame, Mission mission, bool battleLike)
        {
            // ---- 场景/区域 ----
            // 战场固定合成区域 battle_zone（与 story_graph bl2_battle_tactics 的 preferred_zone_ids 对齐，
            // 保证 battle_active 目标跨章节稳定命中）；场景/定居点中文名写入 zone_name 供 HUD 展示
            string sceneId = null;
            string zoneName = null;
            Settlement currentSettlement = null;
            try { sceneId = mission.SceneName; } catch (Exception) { }
            try { currentSettlement = Settlement.CurrentSettlement; } catch (Exception) { }
            string zoneId = battleLike ? "battle_zone" : null;
            try
            {
                if (currentSettlement != null)
                {
                    if (!battleLike)
                    {
                        zoneId = currentSettlement.StringId;
                    }
                    zoneName = currentSettlement.Name?.ToString();
                }
                else if (!string.IsNullOrEmpty(sceneId) && !battleLike)
                {
                    zoneId = "scene_" + sceneId;
                }
            }
            catch (Exception)
            {
            }
            if (battleLike && zoneName == null)
            {
                string terrainName = null;
                try { terrainName = TelemetryJson.TerrainNameZh(mission.TerrainType); } catch (Exception) { }
                zoneName = (terrainName ?? "未知地形") + "战场";
            }

            var extensions = (JObject)frame["extensions"];
            int stage = extensions.Value<int>("campaign_stage");
            TelemetryJson.SetRegion(frame, stage, zoneId, zoneName, sceneId);

            // ---- 主角位置 / 朝向 / 血量（拿不到保持 null，能力位由 Set* 诚实计算）----
            Agent mainAgent = null;
            try { mainAgent = Agent.Main; } catch (Exception) { }
            if (mainAgent == null)
            {
                try { mainAgent = mission.MainAgent; } catch (Exception) { }
            }

            float? px = null, py = null, pz = null;
            double? yaw = null;
            float? health = null, maxHealth = null, mountHp = null, mountMaxHp = null;
            try
            {
                if (mainAgent != null)
                {
                    var pos = mainAgent.Position;
                    px = pos.x;
                    py = pos.y;
                    pz = pos.z;
                    var look = mainAgent.LookDirection;
                    yaw = TelemetryJson.YawFromDirection(look.x, look.y);
                    health = mainAgent.Health;
                    maxHealth = mainAgent.HealthLimit;
                    Agent mount = mainAgent.MountAgent;
                    if (mount != null)
                    {
                        mountHp = mount.Health;
                        mountMaxHp = mount.HealthLimit;
                    }
                }
            }
            catch (Exception)
            {
            }
            TelemetryJson.SetPosition(frame, px, py, pz, yaw);
            TelemetryJson.SetVitals(frame, health, maxHealth, mountHp, mountMaxHp);

            // ---- 敌我态势（战场）/ 城内交互点（定居点场景）----
            if (battleLike)
            {
                BuildBattleSummary(frame, mission, mainAgent);
            }
            else
            {
                // 定居点场景没有实体上报：显式置空并把 capabilities.entities 打回 false，
                // 杜绝“声明 entities=true 却没填任何实体”的撒谎帧
                TelemetryJson.SetEntities(frame, null, null, null);
            }
        }

        private static void BuildBattleSummary(JObject frame, Mission mission, Agent mainAgent)
        {
            Team playerTeam = null;
            try { playerTeam = mission.PlayerTeam; } catch (Exception) { }

            int allyAlive = 0, allyDowned = 0, enemyAlive = 0, enemyDowned = 0, enemyKilled = 0;
            int enemyTotal = 0, enemyCav = 0, enemyHorseArcher = 0;
            var eliteHostiles = new List<Tuple<float, JObject>>();
            var hostiles = new JArray();

            try
            {
                if (playerTeam != null)
                {
                    foreach (Agent agent in mission.Agents)
                    {
                        if (agent == null || agent.IsMount)
                        {
                            continue;
                        }
                        Team team = agent.Team;
                        if (team == null)
                        {
                            continue;
                        }
                        bool isAlly = false;
                        bool isEnemy = false;
                        try
                        {
                            isAlly = team == playerTeam || team.IsFriendOf(playerTeam);
                            isEnemy = team.IsEnemyOf(playerTeam);
                        }
                        catch (Exception)
                        {
                        }
                        AgentState state;
                        try { state = agent.State; } catch (Exception) { continue; }

                        if (isAlly)
                        {
                            if (state == AgentState.Active) allyAlive++;
                            // ally_downed 语义 = 己方倒下（阵亡 + 击晕）：AgentState.Killed 的己方
                            // 士兵同样失去战斗力，此前只统计 Unconscious 会系统性漏计己方战死（P1 回归修复）
                            else if (state == AgentState.Killed || state == AgentState.Unconscious) allyDowned++;
                        }
                        else if (isEnemy)
                        {
                            if (state == AgentState.Killed)
                            {
                                enemyKilled++;
                                continue;
                            }
                            if (state == AgentState.Unconscious)
                            {
                                enemyDowned++;
                                continue;
                            }
                            if (state != AgentState.Active)
                            {
                                continue;
                            }
                            enemyAlive++;
                            enemyTotal++;
                            string formation = null;
                            try { formation = agent.Character?.GetFormationClass().ToString(); } catch (Exception) { }
                            if (formation == "Cavalry" || formation == "LightCavalry" || formation == "HeavyCavalry")
                            {
                                enemyCav++;
                            }
                            else if (formation == "HorseArcher")
                            {
                                enemyHorseArcher++;
                            }

                            int tier = 0;
                            try { tier = agent.Character?.GetBattleTier() ?? 0; } catch (Exception) { }
                            if (tier >= 5 && mainAgent != null)
                            {
                                float dist = -1f;
                                try
                                {
                                    var mp = mainAgent.Position;
                                    var ep = agent.Position;
                                    float dx = mp.x - ep.x, dy = mp.y - ep.y, dz = mp.z - ep.z;
                                    dist = (float)Math.Sqrt(dx * dx + dy * dy + dz * dz);
                                }
                                catch (Exception)
                                {
                                }
                                eliteHostiles.Add(Tuple.Create(dist, new JObject
                                {
                                    ["id"] = agent.Character?.StringId,
                                    ["name"] = agent.Character?.Name?.ToString(),
                                    ["kind"] = "elite_troop",
                                    ["position"] = TelemetryJson.Vec2Obj(agent.Position.x, agent.Position.y, agent.Position.z),
                                    ["distance"] = dist >= 0 ? Math.Round(dist, 1) : JValue.CreateNull(),
                                    ["health"] = Math.Round(agent.Health, 1),
                                    ["max_health"] = Math.Round(agent.HealthLimit, 1),
                                    ["status"] = "alive",
                                }));
                            }
                        }
                    }
                }
            }
            catch (Exception)
            {
            }

            var battleSummary = new JObject
            {
                ["ally_alive"] = allyAlive,
                ["enemy_alive"] = enemyAlive,
                ["ally_downed"] = allyDowned,
                ["enemy_downed"] = enemyDowned,
                ["enemy_killed"] = enemyKilled,
            };
            string terrain = null;
            try { terrain = TelemetryJson.TerrainNameZh(mission.TerrainType); } catch (Exception) { }
            battleSummary["terrain"] = string.IsNullOrEmpty(terrain) ? null : terrain;
            battleSummary["enemy_cav_ratio"] = enemyTotal > 0 ? Math.Round((double)enemyCav / enemyTotal, 3) : 0.0;
            battleSummary["enemy_horse_archer_ratio"] = enemyTotal > 0 ? Math.Round((double)enemyHorseArcher / enemyTotal, 3) : 0.0;

            var extensions = (JObject)frame["extensions"];
            extensions["battle_summary"] = battleSummary;

            // 高价值敌方单位：按与主角距离升序截取最近 3 个（与注释语义一致）
            if (eliteHostiles.Count > 0)
            {
                foreach (var item in eliteHostiles.OrderBy(t => t.Item1).Take(3))
                {
                    hostiles.Add(item.Item2);
                }
            }
            else
            {
                // 没有精英时退化为敌方普通兵种快照（最近 3 个目标，同样按距离排序）
                try
                {
                    if (playerTeam != null && mainAgent != null)
                    {
                        var nearest = new List<Tuple<float, Agent>>();
                        var mp = mainAgent.Position;
                        foreach (Agent agent in mission.Agents)
                        {
                            if (agent == null || agent.IsMount || agent.Team == null)
                            {
                                continue;
                            }
                            bool isEnemy = false;
                            try { isEnemy = agent.Team.IsEnemyOf(playerTeam); } catch (Exception) { }
                            if (!isEnemy)
                            {
                                continue;
                            }
                            try
                            {
                                if (agent.State != AgentState.Active)
                                {
                                    continue;
                                }
                                var ep = agent.Position;
                                float dx = mp.x - ep.x, dy = mp.y - ep.y, dz = mp.z - ep.z;
                                nearest.Add(Tuple.Create((float)Math.Sqrt(dx * dx + dy * dy + dz * dz), agent));
                            }
                            catch (Exception)
                            {
                            }
                        }
                        foreach (var item in nearest.OrderBy(n => n.Item1).Take(3))
                        {
                            Agent agent = item.Item2;
                            hostiles.Add(new JObject
                            {
                                ["id"] = agent.Character?.StringId,
                                ["name"] = agent.Character?.Name?.ToString(),
                                ["kind"] = "troop",
                                ["distance"] = Math.Round(item.Item1, 1),
                                ["health"] = Math.Round(agent.Health, 1),
                                ["max_health"] = Math.Round(agent.HealthLimit, 1),
                                ["status"] = "alive",
                            });
                        }
                    }
                }
                catch (Exception)
                {
                }
            }

            TelemetryJson.SetEntities(frame, hostiles, null, null);
        }
    }
}

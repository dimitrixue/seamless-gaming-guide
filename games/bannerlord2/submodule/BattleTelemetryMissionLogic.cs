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
    /// </summary>
    public class BattleTelemetryMissionLogic : MissionLogic
    {
        private float _elapsedSec;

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

                JObject frame = TelemetryJson.Base(battleLike ? "battle" : "settlement");
                TelemetryCollector.FillCampaignContext(frame);
                BuildScenePart(frame, mission, battleLike);
                TelemetryPublisher.TryPublish(TelemetryJson.Serialize(frame));
            }
            catch (Exception)
            {
                // 单帧采集失败静默跳过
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
            string sceneId = null;
            string zoneId = null;
            string zoneName = null;
            Settlement currentSettlement = null;
            try { sceneId = mission.SceneName; } catch (Exception) { }
            try { currentSettlement = Settlement.CurrentSettlement; } catch (Exception) { }
            try
            {
                if (currentSettlement != null)
                {
                    zoneId = currentSettlement.StringId;
                    zoneName = currentSettlement.Name?.ToString();
                }
                else if (!string.IsNullOrEmpty(sceneId))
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
        }

        private static void BuildBattleSummary(JObject frame, Mission mission, Agent mainAgent)
        {
            Team playerTeam = null;
            Team enemyTeam = null;
            try { playerTeam = mission.PlayerTeam; } catch (Exception) { }
            try { enemyTeam = mission.PlayerEnemyTeam; } catch (Exception) { }

            int allyAlive = 0, allyKilled = 0, enemyAlive = 0, enemyKilled = 0;
            int enemyTotal = 0, enemyCav = 0, enemyHorseArcher = 0;
            var eliteHostiles = new JArray();
            var hostiles = new JArray();

            try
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
                    bool dead = false;
                    try { dead = agent.State == AgentState.Killed; } catch (Exception) { }
                    bool active = false;
                    try { active = agent.State == AgentState.Active; } catch (Exception) { }

                    if (team == playerTeam)
                    {
                        if (dead) allyKilled++;
                        else if (active) allyAlive++;
                    }
                    else if (team == enemyTeam)
                    {
                        if (dead)
                        {
                            enemyKilled++;
                            continue;
                        }
                        if (active)
                        {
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
                                eliteHostiles.Add(new JObject
                                {
                                    ["id"] = agent.Character?.StringId,
                                    ["name"] = agent.Character?.Name?.ToString(),
                                    ["kind"] = "elite_troop",
                                    ["position"] = TelemetryJson.Vec2Obj(agent.Position.x, agent.Position.y, agent.Position.z),
                                    ["distance"] = dist >= 0 ? Math.Round(dist, 1) : JValue.CreateNull(),
                                    ["health"] = Math.Round(agent.Health, 1),
                                    ["max_health"] = Math.Round(agent.HealthLimit, 1),
                                    ["status"] = "alive",
                                });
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
                ["ally_killed"] = allyKilled,
                ["enemy_killed"] = enemyKilled,
                ["enemy_cav_ratio"] = enemyTotal > 0 ? Math.Round((double)enemyCav / enemyTotal, 3) : 0.0,
                ["enemy_horse_archer_ratio"] = enemyTotal > 0 ? Math.Round((double)enemyHorseArcher / enemyTotal, 3) : 0.0,
            };
            string terrain = null;
            try { terrain = TelemetryJson.TerrainNameZh(mission.TerrainType); } catch (Exception) { }
            if (!string.IsNullOrEmpty(terrain))
            {
                battleSummary["terrain"] = terrain;
            }
            else
            {
                battleSummary["terrain"] = null;
            }

            var extensions = (JObject)frame["extensions"];
            extensions["battle_summary"] = battleSummary;

            // 高价值敌方单位：截取最近 3 个
            if (eliteHostiles.Count > 0)
            {
                foreach (JToken token in eliteHostiles.Take(3))
                {
                    hostiles.Add(token);
                }
            }
            else
            {
                // 没有精英时退化为敌方普通兵种快照（最多 3 个最近目标）
                try
                {
                    if (enemyTeam != null && mainAgent != null)
                    {
                        var nearest = new System.Collections.Generic.List<Tuple<float, Agent>>();
                        var mp = mainAgent.Position;
                        foreach (Agent agent in mission.Agents)
                        {
                            if (agent == null || agent.IsMount || agent.Team != enemyTeam)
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

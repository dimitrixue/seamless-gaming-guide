using System;
using Newtonsoft.Json;
using Newtonsoft.Json.Linq;
using TaleWorlds.CampaignSystem;
using TaleWorlds.Core;

namespace BannerlordGuideTelemetry
{
    /// <summary>
    /// TelemetryFrame v1.0 组装器：负责把所有游戏侧采集数据打包成
    /// schemas/telemetry.schema.json 定义的标准信封（由服务端做最终校验）。
    /// 坐标系：z-up / right-handed / meter / north_+y。
    /// </summary>
    internal static class TelemetryJson
    {
        internal const string GameId = "bannerlord2";
        internal const string SchemaVersion = "1.0";

        /// <summary>家族等级 + 龙旗/阴谋进度 → 整数战役阶段 1~6（与 games/bannerlord2/adapter.py 完全一致）。</summary>
        internal static int ComputeCampaignStage(int clanTier, bool bannerPhase, bool conspiracyActive)
        {
            if (clanTier <= 0)
            {
                return 1;
            }
            if (clanTier <= 2)
            {
                return 2;
            }
            if (clanTier == 3)
            {
                return 3;
            }
            if (clanTier == 4)
            {
                return (bannerPhase || conspiracyActive) ? 5 : 4;
            }
            return 6;
        }

        internal static string StageNameZh(int stage)
        {
            switch (stage)
            {
                case 1: return "开局流民与家族重建";
                case 2: return "雇佣兵与经济起飞";
                case 3: return "效忠封臣与领地运营";
                case 4: return "自立建国与外交扩张";
                case 5: return "龙旗主线与阴谋决战";
                case 6: return "攻城略地与统一卡拉迪亚";
                default: return null;
            }
        }

        internal static JObject Base(string mode)
        {
            var frame = new JObject
            {
                ["schema_version"] = SchemaVersion,
                ["game_id"] = GameId,
                ["timestamp"] = DateTime.UtcNow.ToString("yyyy-MM-dd'T'HH:mm:ss'Z'"),
                ["source"] = new JObject
                {
                    ["adapter"] = "bannerlord_submodule",
                    ["transport"] = "http_push",
                    ["engine"] = "TaleWorlds Engine",
                },
                ["capabilities"] = new JObject
                {
                    ["position"] = true,
                    ["heading"] = true,
                    ["camera"] = false,
                    ["vitals"] = false,
                    ["objective"] = false,
                    ["region"] = true,
                    ["economy"] = true,
                    ["entities"] = true,
                    ["screen_capture"] = true,
                },
                ["session"] = new JObject
                {
                    ["mode"] = mode,
                    ["in_combat"] = mode == "battle" || mode == "siege",
                },
                ["pose"] = new JObject
                {
                    ["coord_system"] = new JObject
                    {
                        ["up_axis"] = "z",
                        ["handedness"] = "right",
                        ["unit"] = "meter",
                        ["yaw_zero"] = "north_+y",
                    },
                },
                ["extensions"] = new JObject(),
                ["meta"] = null,
            };
            return frame;
        }

        internal static JObject Vec2Obj(float x, float y, float z)
        {
            return new JObject { ["x"] = x, ["y"] = y, ["z"] = z };
        }

        internal static float MapDistance(float ax, float ay, float bx, float by)
        {
            float dx = ax - bx;
            float dy = ay - by;
            return (float)Math.Sqrt(dx * dx + dy * dy);
        }

        /// <summary>z-up / north_+y 下的朝向角：yaw=0 指向 +y，范围 (-180, 180]。</summary>
        internal static double? YawFromDirection(float x, float y)
        {
            if (Math.Abs(x) < 0.0001f && Math.Abs(y) < 0.0001f)
            {
                return null;
            }
            double deg = Math.Atan2(x, y) * 180.0 / Math.PI;
            return Math.Round(deg, 2);
        }

        internal static string TerrainNameZh(TerrainType terrain)
        {
            switch (terrain)
            {
                case TerrainType.Plain: return "平原";
                case TerrainType.Desert: return "沙漠";
                case TerrainType.Snow: return "雪原";
                case TerrainType.Forest: return "森林";
                case TerrainType.Steppe: return "草原";
                case TerrainType.Fording: return "浅滩";
                case TerrainType.Mountain: return "山地";
                case TerrainType.Canyon: return "峡谷";
                case TerrainType.RuralArea: return "村落";
                case TerrainType.Swamp: return "沼泽";
                case TerrainType.Dune: return "沙丘";
                case TerrainType.River: return "河岸";
                case TerrainType.Lake: return "湖畔";
                case TerrainType.Beach: return "海滩";
                case TerrainType.Cliff: return "悬崖";
                default: return null;
            }
        }

        internal static bool IsMainStoryQuest(QuestBase q)
        {
            if (q == null)
            {
                return false;
            }
            try
            {
                if (!string.IsNullOrEmpty(q.SpecialQuestType))
                {
                    return true;
                }
            }
            catch (Exception)
            {
            }
            try
            {
                string id = q.StringId ?? "";
                if (id.IndexOf("banner", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    id.IndexOf("dragon", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    id.IndexOf("rebuild", StringComparison.OrdinalIgnoreCase) >= 0 ||
                    id.IndexOf("conspiracy", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    return true;
                }
            }
            catch (Exception)
            {
            }
            return false;
        }

        internal static bool IsConspiracyQuest(QuestBase q)
        {
            if (q == null)
            {
                return false;
            }
            try
            {
                string id = q.StringId ?? "";
                if (id.IndexOf("conspiracy", StringComparison.OrdinalIgnoreCase) >= 0)
                {
                    return true;
                }
                string title = q.Title?.ToString() ?? "";
                return title.IndexOf("阴谋", StringComparison.OrdinalIgnoreCase) >= 0;
            }
            catch (Exception)
            {
                return false;
            }
        }

        internal static bool IsBannerQuest(QuestBase q)
        {
            if (q == null)
            {
                return false;
            }
            try
            {
                string id = q.StringId ?? "";
                return id.IndexOf("banner", StringComparison.OrdinalIgnoreCase) >= 0 ||
                       id.IndexOf("dragon", StringComparison.OrdinalIgnoreCase) >= 0;
            }
            catch (Exception)
            {
                return false;
            }
        }

        internal static string Serialize(JObject frame)
        {
            return JsonConvert.SerializeObject(frame, Formatting.None);
        }

        internal static void SetVitals(JObject frame, float? health, float? maxHealth, float? mountHp, float? mountMaxHp)
        {
            if (!health.HasValue)
            {
                return;
            }
            var caps = (JObject)frame["capabilities"];
            caps["vitals"] = true;
            var vitals = new JObject
            {
                ["health"] = Math.Round(health.Value, 1),
                ["max_health"] = Math.Round(maxHealth ?? 0f, 1),
                ["health_ratio"] = maxHealth.HasValue && maxHealth.Value > 0
                    ? Math.Round(health.Value / maxHealth.Value, 4)
                    : JValue.CreateNull(),
            };
            if (mountHp.HasValue || mountMaxHp.HasValue)
            {
                var extra = new JObject();
                if (mountHp.HasValue)
                {
                    extra["mount_hp"] = Math.Round(mountHp.Value, 1);
                }
                if (mountMaxHp.HasValue)
                {
                    extra["mount_max_hp"] = Math.Round(mountMaxHp.Value, 1);
                }
                vitals["extra"] = extra;
            }
            frame["vitals"] = vitals;
        }

        internal static void SetPosition(JObject frame, float? x, float? y, float? z, double? yawDeg)
        {
            var pose = (JObject)frame["pose"];
            var caps = (JObject)frame["capabilities"];
            if (x.HasValue && y.HasValue)
            {
                caps["position"] = true;
                pose["position"] = Vec2Obj(x.Value, y.Value, z ?? 0f);
            }
            else
            {
                caps["position"] = false;
                pose["position"] = null;
            }
            if (yawDeg.HasValue)
            {
                caps["heading"] = true;
                pose["heading_yaw_deg"] = yawDeg.Value;
            }
            else
            {
                caps["heading"] = false;
                pose["heading_yaw_deg"] = null;
            }
        }

        internal static void SetRegion(JObject frame, int stage, string zoneId, string zoneName, string mapId)
        {
            var region = new JObject
            {
                ["chapter"] = stage,
                ["chapter_name"] = StageNameZh(stage),
                ["zone_id"] = zoneId,
                ["zone_name"] = zoneName,
                ["map_id"] = mapId,
            };
            frame["region"] = region;
        }

        internal static void SetObjective(JObject frame, string currentId, string currentText, JArray subObjectives)
        {
            var caps = (JObject)frame["capabilities"];
            bool has = !string.IsNullOrEmpty(currentId) || !string.IsNullOrEmpty(currentText) ||
                       (subObjectives != null && subObjectives.Count > 0);
            caps["objective"] = has;
            frame["objective"] = new JObject
            {
                ["current_id"] = string.IsNullOrEmpty(currentId) ? null : currentId,
                ["current_text"] = string.IsNullOrEmpty(currentText) ? null : currentText,
                ["sub_objectives"] = (subObjectives != null && subObjectives.Count > 0) ? subObjectives : null,
            };
        }

        internal static void SetEconomy(JObject frame, int? denars, float? influence)
        {
            var caps = (JObject)frame["capabilities"];
            if (!denars.HasValue && !influence.HasValue)
            {
                caps["economy"] = false;
                return;
            }
            caps["economy"] = true;
            var currencies = new JObject();
            if (denars.HasValue)
            {
                currencies["denars"] = (float)denars.Value;
            }
            if (influence.HasValue)
            {
                currencies["influence"] = (float)Math.Round(influence.Value, 1);
            }
            frame["economy"] = new JObject { ["currencies"] = currencies };
        }

        internal static void SetEntities(JObject frame, JArray hostiles, JArray allies, JArray interactables)
        {
            var caps = (JObject)frame["capabilities"];
            caps["entities"] = (hostiles != null && hostiles.Count > 0) ||
                               (allies != null && allies.Count > 0) ||
                               (interactables != null && interactables.Count > 0);
            frame["entities"] = new JObject
            {
                ["nearby_hostiles"] = (hostiles != null && hostiles.Count > 0) ? hostiles : null,
                ["allies"] = (allies != null && allies.Count > 0) ? allies : null,
                ["nearby_interactables"] = (interactables != null && interactables.Count > 0) ? interactables : null,
            };
        }
    }
}

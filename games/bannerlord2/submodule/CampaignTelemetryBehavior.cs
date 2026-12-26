using System;
using System.Collections.Generic;
using System.Linq;
using Newtonsoft.Json.Linq;
using TaleWorlds.CampaignSystem;
using TaleWorlds.CampaignSystem.Party;
using TaleWorlds.CampaignSystem.Roster;
using TaleWorlds.CampaignSystem.Settlements;
using TaleWorlds.Core;
using TaleWorlds.Library;
using TaleWorlds.Localization;
using TaleWorlds.MountAndBlade;

namespace BannerlordGuideTelemetry
{
    /// <summary>
    /// 大地图遥测采集（CampaignBehaviorBase，注册到 CampaignGameStarter）。
    /// 通过 CampaignEvents.Instance.TickEvent 驱动，内部节流 1Hz；
    /// 所有 TaleWorlds API 访问均包裹 try/catch，只读采集，绝不修改任何游戏状态。
    /// </summary>
    public class CampaignTelemetryBehavior : CampaignBehaviorBase
    {
        private float _elapsedSec;
        private bool _subscribed;

        public override void RegisterEvents()
        {
            if (_subscribed)
            {
                return;
            }
            try
            {
                CampaignEvents.TickEvent.AddNonSerializedListener(this, new Action<float>(OnCampaignTick));
                CampaignEvents.OnGameOverEvent.AddNonSerializedListener(this, new Action(OnGameOver));
                _subscribed = true;
            }
            catch (Exception)
            {
                // 事件注册失败则本行为静默失效，绝不影响游戏
            }
        }

        public override void SyncData(IDataStore dataStore)
        {
        }

        private void OnGameOver()
        {
            ClearStaticCaches();
            try
            {
                TelemetryPublisher.Stop();
            }
            catch (Exception)
            {
            }
        }

        private void OnCampaignTick(float dt)
        {
            try
            {
                if (!TelemetryConfig.Instance.Enabled)
                {
                    return;
                }
                _elapsedSec += dt;
                double interval = TelemetryConfig.Instance.CampaignIntervalSec;
                if (interval <= 0)
                {
                    interval = 1.0;
                }
                if (_elapsedSec < interval)
                {
                    return;
                }
                _elapsedSec = 0f;

                if (Campaign.Current == null || Mission.Current != null)
                {
                    // 主菜单/战场/进城场景由对应逻辑负责，大地图只采集 MapState 数据
                    return;
                }
                if (!(Game.Current?.GameStateManager?.ActiveState is TaleWorlds.CampaignSystem.GameState.MapState))
                {
                    return;
                }

                string mode = TelemetryCollector.IsPlayerBesieging() ? "siege" : "campaign_map";
                JObject frame = TelemetryCollector.BuildCampaignFrame(mode);
                if (frame != null)
                {
                    TelemetryPublisher.TryPublish(TelemetryJson.Serialize(frame));
                }
            }
            catch (Exception)
            {
                // 单帧采集失败静默跳过
            }
        }

        internal static void ClearStaticCaches()
        {
            TelemetryCollector.ClearCaches();
        }
    }

    /// <summary>
    /// 大地图数据采集器（静态纯函数集合，全部只读 + try/catch 防崩溃）。
    /// </summary>
    internal static class TelemetryCollector
    {
        private static readonly string[] TradeGoodIds =
        {
            "wool", "silver", "jewelry", "salt", "spice", "cotton", "flax", "clay", "pottery",
            "linen", "leather", "velvet", "cheese", "butter", "fish", "grape", "date_fruit",
            "olives", "beer", "wine", "oil", "fur",
        };

        private static ItemObject[] _tradeItems;

        // 跑商参谋与同伴雷达的节流缓存：低频数据不做 1Hz 全量重算
        private static string _cachedTradeTownId;
        private static JObject _cachedTradeTip;
        private static DateTime _lastTradeTipUtc = DateTime.MinValue;
        private static JArray _cachedCompanionRadar;
        private static DateTime _lastCompanionRadarUtc = DateTime.MinValue;

        public static void ClearCaches()
        {
            _tradeItems = null;
            _cachedTradeTownId = null;
            _cachedTradeTip = null;
            _lastTradeTipUtc = DateTime.MinValue;
            _cachedCompanionRadar = null;
            _lastCompanionRadarUtc = DateTime.MinValue;
        }

        private static IEnumerable<ItemObject> TradeItems()
        {
            if (_tradeItems == null)
            {
                var list = new List<ItemObject>();
                try
                {
                    var objManager = Game.Current?.ObjectManager;
                    if (objManager != null)
                    {
                        foreach (string id in TradeGoodIds)
                        {
                            try
                            {
                                var item = objManager.GetObject<ItemObject>(id);
                                if (item != null)
                                {
                                    list.Add(item);
                                }
                            }
                            catch (Exception)
                            {
                            }
                        }
                    }
                }
                catch (Exception)
                {
                }
                _tradeItems = list.ToArray();
            }
            return _tradeItems;
        }

        /// <summary>玩家是否正在围城（大地图围城期 → session.mode = "siege"）。</summary>
        public static bool IsPlayerBesieging()
        {
            try
            {
                MobileParty party = MobileParty.MainParty;
                return party != null && party.SiegeEvent != null && party.BesiegedSettlement != null;
            }
            catch (Exception)
            {
                return false;
            }
        }

        /// <summary>
        /// 填充与场景无关的战役上下文：region.chapter（1~6）、economy、任务、部队标量等 extensions。
        /// 注意：本方法在战斗中只调用一次（由 BattleTelemetryMissionLogic 缓存），
        /// 大地图上 1Hz 调用时不含重负载子模块（跑商/同伴雷达另走节流缓存）。
        /// </summary>
        public static void FillCampaignContext(JObject frame)
        {
            Clan clan = null;
            Hero mainHero = null;
            MobileParty party = null;
            try { clan = Clan.PlayerClan; } catch (Exception) { }
            try { mainHero = Hero.MainHero; } catch (Exception) { }
            try { party = MobileParty.MainParty; } catch (Exception) { }

            // ---- 任务：主线 + 活跃任务（含剩余天数）+ 龙旗/阴谋阶段判定 ----
            string mainQuestId = null;
            string mainQuestText = null;
            bool bannerQuestOngoing = false;
            bool conspiracyActive = false;
            float? conspiracyStrength = null;
            var subObjectives = new JArray();
            var activeQuestNames = new JArray();
            try
            {
                var quests = Campaign.Current?.QuestManager?.Quests;
                if (quests != null)
                {
                    int listed = 0;
                    foreach (QuestBase quest in quests)
                    {
                        if (quest == null)
                        {
                            continue;
                        }
                        bool ongoing = false;
                        try { ongoing = quest.IsOngoing; } catch (Exception) { }
                        string title = null;
                        try { title = quest.Title?.ToString(); } catch (Exception) { }
                        string id = null;
                        try { id = quest.StringId; } catch (Exception) { }

                        if (TelemetryJson.IsConspiracyQuest(quest) && ongoing)
                        {
                            conspiracyActive = true;
                            try
                            {
                                int max = quest.GetMaxProgress();
                                if (max > 0)
                                {
                                    conspiracyStrength = (float)quest.GetCurrentProgress();
                                }
                            }
                            catch (Exception)
                            {
                            }
                        }
                        // 寻旗/龙旗任务进行中只说明“在做主线”，绝不视为“已递交龙旗”：
                        // 递交的确定性代理信号是阴谋任务激活（consiracyActive）
                        if (TelemetryJson.IsBannerQuest(quest) && ongoing)
                        {
                            bannerQuestOngoing = true;
                        }

                        if (TelemetryJson.IsMainStoryQuest(quest) && ongoing)
                        {
                            mainQuestId = id;
                            mainQuestText = title;
                        }

                        if (ongoing && listed < 6)
                        {
                            double? daysLeft = null;
                            try
                            {
                                float remaining = quest.QuestDueTime.RemainingDaysFromNow;
                                if (remaining < 100000f)
                                {
                                    daysLeft = Math.Round(remaining, 1);
                                }
                            }
                            catch (Exception)
                            {
                            }
                            subObjectives.Add(new JObject
                            {
                                ["id"] = id,
                                ["text"] = title,
                                ["days_left"] = daysLeft.HasValue ? (JToken)daysLeft.Value : JValue.CreateNull(),
                            });
                            // 直推格式与 adapter.py 命名列表契约一致：把 days_left 折叠进 name，
                            // 保证 core._summarize_extensions() 只提取 name 字段时信息不丢
                            string questName = string.IsNullOrEmpty(title) ? id : title;
                            activeQuestNames.Add(new JObject
                            {
                                ["id"] = id,
                                ["name"] = daysLeft.HasValue ? $"{questName}(剩{daysLeft.Value:0.#}天)" : questName,
                            });
                            listed++;
                        }
                    }
                }
            }
            catch (Exception)
            {
            }

            int tier = 0;
            try { tier = clan?.Tier ?? 0; } catch (Exception) { }
            // dragon_banner_delivered 只允许“已递交”语义：阴谋任务激活为确定性代理信号
            bool bannerDelivered = conspiracyActive;
            int stage = TelemetryJson.ComputeCampaignStage(tier, bannerDelivered, conspiracyActive);

            // ---- 时间 ----
            int campaignDay = 0;
            int seasonDay = 0;
            try
            {
                CampaignTime now = CampaignTime.Now;
                campaignDay = (int)now.ToDays;
                seasonDay = now.GetDayOfSeason;
            }
            catch (Exception)
            {
            }

            // ---- economy ----
            int? denars = null;
            float? influence = null;
            try { if (mainHero != null) denars = mainHero.Gold; } catch (Exception) { }
            try { if (clan != null) influence = clan.Influence; } catch (Exception) { }
            TelemetryJson.SetEconomy(frame, denars, influence);

            // ---- 部队标量 ----
            int? partySize = null;
            int? partyLimit = null;
            float? morale = null;
            float? food = null;
            float? foodChange = null;
            float? foodDays = null;
            int? totalWage = null;
            float? dailyGoldChange = null;
            float? woundedRatio = null;
            var partyComposition = new JObject();
            var troopRoster = new JArray();
            try
            {
                if (party != null)
                {
                    var roster = party.MemberRoster;
                    if (roster != null)
                    {
                        partySize = roster.TotalManCount;
                        int wounded = roster.TotalWounded;
                        if (partySize.Value > 0)
                        {
                            woundedRatio = (float)Math.Round((double)wounded / partySize.Value, 3);
                        }
                        var elements = roster.GetTroopRoster();
                        if (elements != null)
                        {
                            var entries = new List<Tuple<int, string, string, int>>();
                            int inf = 0, rng = 0, cav = 0, ha = 0, healthyTotal = 0;
                            foreach (TroopRosterElement element in elements)
                            {
                                if (element.Character == null)
                                {
                                    continue;
                                }
                                int healthy = Math.Max(0, element.Number - element.WoundedNumber);
                                if (healthy <= 0)
                                {
                                    continue;
                                }
                                int battleTier = 1;
                                string formation = "";
                                try { battleTier = element.Character.GetBattleTier(); } catch (Exception) { }
                                try { formation = element.Character.GetFormationClass().ToString(); } catch (Exception) { }
                                healthyTotal += healthy;
                                if (formation == "Infantry" || formation == "HeavyInfantry") inf += healthy;
                                else if (formation == "Ranged" || formation == "Skirmisher") rng += healthy;
                                else if (formation == "HorseArcher") ha += healthy;
                                else if (formation == "Cavalry" || formation == "LightCavalry" || formation == "HeavyCavalry") cav += healthy;
                                string name = null;
                                try { name = element.Character.Name?.ToString(); } catch (Exception) { }
                                string id = null;
                                try { id = element.Character.StringId; } catch (Exception) { }
                                entries.Add(Tuple.Create(battleTier, string.IsNullOrEmpty(id) ? "" : id, string.IsNullOrEmpty(name) ? id : name, healthy));
                            }
                            foreach (var entry in entries.OrderByDescending(e => e.Item1).ThenByDescending(e => e.Item4).Take(12))
                            {
                                troopRoster.Add(new JObject
                                {
                                    // id 必须是引擎 StringId（供 enemies.json / kind_names 精确匹配），
                                    // 中文名与人数折叠进 name（与 adapter.py 的 _render_troop 契约一致）
                                    ["id"] = entry.Item2,
                                    ["name"] = $"{entry.Item3} x{entry.Item4}",
                                });
                            }
                            if (healthyTotal > 0)
                            {
                                partyComposition["infantry"] = Math.Round((double)inf / healthyTotal, 3);
                                partyComposition["ranged"] = Math.Round((double)rng / healthyTotal, 3);
                                partyComposition["cavalry"] = Math.Round((double)cav / healthyTotal, 3);
                                partyComposition["horse_archer"] = Math.Round((double)ha / healthyTotal, 3);
                            }
                        }
                    }
                    try { partyLimit = party.Party?.PartySizeLimit; } catch (Exception) { }
                    try { morale = party.Morale; } catch (Exception) { }
                    try { food = party.Food; } catch (Exception) { }
                    try { foodChange = party.FoodChange; } catch (Exception) { }
                    try { totalWage = party.TotalWage; } catch (Exception) { }
                }
                if (food.HasValue && foodChange.HasValue && foodChange.Value < -0.0001f)
                {
                    foodDays = (float)Math.Round(food.Value / (-foodChange.Value), 1);
                }
            }
            catch (Exception)
            {
            }

            try
            {
                var financeModel = Campaign.Current?.Models?.ClanFinanceModel;
                if (financeModel != null && clan != null)
                {
                    var explained = financeModel.CalculateClanGoldChange(clan, true, false, false);
                    dailyGoldChange = (float)Math.Round(explained.ResultNumber, 1);
                }
            }
            catch (Exception)
            {
                dailyGoldChange = totalWage.HasValue ? (float?)(-totalWage.Value) : null;
            }

            // ---- 组装 objective / extensions 公共部分 ----
            TelemetryJson.SetObjective(frame, mainQuestId, mainQuestText, subObjectives);

            var extensions = (JObject)frame["extensions"];
            extensions["campaign_day"] = campaignDay;
            extensions["clan_tier"] = tier;
            extensions["campaign_stage"] = stage;
            extensions["season_day"] = seasonDay;
            if (partySize.HasValue) extensions["party_size"] = partySize.Value;
            if (partyLimit.HasValue) extensions["party_limit"] = partyLimit.Value;
            if (morale.HasValue) extensions["party_morale"] = (float)Math.Round(morale.Value, 1);
            if (foodDays.HasValue) extensions["food_days"] = foodDays.Value;
            if (dailyGoldChange.HasValue) extensions["daily_gold_change"] = dailyGoldChange.Value;
            if (woundedRatio.HasValue) extensions["party_wounded_ratio"] = woundedRatio.Value;
            extensions["conspiracy_strength"] = conspiracyStrength.HasValue ? (JToken)conspiracyStrength.Value : JValue.CreateNull();
            extensions["dragon_banner_delivered"] = bannerDelivered;
            extensions["conspiracy_active"] = conspiracyActive;
            extensions["banner_quest_ongoing"] = bannerQuestOngoing;
            if (partyComposition.Count > 0) extensions["party_composition"] = partyComposition;
            if (troopRoster.Count > 0) extensions["troop_roster"] = troopRoster;
            if (activeQuestNames.Count > 0) extensions["active_quests"] = activeQuestNames;
        }

        public static JObject BuildCampaignFrame(string mode)
        {
            JObject frame = TelemetryJson.Base(mode);
            FillCampaignContext(frame);

            Clan clan = null;
            MobileParty party = null;
            Kingdom kingdom = null;
            try { clan = Clan.PlayerClan; } catch (Exception) { }
            try { party = MobileParty.MainParty; } catch (Exception) { }
            try { kingdom = clan?.Kingdom; } catch (Exception) { }

            // ---- 位置（大地图 2D，z=0）与朝向（行军方向 Bearing）----
            float? px = null, py = null;
            double? yaw = null;
            try
            {
                if (party != null)
                {
                    var pos2d = party.GetPosition2D;
                    px = pos2d.x;
                    py = pos2d.y;
                    Vec2 bearing = party.Bearing;
                    if (bearing.x != 0f || bearing.y != 0f)
                    {
                        yaw = TelemetryJson.YawFromDirection(bearing.x, bearing.y);
                    }
                }
            }
            catch (Exception)
            {
            }
            TelemetryJson.SetPosition(frame, px, py, 0f, yaw);

            // ---- 区域：大地图态统一共用区域 ID（与 pois.json 全图 POI 严格一致）----
            // campaign_map → calradia_map；地图级围城 → siege_zone（story 节点 preferred_zone_ids 对齐）
            string zoneName = null;
            try
            {
                Settlement nearest = FindNearestTown(px, py, 25f);
                if (nearest == null)
                {
                    nearest = FindNearestSettlement(px, py, 25f);
                }
                if (nearest != null)
                {
                    zoneName = nearest.Name?.ToString();
                }
            }
            catch (Exception)
            {
            }

            var extensions = (JObject)frame["extensions"];
            int stage = extensions.Value<int>("campaign_stage");
            string mapZoneId = mode == "siege" ? "siege_zone" : "calradia_map";
            TelemetryJson.SetRegion(frame, stage, mapZoneId, zoneName, null);

            // ---- 沙盒/无主线任务时合成确定性阶段目标 ID（0ms L1 稳定命中）----
            // 兜底约定：只要 FillCampaignContext 拿到了真实主线 QuestBase.StringId（current_id 非空），
            // 就绝不覆盖它——即使该 ID 尚未被 story_graph.json 收录，也原样保留，
            // 供 core.discovery 实机采集后回填知识库，避免剧情模式大地图断链丢信息
            try
            {
                var obj = (JObject)frame["objective"];
                string currentId = (string)obj["current_id"];
                if (string.IsNullOrEmpty(currentId))
                {
                    TelemetryJson.SetObjective(
                        frame,
                        TelemetryJson.SyntheticObjectiveId(mode, stage),
                        TelemetryJson.SyntheticObjectiveText(mode, stage),
                        (JArray)obj["sub_objectives"]);
                }
            }
            catch (Exception)
            {
            }

            // ---- 附近敌意部队 / 友军 / 交互点 ----
            var hostiles = new JArray();
            var allies = new JArray();
            var interactableList = new List<Tuple<float, JObject>>();
            float radius = (float)TelemetryConfig.Instance.NearbyRadius;
            try
            {
                if (party != null && px.HasValue)
                {
                    foreach (MobileParty other in MobileParty.All)
                    {
                        if (other == null || other == party || other.MapFaction == null)
                        {
                            continue;
                        }
                        float ox, oy;
                        try
                        {
                            var pos = other.GetPosition2D;
                            ox = pos.x;
                            oy = pos.y;
                        }
                        catch (Exception)
                        {
                            continue;
                        }
                        float dist = TelemetryJson.MapDistance(px.Value, py.Value, ox, oy);
                        if (dist > radius)
                        {
                            continue;
                        }
                        bool visible = false;
                        try { visible = other.IsVisible; } catch (Exception) { }
                        bool insideSettlement = false;
                        try { insideSettlement = other.CurrentSettlement != null; } catch (Exception) { }

                        bool hostile = false;
                        try
                        {
                            hostile = other.IsBandit;
                            if (!hostile)
                            {
                                // 以玩家当前所属势力（party.MapFaction）为基准判定敌对：
                                // 独立家族 → 自身 Clan，封臣/雇佣兵 → 所属王国，均准确；
                                // 修复此前固定用 Clan.PlayerClan 导致雇佣兵时期漏判王敌的问题
                                IFaction playerFaction = party.MapFaction ?? Clan.PlayerClan;
                                if (playerFaction != null)
                                {
                                    hostile = FactionManager.IsAtWarAgainstFaction(playerFaction, other.MapFaction);
                                }
                            }
                        }
                        catch (Exception)
                        {
                        }

                        string kind = null;
                        try
                        {
                            if (other.IsGarrison) kind = "garrison";
                            else if (other.IsCaravan) kind = "caravan";
                            else if (other.IsBandit) kind = "bandit";
                            else if (other.IsLordParty) kind = "lord_party";
                            else if (other.IsVillager) kind = "villagers";
                            else if (other.IsMilitia) kind = "militia";
                        }
                        catch (Exception)
                        {
                        }
                        if (kind == null)
                        {
                            kind = "party";
                        }

                        var entry = new JObject
                        {
                            ["id"] = other.StringId,
                            ["name"] = other.Name?.ToString(),
                            ["kind"] = kind,
                            ["position"] = TelemetryJson.Vec2Obj(ox, oy, 0f),
                            ["distance"] = Math.Round(dist, 1),
                        };
                        if (hostile)
                        {
                            // 战争迷雾外的敌军与城内驻军/民兵不算“附近威胁”
                            if (visible && !insideSettlement && hostiles.Count < 6)
                            {
                                hostiles.Add(entry);
                            }
                        }
                        else if (visible && !insideSettlement && kingdom != null)
                        {
                            bool isAlly = false;
                            try
                            {
                                // Kingdom.AlliedKingdoms（MBReadOnlyList<Kingdom>）已在本机
                                // PC@v1.3.4（Steam buildid 26566465）TaleWorlds.CampaignSystem.dll
                                // 反射核验存在并以真实 DLL 编译通过；旧版（v1.2.x）无此属性的机型请改用
                                // 仅 other.MapFaction == kingdom 判定，切勿直接引用该属性
                                isAlly = other.MapFaction == kingdom ||
                                         kingdom.AlliedKingdoms.Any(f => ReferenceEquals(f, other.MapFaction));
                            }
                            catch (Exception)
                            {
                                // AlliedKingdoms 访问异常时退化为直属王国判定，绝不中断采集
                                isAlly = other.MapFaction == kingdom;
                            }
                            if (isAlly && allies.Count < 3)
                            {
                                allies.Add(entry);
                            }
                        }
                    }
                }
            }
            catch (Exception)
            {
            }

            try
            {
                if (px.HasValue)
                {
                    foreach (Settlement settlement in Settlement.All)
                    {
                        if (settlement == null)
                        {
                            continue;
                        }
                        float sx, sy;
                        try
                        {
                            var pos = settlement.GetPosition2D;
                            sx = pos.x;
                            sy = pos.y;
                        }
                        catch (Exception)
                        {
                            continue;
                        }
                        float dist = TelemetryJson.MapDistance(px.Value, py.Value, sx, sy);
                        if (dist > 25f)
                        {
                            continue;
                        }
                        string kind = "settlement";
                        if (settlement.IsTown) kind = "town";
                        else if (settlement.IsCastle) kind = "castle";
                        else if (settlement.IsHideout) kind = "hideout";
                        else if (settlement.IsVillage)
                        {
                            bool castleBound = false;
                            try
                            {
                                castleBound = settlement.Village?.Bound != null && settlement.Village.Bound.IsCastle;
                            }
                            catch (Exception)
                            {
                            }
                            // 城堡绑定村是贵族兵征募点：kind 必须与 config.collectible_kinds 对齐（Alt+H 罗盘）
                            kind = castleBound ? "recruit_village" : "village";
                        }
                        interactableList.Add(Tuple.Create(dist, new JObject
                        {
                            ["id"] = settlement.StringId,
                            ["name"] = settlement.Name?.ToString(),
                            ["kind"] = kind,
                            ["position"] = TelemetryJson.Vec2Obj(sx, sy, 0f),
                            ["distance"] = Math.Round(dist, 1),
                        }));
                    }
                }
            }
            catch (Exception)
            {
            }

            var interactables = new JArray();
            foreach (var item in interactableList.OrderBy(t => t.Item1).Take(8))
            {
                interactables.Add(item.Item2);
            }

            TelemetryJson.SetEntities(frame, hostiles, allies, interactables);

            // ---- 领地治理与防叛乱雷达 ----
            try
            {
                if (clan != null)
                {
                    var fiefs = clan.Fiefs;
                    int fiefCount = 0;
                    int mismatchCount = 0;
                    string lowestTown = null;
                    float lowestLoyalty = float.MaxValue;
                    float lowestSecurity = 0f;
                    float lowestFood = 0f;
                    foreach (Town fiefTown in fiefs)
                    {
                        if (fiefTown == null)
                        {
                            continue;
                        }
                        fiefCount++;
                        Town town = fiefTown;
                        try
                        {
                            Settlement fiefSettlement = town.Settlement;
                            if (fiefSettlement != null && fiefSettlement.Culture != null && clan.Culture != null &&
                                !ReferenceEquals(fiefSettlement.Culture, clan.Culture))
                            {
                                mismatchCount++;
                            }
                        }
                        catch (Exception)
                        {
                        }
                        float loyalty = 0f, security = 0f, foodStocks = 0f;
                        try { loyalty = town.Loyalty; } catch (Exception) { }
                        try { security = town.Security; } catch (Exception) { }
                        try { foodStocks = town.FoodStocks; } catch (Exception) { }
                        if (loyalty < lowestLoyalty)
                        {
                            lowestLoyalty = loyalty;
                            // 玩家面向字段必须是中文城名，而不是引擎内部 StringId
                            lowestTown = town.Name?.ToString() ?? town.StringId;
                            lowestSecurity = security;
                            lowestFood = foodStocks;
                        }
                    }
                    if (fiefCount > 0 && lowestTown != null)
                    {
                        extensions["fief_alert"] = new JObject
                        {
                            ["lowest_loyalty_town"] = lowestTown,
                            ["lowest_loyalty"] = Math.Round(lowestLoyalty, 1),
                            ["security"] = Math.Round(lowestSecurity, 1),
                            ["food_stocks"] = Math.Round(lowestFood, 1),
                            ["owned_fiefs"] = fiefCount,
                            ["culture_mismatch_count"] = mismatchCount,
                        };
                    }
                }
            }
            catch (Exception)
            {
            }

            // ---- 外交战争列表 ----
            try
            {
                if (kingdom != null)
                {
                    var wars = new JArray();
                    foreach (IFaction faction in kingdom.FactionsAtWarWith)
                    {
                        if (faction == null)
                        {
                            continue;
                        }
                        string name = null;
                        try { name = faction.Name?.ToString(); } catch (Exception) { }
                        float? ratio = null;
                        var otherKingdom = faction as Kingdom;
                        if (otherKingdom != null)
                        {
                            try
                            {
                                float mine = kingdom.CurrentTotalStrength;
                                float theirs = otherKingdom.CurrentTotalStrength;
                                if (theirs > 0.001f)
                                {
                                    ratio = (float)Math.Round(mine / theirs, 2);
                                }
                            }
                            catch (Exception)
                            {
                            }
                        }
                        wars.Add(new JObject
                        {
                            ["name"] = ratio.HasValue
                                ? $"与{name}交战（战力比 {ratio.Value:0.00}）"
                                : $"与{name}交战",
                        });
                        if (wars.Count >= 4)
                        {
                            break;
                        }
                    }
                    if (wars.Count > 0)
                    {
                        extensions["active_wars"] = wars;
                    }
                }
            }
            catch (Exception)
            {
            }

            // ---- 攻城状态（mode == "siege"）----
            try
            {
                if (mode == "siege" && party != null && party.SiegeEvent != null)
                {
                    var siege = party.SiegeEvent;
                    var settlement = party.BesiegedSettlement;
                    var siegeState = new JObject { ["is_besieging"] = true };
                    int campEngines = 0;
                    int wallBreaches = 0;
                    try
                    {
                        var side = siege.GetSiegeEventSide(BattleSideEnum.Attacker);
                        campEngines = siege.GetPreparedAndActiveSiegeEngines(side)?.Count ?? 0;
                    }
                    catch (Exception)
                    {
                    }
                    try
                    {
                        if (settlement?.Town != null && settlement.SettlementWallSectionHitPointsRatioList != null)
                        {
                            foreach (float ratio in settlement.SettlementWallSectionHitPointsRatioList)
                            {
                                if (ratio <= 0.05f)
                                {
                                    wallBreaches++;
                                }
                            }
                        }
                    }
                    catch (Exception)
                    {
                    }
                    siegeState["camp_engines"] = campEngines;
                    siegeState["wall_breaches"] = wallBreaches;
                    extensions["siege_state"] = siegeState;
                }
            }
            catch (Exception)
            {
            }

            // ---- 实时跑商参谋（30s 节流缓存；isSelling 语义与库存校验修复）----
            try
            {
                if (px.HasValue)
                {
                    Settlement here = FindNearestTown(px.Value, py.Value, 8f);
                    string hereId = here?.StringId;
                    DateTime nowUtc = DateTime.UtcNow;
                    if (!string.IsNullOrEmpty(hereId))
                    {
                        // 缓存命中只按「城镇 ID + 30 秒」判定：无利润城镇算出的空结果（null）
                        // 也必须走缓存，避免每秒对无利润城镇做全量重算（P2 缓存穿透修复）；
                        // 仅在缓存确实有内容时才写 extensions["trade_tip"]
                        if (_cachedTradeTownId == hereId &&
                            (nowUtc - _lastTradeTipUtc).TotalSeconds < 30.0)
                        {
                            if (_cachedTradeTip != null)
                            {
                                extensions["trade_tip"] = _cachedTradeTip;
                            }
                        }
                        else
                        {
                            var tip = ComputeTradeTips(here, px.Value, py.Value);
                            _cachedTradeTownId = hereId;
                            _cachedTradeTip = tip;
                            _lastTradeTipUtc = nowUtc;
                            if (tip != null)
                            {
                                extensions["trade_tip"] = tip;
                            }
                        }
                    }
                }
            }
            catch (Exception)
            {
            }

            // ---- 同伴岗位雷达（60s 节流缓存：不再每秒全扫千余名英雄）----
            try
            {
                DateTime nowUtc = DateTime.UtcNow;
                if (_cachedCompanionRadar == null ||
                    (nowUtc - _lastCompanionRadarUtc).TotalSeconds >= 60.0)
                {
                    _cachedCompanionRadar = BuildCompanionRadar(px, py);
                    _lastCompanionRadarUtc = nowUtc;
                }
                if (_cachedCompanionRadar != null && _cachedCompanionRadar.Count > 0)
                {
                    extensions["companion_radar"] = _cachedCompanionRadar;
                }
            }
            catch (Exception)
            {
            }

            return frame;
        }

        private static Settlement FindNearestTown(float? px, float? py, float maxDist)
        {
            if (!px.HasValue)
            {
                return null;
            }
            Settlement best = null;
            float bestDist = maxDist;
            foreach (Settlement settlement in Settlement.All)
            {
                if (settlement == null || !settlement.IsTown)
                {
                    continue;
                }
                float sx, sy;
                try
                {
                    var pos = settlement.GetPosition2D;
                    sx = pos.x;
                    sy = pos.y;
                }
                catch (Exception)
                {
                    continue;
                }
                float dist = TelemetryJson.MapDistance(px.Value, py.Value, sx, sy);
                if (dist < bestDist)
                {
                    bestDist = dist;
                    best = settlement;
                }
            }
            return best;
        }

        private static Settlement FindNearestSettlement(float? px, float? py, float maxDist)
        {
            if (!px.HasValue)
            {
                return null;
            }
            Settlement best = null;
            float bestDist = maxDist;
            foreach (Settlement settlement in Settlement.All)
            {
                if (settlement == null)
                {
                    continue;
                }
                float sx, sy;
                try
                {
                    var pos = settlement.GetPosition2D;
                    sx = pos.x;
                    sy = pos.y;
                }
                catch (Exception)
                {
                    continue;
                }
                float dist = TelemetryJson.MapDistance(px.Value, py.Value, sx, sy);
                if (dist < bestDist)
                {
                    bestDist = dist;
                    best = settlement;
                }
            }
            return best;
        }

        /// <summary>
        /// Top 3 动态商路：买城按买入价（isSelling=false）、卖城按卖出价（isSelling=true），
        /// 且买城必须有现货（ItemRoster.GetItemNumber &gt; 0），不再推荐“没货”或“实际亏钱”的商路。
        /// 附近城镇先按距离排序再取前 4，保证推荐的是路程最近的销路。
        /// </summary>
        private static JObject ComputeTradeTips(Settlement here, float px, float py)
        {
            Town hereTown = here.Town;
            if (hereTown == null)
            {
                return null;
            }
            var nearTowns = new List<Tuple<float, Settlement>>();
            foreach (Settlement settlement in Settlement.All)
            {
                if (settlement == null || !settlement.IsTown || settlement == here)
                {
                    continue;
                }
                float sx, sy;
                try
                {
                    var pos = settlement.GetPosition2D;
                    sx = pos.x;
                    sy = pos.y;
                }
                catch (Exception)
                {
                    continue;
                }
                float dist = TelemetryJson.MapDistance(px, py, sx, sy);
                if (dist < 60f)
                {
                    nearTowns.Add(Tuple.Create(dist, settlement));
                }
            }
            var targetTowns = nearTowns.OrderBy(t => t.Item1).Take(4).Select(t => t.Item2).ToList();
            if (targetTowns.Count == 0)
            {
                return null;
            }

            var routes = new List<Tuple<int, string>>();
            foreach (ItemObject item in TradeItems())
            {
                if (item == null)
                {
                    continue;
                }
                int stock = 0;
                try { stock = here.ItemRoster.GetItemNumber(item); } catch (Exception) { }
                if (stock <= 0)
                {
                    continue;
                }
                int buyPrice;
                try
                {
                    // 玩家从本城买入 → 按买入价（isSelling=false）
                    buyPrice = hereTown.MarketData.GetPrice(item, null, false, null);
                }
                catch (Exception)
                {
                    continue;
                }
                string itemName = null;
                try { itemName = item.Name?.ToString(); } catch (Exception) { }
                foreach (Settlement other in targetTowns)
                {
                    int sellPrice;
                    try
                    {
                        // 玩家向目标城卖出 → 按卖出价（isSelling=true），修复买卖价差被忽略的 Bug
                        sellPrice = other.Town.MarketData.GetPrice(item, null, true, null);
                    }
                    catch (Exception)
                    {
                        continue;
                    }
                    int profit = sellPrice - buyPrice;
                    if (profit <= 0)
                    {
                        continue;
                    }
                    string sellTownName = null;
                    try { sellTownName = other.Name?.ToString(); } catch (Exception) { }
                    routes.Add(Tuple.Create(profit,
                        $"{itemName}：{here.Name?.ToString()} {buyPrice} → {sellTownName} {sellPrice}（净赚 {profit}/件 · 本城现货 {stock}）"));
                }
            }

            if (routes.Count == 0)
            {
                return null;
            }
            var tips = new JObject();
            int rank = 0;
            foreach (var route in routes.OrderByDescending(r => r.Item1).Take(3))
            {
                rank++;
                tips[$"top{rank}"] = route.Item2;
            }
            return tips;
        }

        private static JArray BuildCompanionRadar(float? px, float? py)
        {
            if (!px.HasValue)
            {
                // 无位置时返回空 JArray（而非 null），与跑商参谋一致：
                // 空结果同样进入 60s 节流缓存，杜绝每秒全量重扫（P2 缓存穿透修复）
                return new JArray();
            }
            var candidates = new List<Tuple<float, string>>();
            try
            {
                var medicine = DefaultSkills.Medicine;
                var engineering = DefaultSkills.Engineering;
                var steward = DefaultSkills.Steward;
                var scouting = DefaultSkills.Scouting;
                foreach (Hero hero in Hero.AllAliveHeroes)
                {
                    if (hero == null || !hero.IsWanderer)
                    {
                        continue;
                    }
                    Settlement stay;
                    try
                    {
                        stay = hero.StayingInSettlement;
                    }
                    catch (Exception)
                    {
                        continue;
                    }
                    if (stay == null)
                    {
                        continue;
                    }
                    int medicineValue = 0, engineeringValue = 0, stewardValue = 0, scoutingValue = 0;
                    try { medicineValue = hero.GetSkillValue(medicine); } catch (Exception) { }
                    try { engineeringValue = hero.GetSkillValue(engineering); } catch (Exception) { }
                    try { stewardValue = hero.GetSkillValue(steward); } catch (Exception) { }
                    try { scoutingValue = hero.GetSkillValue(scouting); } catch (Exception) { }
                    int best = Math.Max(Math.Max(medicineValue, engineeringValue), Math.Max(stewardValue, scoutingValue));
                    if (best < 60)
                    {
                        continue;
                    }
                    string role = medicineValue >= engineeringValue && medicineValue >= stewardValue && medicineValue >= scoutingValue ? "医术"
                        : engineeringValue >= stewardValue && engineeringValue >= scoutingValue ? "工程"
                        : stewardValue >= scoutingValue ? "管理" : "侦察";
                    float sx, sy;
                    try
                    {
                        var pos = stay.GetPosition2D;
                        sx = pos.x;
                        sy = pos.y;
                    }
                    catch (Exception)
                    {
                        continue;
                    }
                    float dist = TelemetryJson.MapDistance(px.Value, py.Value, sx, sy);
                    string heroName = null;
                    try { heroName = hero.Name?.ToString(); } catch (Exception) { }
                    string townName = null;
                    try { townName = stay.Name?.ToString(); } catch (Exception) { }
                    candidates.Add(Tuple.Create(dist, $"{heroName}（{role} {best} · {townName}）"));
                }
            }
            catch (Exception)
            {
            }
            var radar = new JArray();
            foreach (var candidate in candidates.OrderBy(c => c.Item1).Take(2))
            {
                radar.Add(new JObject { ["name"] = candidate.Item2 });
            }
            return radar;
        }
    }
}

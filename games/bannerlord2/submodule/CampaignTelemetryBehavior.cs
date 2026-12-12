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

        public static void ClearCaches()
        {
            _tradeItems = null;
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
            bool bannerPhase = false;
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
                        bool ongoing = quest.IsOngoing;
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
                        if (TelemetryJson.IsBannerQuest(quest))
                        {
                            bannerPhase = true;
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
                            activeQuestNames.Add(new JObject
                            {
                                ["name"] = string.IsNullOrEmpty(title) ? id : title,
                                ["days_left"] = daysLeft.HasValue ? (JToken)daysLeft.Value : JValue.CreateNull(),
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
            int stage = TelemetryJson.ComputeCampaignStage(tier, bannerPhase, conspiracyActive);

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
                            var entries = new List<Tuple<int, string, int>>();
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
                                entries.Add(Tuple.Create(battleTier, string.IsNullOrEmpty(name) ? id : name, healthy));
                            }
                            foreach (var entry in entries.OrderByDescending(e => e.Item1).ThenByDescending(e => e.Item3).Take(12))
                            {
                                troopRoster.Add(new JObject
                                {
                                    ["id"] = entry.Item2,
                                    ["name"] = entry.Item2,
                                    ["count"] = entry.Item3,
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

            // ---- 组装 region / objective / extensions 公共部分 ----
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
            extensions["dragon_banner_delivered"] = bannerPhase;
            extensions["conspiracy_active"] = conspiracyActive;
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

            // ---- 当前/最近定居点与区域 ----
            string zoneId = null;
            string zoneName = null;
            try
            {
                Settlement nearest = FindNearestTown(px, py, 25f);
                if (nearest != null)
                {
                    zoneId = nearest.StringId;
                    zoneName = nearest.Name?.ToString();
                }
            }
            catch (Exception)
            {
            }

            var extensions = (JObject)frame["extensions"];
            int stage = extensions.Value<int>("campaign_stage");
            TelemetryJson.SetRegion(frame, stage, zoneId, zoneName, null);

            // ---- 附近敌意部队 / 友军 / 交互点 ----
            var hostiles = new JArray();
            var allies = new JArray();
            var interactables = new JArray();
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

                        bool hostile = false;
                        try
                        {
                            hostile = other.MapFaction.IsBanditFaction || other.IsBandit;
                            if (!hostile && kingdom != null)
                            {
                                hostile = kingdom.FactionsAtWarWith.Any(f => ReferenceEquals(f, other.MapFaction));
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
                            if (hostiles.Count < 6)
                            {
                                hostiles.Add(entry);
                            }
                        }
                        else if (visible && kingdom != null && other.MapFaction == kingdom)
                        {
                            if (allies.Count < 3)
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
                        else if (settlement.IsVillage) kind = "village";
                        else if (settlement.IsHideout) kind = "hideout";
                        interactables.Add(new JObject
                        {
                            ["id"] = settlement.StringId,
                            ["name"] = settlement.Name?.ToString(),
                            ["kind"] = kind,
                            ["position"] = TelemetryJson.Vec2Obj(sx, sy, 0f),
                            ["distance"] = Math.Round(dist, 1),
                        });
                        if (interactables.Count >= 8)
                        {
                            break;
                        }
                    }
                }
            }
            catch (Exception)
            {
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
                            lowestTown = town.StringId;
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

            // ---- 实时跑商参谋（动态差价 Top 商路）----
            try
            {
                if (px.HasValue)
                {
                    Settlement here = FindNearestTown(px.Value, py.Value, 8f);
                    if (here?.Town != null)
                    {
                        var tip = ComputeBestTradeRoute(here, px.Value, py.Value);
                        if (tip != null)
                        {
                            extensions["trade_tip"] = tip;
                        }
                    }
                }
            }
            catch (Exception)
            {
            }

            // ---- 同伴岗位雷达（最近的高技能流浪者）----
            try
            {
                var radar = BuildCompanionRadar(px, py);
                if (radar != null && radar.Count > 0)
                {
                    extensions["companion_radar"] = radar;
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

        private static JObject ComputeBestTradeRoute(Settlement here, float px, float py)
        {
            Town hereTown = here.Town;
            var nearTowns = new List<Settlement>();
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
                    nearTowns.Add(settlement);
                }
                if (nearTowns.Count >= 4)
                {
                    break;
                }
            }
            if (nearTowns.Count == 0)
            {
                return null;
            }

            string bestItemName = null;
            string bestSellTown = null;
            int bestBuyPrice = 0;
            int bestSellPrice = 0;
            int bestProfit = 0;

            foreach (ItemObject item in TradeItems())
            {
                int buyPrice;
                try
                {
                    buyPrice = hereTown.MarketData.GetPrice(item, null, false, null);
                }
                catch (Exception)
                {
                    continue;
                }
                foreach (Settlement other in nearTowns)
                {
                    int sellPrice;
                    try
                    {
                        sellPrice = other.Town.MarketData.GetPrice(item, null, false, null);
                    }
                    catch (Exception)
                    {
                        continue;
                    }
                    int profit = sellPrice - buyPrice;
                    if (profit > bestProfit)
                    {
                        bestProfit = profit;
                        bestItemName = item.Name?.ToString();
                        bestSellTown = other.Name?.ToString();
                        bestBuyPrice = buyPrice;
                        bestSellPrice = sellPrice;
                    }
                }
            }

            if (bestProfit <= 0 || string.IsNullOrEmpty(bestItemName))
            {
                return null;
            }
            return new JObject
            {
                ["item"] = bestItemName,
                ["buy_town"] = here.Name?.ToString(),
                ["buy_price"] = bestBuyPrice,
                ["sell_town"] = bestSellTown,
                ["sell_price"] = bestSellPrice,
                ["est_profit"] = bestProfit,
            };
        }

        private static JArray BuildCompanionRadar(float? px, float? py)
        {
            if (!px.HasValue)
            {
                return null;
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

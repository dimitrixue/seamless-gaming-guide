using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Drawing;
using System.Net;
using System.Text;
using System.Threading;
using System.Web.Script.Serialization;
using GTA;
using GTA.Math;
using GTA.Native;
using GTA.UI;

namespace GTAVCopilotTelemetry
{
    public class GTAVTelemetryMod : Script
    {
        private readonly string _telemetryFilePath;
        private readonly string _commandsFilePath;
        private readonly string _staticPoisFilePath;
        private readonly string _modErrorLogPath;
        private readonly string _modLoadedMarkerPath;
        private readonly JavaScriptSerializer _serializer = new JavaScriptSerializer();
        private string _sourceSession = Guid.NewGuid().ToString("N");
        private DateTime _lastIoUtc = DateTime.MinValue;
        private DateTime _lastObjectiveScanUtc = DateTime.MinValue;
        private string _lastObjectiveMission;
        private string _objectiveBlipsJson = "[]";
        private DateTime _lastErrorLogUtc = DateTime.MinValue;
        private DateTime _commandsExpireUtc = DateTime.MinValue;
        private bool _staticPoisExported;
        private bool _cutsceneActive;
        private readonly bool _enableInGameHints =
            Environment.GetEnvironmentVariable("GTAV_COPILOT_IN_GAME_HINTS") == "1";
        private readonly bool _useFileBridge =
            Environment.GetEnvironmentVariable("GTAV_COPILOT_FILE_BRIDGE") == "1";
        private readonly object _outputLock = new object();
        private readonly Dictionary<string, Action> _pendingOutput = new Dictionary<string, Action>();
        private bool _stoppingOutput;
        private Dictionary<string, object> _commandSnapshot;
        private List<Dictionary<string, object>> _drawMarkers = new List<Dictionary<string, object>>();
        private string _notification;
        private Blip _evasionBlip;
        private bool _hasGpsTarget;
        private Vector3 _gpsTarget;
        private int _gpsDirection;
        private float _gpsDistM;
        private string _hudArrow = "";
        private float? _hudBearingDeg;
        private string _hudText = "";
        private Color _hudColor = Color.FromArgb(230, 0, 220, 140);

        private static readonly string[] KnownMissionScripts = new string[]
        {
            "prologue1", "armenian1", "armenian2", "armenian3",
            "franklin0", "lamar1", "franklin1", "franklin2",
            "family1", "family2", "family3", "family4", "family5", "family6",
            "lester1", "jewelry_setup1", "jewelry_prep1a", "jewelry_prep1b", "jewelry_prep2a", "jewelry_heist",
            "trevor1", "trevor2", "trevor3", "trevor4", "chinese1", "chinese2",
            "fbi1", "fbi2", "fbi3", "fbi4_intro", "fbi4_prep1", "fbi4_prep2", "fbi4_prep3", "fbi4_prep4", "fbi4_prep5", "fbi4", "fbi5a",
            "docks_setup", "docks_prep1", "docks_prep2b", "docks_heista", "docks_heistb",
            "carsteal1", "carsteal2", "carsteal3", "carsteal4",
            "solomon1", "solomon2", "solomon3", "martin1", "exile1", "exile2", "exile3",
            "rural_bank_setup", "rural_bank_prep1", "rural_bank_heist",
            "Michael1", "Michael2", "Michael3", "Michael4",
            "agency_heist1", "agency_heist2", "agency_prep1", "agency_heist3a", "agency_heist3b",
            "finale_heist1", "finale_heist2_intro", "finale_heist_prepa", "finale_heist_prepb", "finale_heist_prepc", "finale_heist_prepd",
            "finale_heist2a", "finale_heist2b", "finalea", "finaleb", "finalec1", "finalec2",
            "assassin_bus", "assassin_hooker", "assassin_multi", "assassin_rankup", "assassin_valet",
            "tonya1", "tonya2", "tonya3", "tonya4", "tonya5",
            "hao1", "paparazzo1", "paparazzo2", "paparazzo3", "omega1", "omega2", "dreyfuss1",
            // Ambient setup scripts can coexist with the live mission. Check them last.
            "fbi4_prep3amb", "agency_prep2amb", "finale_heist_prepeamb"
        };

        private static readonly int[] KnownMissionHashes = Array.ConvertAll(
            KnownMissionScripts, name => unchecked((int)Game.GenerateHash(name)));

        public GTAVTelemetryMod()
        {
            string tempDir = Path.GetTempPath();
            _telemetryFilePath = Path.Combine(tempDir, "gtav_ai_telemetry.json");
            _commandsFilePath = Path.Combine(tempDir, "gtav_ai_commands.json");
            _staticPoisFilePath = Path.Combine(tempDir, "gtav_engine_static_pois.json");
            _modErrorLogPath = Path.Combine(tempDir, "gtav_telemetry_mod_error.log");
            _modLoadedMarkerPath = Path.Combine(tempDir, "gtav_telemetry_mod_loaded.txt");
            new Thread(FlushOutput) { IsBackground = true, Name = "GTA telemetry output" }.Start();
            Aborted += (sender, args) =>
            {
                lock (_outputLock)
                {
                    _stoppingOutput = true;
                    Monitor.Pulse(_outputLock);
                }
            };
            WriteLoadedMarker();
            Tick += OnTick;
            Interval = 0;
        }

        private void WriteLoadedMarker()
        {
            try
            {
                string ver = typeof(Script).Assembly.GetName().Version != null
                    ? typeof(Script).Assembly.GetName().Version.ToString()
                    : "unknown";
                string text = string.Format(
                    CultureInfo.InvariantCulture,
                    "loaded_utc={0:O}\r\ntelemetry_path={1}\r\nshvdn_version={2}\r\n",
                    DateTime.UtcNow,
                    _telemetryFilePath,
                    ver);
                QueueWrite(_modLoadedMarkerPath, text);
            }
            catch (Exception)
            {
            }
        }

        private void LogModError(string stage, Exception ex)
        {
            QueueOutput(_modErrorLogPath, () => WriteModError(stage, ex));
        }

        private void WriteModError(string stage, Exception ex)
        {
            try
            {
                DateTime now = DateTime.UtcNow;
                if ((now - _lastErrorLogUtc).TotalSeconds < 5.0) return;
                _lastErrorLogUtc = now;
                FileInfo info = new FileInfo(_modErrorLogPath);
                if (info.Exists && info.Length > 65536)
                    File.WriteAllText(_modErrorLogPath, "", new UTF8Encoding(false));
                string msg = string.Format(
                    CultureInfo.InvariantCulture,
                    "[{0:O}] [{1}] {2}: {3}\r\n",
                    now,
                    stage,
                    ex.GetType().Name,
                    ex.Message);
                File.AppendAllText(_modErrorLogPath, msg, new UTF8Encoding(false));
            }
            catch (Exception)
            {
            }
        }

        private void OnTick(object sender, EventArgs e)
        {
            try
            {
                Ped playerPed = Game.Player.Character;
                if (playerPed == null || !playerPed.Exists()) return;

                if (!_staticPoisExported)
                {
                    ExportStaticBlips();
                    _staticPoisExported = true;
                }

                bool playerControlOn = Function.Call<bool>(Hash.IS_PLAYER_CONTROL_ON, Game.Player);
                _cutsceneActive = !playerControlOn && Function.Call<bool>(Hash.IS_CUTSCENE_ACTIVE);
                if (_cutsceneActive && _enableInGameHints) ClearEvasionState();

                DateTime now = DateTime.UtcNow;
                if ((now - _lastIoUtc).TotalMilliseconds >= 200)
                {
                    if (_enableInGameHints && !_cutsceneActive)
                    {
                        ApplyCommands(Interlocked.Exchange(ref _commandSnapshot, null));
                        QueueOutput(_commandsFilePath, ReadCommandFile);
                    }
                    WriteTelemetry(playerPed, playerControlOn);
                    _lastIoUtc = now;
                }
                if (_enableInGameHints && !_cutsceneActive) DrawCommands(playerPed);
            }
            catch (Exception ex)
            {
                LogModError("OnTick", ex);
            }
        }

        private static string SafeZoneName(Vector3 pos)
        {
            try { return World.GetZoneLocalizedName(pos) ?? ""; }
            catch (Exception) { return ""; }
        }

        private static string SafeStreetName(Vector3 pos)
        {
            try { return World.GetStreetName(pos) ?? ""; }
            catch (Exception) { return ""; }
        }

        private static string SafeZoneCode(Vector3 pos)
        {
            try { return Function.Call<string>(Hash.GET_NAME_OF_ZONE, pos.X, pos.Y, pos.Z); }
            catch (Exception) { return null; }
        }

        private static readonly KeyValuePair<WeaponHash, string>[] TrackedWeapons = new KeyValuePair<WeaponHash, string>[]
        {
            new KeyValuePair<WeaponHash, string>(WeaponHash.StickyBomb, "粘弹"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.Grenade, "手雷"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.RPG, "火箭筒"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.HomingLauncher, "追踪导弹"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.Minigun, "火神机枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.CarbineRifle, "卡宾步枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.SpecialCarbine, "特制卡宾"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.AssaultRifle, "突击步枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.PumpShotgun, "泵动式霰弹枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.AssaultShotgun, "突击霰弹枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.MicroSMG, "微型冲锋枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.SMG, "冲锋枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.APPistol, "穿甲手枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.CombatPistol, "战斗手枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.Pistol, "手枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.SniperRifle, "狙击步枪"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.HeavySniper, "重型狙击"),
            new KeyValuePair<WeaponHash, string>(WeaponHash.Knife, "小刀"),
        };

        private static string FriendlyWeaponName(WeaponHash hash)
        {
            for (int i = 0; i < TrackedWeapons.Length; i++)
            {
                if (TrackedWeapons[i].Key == hash) return TrackedWeapons[i].Value;
            }
            return hash == WeaponHash.Unarmed ? "空手" : hash.ToString();
        }

        private static string SafeWeaponName(Ped playerPed)
        {
            try
            {
                if (playerPed.Weapons != null && playerPed.Weapons.Current != null)
                    return playerPed.Weapons.Current.Hash.ToString();
            }
            catch (Exception)
            {
            }
            return null;
        }

        private static string NullableIntJson(int? value)
        {
            return value.HasValue ? value.Value.ToString(CultureInfo.InvariantCulture) : "null";
        }

        private void SafeWeaponDetails(Ped playerPed, out string currentDetailJson, out string weaponsListJson)
        {
            currentDetailJson = "null";
            weaponsListJson = "[]";
            try
            {
                WeaponCollection col = playerPed.Weapons;
                if (col == null) return;
                Weapon cur = col.Current;
                if (cur != null)
                {
                    WeaponHash h = cur.Hash;
                    string label = FriendlyWeaponName(h);
                    int? inClip = null, maxClip = null, totalAmmo = null;
                    try { inClip = Math.Max(0, cur.AmmoInClip); } catch (Exception) { }
                    try { maxClip = Math.Max(0, cur.MaxAmmoInClip); } catch (Exception) { }
                    try { totalAmmo = Math.Max(0, cur.Ammo); } catch (Exception) { }
                    int? reserve = (totalAmmo.HasValue && inClip.HasValue)
                        ? (int?)Math.Max(0, totalAmmo.Value - inClip.Value)
                        : null;
                    currentDetailJson = string.Format(
                        CultureInfo.InvariantCulture,
                        "{{\"name\":{0},\"raw_name\":{1},\"ammo_loaded\":{2},\"ammo_max\":{3},\"ammo_in_case\":{4},\"ammo_total\":{5}}}",
                        JsonText(label),
                        JsonText(h.ToString()),
                        NullableIntJson(inClip),
                        NullableIntJson(maxClip),
                        NullableIntJson(reserve),
                        NullableIntJson(totalAmmo));
                }

                List<string> owned = new List<string>();
                for (int i = 0; i < TrackedWeapons.Length; i++)
                {
                    try
                    {
                        WeaponHash wh = TrackedWeapons[i].Key;
                        if (!col.HasWeapon(wh)) continue;
                        Weapon w = col[wh];
                        if (w == null) continue;
                        int? wTotal = null, wInClip = null;
                        try { wTotal = Math.Max(0, w.Ammo); } catch (Exception) { }
                        try { wInClip = Math.Max(0, w.AmmoInClip); } catch (Exception) { }
                        if (wTotal.HasValue && wTotal.Value <= 0 && wh != WeaponHash.Knife) continue;
                        owned.Add(string.Format(
                            CultureInfo.InvariantCulture,
                            "{{\"name\":{0},\"ammo_loaded\":{1},\"ammo_total\":{2}}}",
                            JsonText(TrackedWeapons[i].Value),
                            NullableIntJson(wInClip),
                            NullableIntJson(wTotal)));
                        if (owned.Count >= 8) break;
                    }
                    catch (Exception) { }
                }
                weaponsListJson = "[" + string.Join(",", owned.ToArray()) + "]";
            }
            catch (Exception)
            {
            }
        }

        private static int? SafeWantedLevel()
        {
            try
            {
                return Function.Call<int>(Hash.GET_PLAYER_WANTED_LEVEL, Game.Player);
            }
            catch (Exception)
            {
                return null;
            }
        }

        // Story Mode only. See knowledge/sources.json for the matching coordinate order.
        private DateTime _nextCollectibleScan;
        private string _collectionJson = "null";
        private string _collectionStatus = "waiting";
        private bool _loadingSave;
        private bool? _lettersActive;

        private static readonly int[] BridgeSlots = {
            0, 1, 3, 4, 5, 6, 7, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18,
            19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 38, 39,
            40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 61, 62, 63, 64, 67, 68, 69
        };

        private static string PointId(string kind, int index)
        {
            return kind + "_" + (index + 1).ToString("D2", CultureInfo.InvariantCulture);
        }

        private static void ReadPackages(List<string> found, string kind, int first, int count)
        {
            for (int i = 0; i < count; i++)
                if (Function.Call<bool>(Hash.GET_PACKED_STAT_BOOL_CODE, first + i, -1))
                    found.Add(PointId(kind, i));
        }

        private static bool ReadJumps(List<string> found, OutputArgument value)
        {
            int mask = Function.Call<int>(Hash.GET_HASH_KEY, "USJS_COMPLETED_MASK");
            int start = found.Count;
            for (int i = 0; i < 50; i++)
            {
                if (!Function.Call<bool>(Hash.STAT_GET_MASKED_INT, mask, value, i, 1, -1))
                    return false;
                if (value.GetResult<int>() != 0) found.Add(PointId("stunt_jump", i));
            }
            return found.Count - start == Function.Call<int>(Hash.GET_NUM_SUCCESSFUL_STUNT_JUMPS);
        }

        private static bool ReadBridges(List<string> found, OutputArgument value)
        {
            // Enhanced TU 1.73 flyunderbridges. Never use these globals on another build.
            Version v = Game.FileVersion;
            if (v == null || v.Major != 1 || v.Minor != 0 || v.Build != 1158 ||
                (v.Revision != 16 && v.Revision != 13)) return false;
            int stat = Function.Call<int>(Hash.GET_HASH_KEY, "SP_UNDER_THE_BRIDGE_COUNT");
            if (!Function.Call<bool>(Hash.STAT_GET_INT, stat, value, -1)) return false;
            int[] words = new int[3];
            for (int i = 0; i < words.Length; i++)
                words[i] = GlobalVariable.Get(114990 + 10058 + 96 + i).Read<int>();
            int start = found.Count;
            for (int i = 0; i < BridgeSlots.Length; i++)
            {
                int slot = BridgeSlots[i];
                if ((words[slot / 32] & (1 << (slot % 32))) != 0)
                    found.Add(PointId("under_bridge", i));
            }
            return found.Count - start == value.GetResult<int>();
        }

        private void RefreshCollectibles(DateTime now)
        {
            if (now < _nextCollectibleScan) return;
            _nextCollectibleScan = now.AddSeconds(2);
            _lettersActive = null;
            try
            {
                int script = Function.Call<int>(Hash.GET_HASH_KEY, "letterscraps");
                _lettersActive = Function.Call<int>(Hash.GET_NUMBER_OF_THREADS_RUNNING_THE_SCRIPT_WITH_THIS_HASH, script) > 0;
            }
            catch (Exception ex) { LogModError("LetterAvailability", ex); }
            var found = new List<string>();
            var missing = new List<string>();
            try
            {
                ReadPackages(found, "letter_scrap", 705, 50);
                ReadPackages(found, "spaceship_part", 755, 50);
                ReadPackages(found, "epsilon_tract", 805, 10);
                ReadPackages(found, "nuclear_waste", 815, 30);
            }
            catch (Exception ex)
            {
                found.Clear();
                missing.Add("packages");
                LogModError("Collectibles", ex);
            }
            using (var value = new OutputArgument())
            {
                foreach (string group in new[] { "stunt_jump", "under_bridge" })
                {
                    int start = found.Count;
                    try
                    {
                        if (group == "stunt_jump" ? ReadJumps(found, value) : ReadBridges(found, value))
                            continue;
                    }
                    catch (Exception ex) { LogModError(group, ex); }
                    found.RemoveRange(start, found.Count - start);
                    missing.Add(group);
                }
            }
            _collectionJson = _serializer.Serialize(found);
            _collectionStatus = missing.Count == 0 ? "complete" : "unknown:" + string.Join(",", missing);
        }

        // A single, short-lived request from the focused POI picker. Disk I/O stays off the game thread.
        private Dictionary<string, object> _waypointRequest;
        private string _waypointReceipt;
        private int _waypointPollPending;

        private void ReadWaypoint(string session)
        {
            string path = Path.Combine(Path.GetTempPath(), "sgg-waypoint-" + session + ".json");
            try
            {
                if (!File.Exists(path) || new FileInfo(path).Length > 1024) return;
                string json = File.ReadAllText(path, Encoding.UTF8);
                File.Delete(path);
                var request = new JavaScriptSerializer().Deserialize<Dictionary<string, object>>(json);
                Interlocked.Exchange(ref _waypointRequest, request);
            }
            catch (Exception ex) { WriteModError("ReadWaypoint", ex); }
            finally { Interlocked.Exchange(ref _waypointPollPending, 0); }
        }

        private static string GetActiveWaypointJson()
        {
            try
            {
                int blip = Function.Call<int>(Hash.GET_FIRST_BLIP_INFO_ID, 8);
                if (!Function.Call<bool>(Hash.DOES_BLIP_EXIST, blip)) return "null";
                Vector3 wp = Function.Call<Vector3>(Hash.GET_BLIP_COORDS, blip);
                if (float.IsNaN(wp.X) || float.IsInfinity(wp.X) ||
                    float.IsNaN(wp.Y) || float.IsInfinity(wp.Y) ||
                    float.IsNaN(wp.Z) || float.IsInfinity(wp.Z)) return "null";
                return new JavaScriptSerializer().Serialize(new Dictionary<string, object> {
                    { "x", Math.Round((double)wp.X, 2) },
                    { "y", Math.Round((double)wp.Y, 2) },
                    { "z", Math.Round((double)wp.Z, 2) }
                });
            }
            catch (Exception)
            {
                return "null";
            }
        }

        private void UpdateWaypoint(bool freeRoam, bool allowExplicitMission)
        {
            string session = _sourceSession;
            if (Interlocked.Exchange(ref _waypointPollPending, 1) == 0)
                QueueOutput("waypoint", () => ReadWaypoint(session));
            var request = Interlocked.Exchange(ref _waypointRequest, null);
            if (request == null) return;
            try
            {
                string id = request["id"] as string;
                Guid token;
                if (!Guid.TryParseExact(id, "N", out token) || (string)request["session"] != session) return;
                _waypointReceipt = "rejected:" + id;
                long age = DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() - Convert.ToInt64(request["created_ms"]);
                bool allowMission = request.ContainsKey("allow_mission") && request["allow_mission"] != null
                    && Convert.ToBoolean(request["allow_mission"], CultureInfo.InvariantCulture);
                bool hasExplicitField = request.ContainsKey("explicit_request") && request["explicit_request"] != null;
                bool explicitRequest = hasExplicitField
                    && Convert.ToBoolean(request["explicit_request"], CultureInfo.InvariantCulture);
                bool freeRoamPermitted = freeRoam && explicitRequest;
                bool missionPermitted = allowExplicitMission && allowMission && explicitRequest;
                bool permitted = freeRoamPermitted || missionPermitted;
                if (!permitted || age < -1000 || age > 15000) return;
                float x = Number(request, "x"), y = Number(request, "y");
                if (!(x >= -5000 && x <= 5000 && y >= -5000 && y <= 9000)) return;
                Function.Call(Hash.SET_NEW_WAYPOINT, x, y);
                _waypointReceipt = "sent:" + id;
            }
            catch (Exception ex) { LogModError("UpdateWaypoint", ex); }
        }

        private void WriteTelemetry(Ped playerPed, bool playerControlOn)
        {
            try
            {
                if (Function.Call<bool>(Hash.NETWORK_IS_SESSION_ACTIVE)) return;
                bool loading = Function.Call<bool>(Hash.GET_IS_LOADING_SCREEN_ACTIVE);
                if (loading)
                {
                    _loadingSave = true;
                    return;
                }
                if (_loadingSave)
                {
                    _loadingSave = false;
                    _sourceSession = Guid.NewGuid().ToString("N");
                    _nextCollectibleScan = DateTime.MinValue;
                    _collectionJson = "null";
                    _collectionStatus = "waiting";
                    _waypointReceipt = null;
                    _lettersActive = null;
                }
                Vector3 pos = playerPed.Position;
                float heading = playerPed.Heading;
                bool inVeh = playerPed.IsInVehicle();
                Vehicle currentVeh = inVeh ? playerPed.CurrentVehicle : null;
                float speedMps = (currentVeh != null && currentVeh.Exists())
                    ? currentVeh.Velocity.Length()
                    : playerPed.Velocity.Length();
                string protagonist = "Unknown";
                int modelHash = playerPed.Model.Hash;
                if (modelHash == unchecked((int)PedHash.Michael)) protagonist = "Michael";
                else if (modelHash == unchecked((int)PedHash.Franklin)) protagonist = "Franklin";
                else if (modelHash == unchecked((int)PedHash.Trevor)) protagonist = "Trevor";

                string zoneName = SafeZoneName(pos);
                string streetName = SafeStreetName(pos);
                bool isMissionActive = Game.IsMissionActive;
                string activeMissionScript = isMissionActive ? "unknown" : "freeroam";
                int interiorId = Function.Call<int>(Hash.GET_INTERIOR_FROM_ENTITY, playerPed);
                try
                {
                    for (int i = 0; isMissionActive && i < KnownMissionHashes.Length; i++)
                    {
                        int runningCount = Function.Call<int>(
                            Hash.GET_NUMBER_OF_THREADS_RUNNING_THE_SCRIPT_WITH_THIS_HASH,
                            KnownMissionHashes[i]);
                        if (runningCount > 0)
                        {
                            activeMissionScript = KnownMissionScripts[i];
                            break;
                        }
                    }
                }
                catch (Exception)
                {
                }

                DateTime now = DateTime.UtcNow;
                bool canControl = !_cutsceneActive && playerControlOn && !playerPed.IsDead;
                UpdateWaypoint(!isMissionActive && canControl, isMissionActive && canControl);
                if (!_cutsceneActive && playerControlOn) RefreshCollectibles(now);
                if (activeMissionScript != _lastObjectiveMission || (now - _lastObjectiveScanUtc).TotalMilliseconds >= 600)
                {
                    try { _objectiveBlipsJson = GetActiveObjectiveBlipsJson(pos); }
                    catch (Exception ex)
                    {
                        _objectiveBlipsJson = "[]";
                        LogModError("GetActiveObjectiveBlipsJson", ex);
                    }
                    _lastObjectiveScanUtc = now;
                    _lastObjectiveMission = activeMissionScript;
                }

                string vehicleInfo = inVeh ? "Unknown" : "On Foot";
                string vehicleModel = "";
                string vehicleModelHashJson = "null";
                int tyresBurstCount = 0;
                bool tyresMeasured = false;
                List<string> burstWheelIds = new List<string>();
                string engineHealthJson = "null";
                string isVehOnFireJson = "null";
                string isVehUpsideDownJson = "null";
                if (inVeh && currentVeh != null && currentVeh.Exists())
                {
                    try
                    {
                        int vehicleHash = currentVeh.Model.Hash;
                        vehicleModelHashJson = vehicleHash.ToString(CultureInfo.InvariantCulture);
                        vehicleModel = Function.Call<string>(Hash.GET_DISPLAY_NAME_FROM_VEHICLE_MODEL, vehicleHash);
                        string vehName = "Vehicle";
                        try { vehName = currentVeh.LocalizedName ?? "Vehicle"; }
                        catch (Exception) { }
                        vehicleInfo = string.Format(CultureInfo.InvariantCulture, "{0} (HP: {1}/{2})", vehName, currentVeh.Health, currentVeh.MaxHealth);
                        try { engineHealthJson = string.Format(CultureInfo.InvariantCulture, "{0:F1}", currentVeh.EngineHealth); }
                        catch (Exception) { }
                        try { isVehOnFireJson = currentVeh.IsOnFire ? "true" : "false"; }
                        catch (Exception) { }
                        try { isVehUpsideDownJson = currentVeh.IsUpsideDown ? "true" : "false"; }
                        catch (Exception) { }
                        tyresMeasured = true;
                        for (int wheelId = 0; wheelId <= 5; wheelId++)
                        {
                            try
                            {
                                if (Function.Call<bool>(Hash.IS_VEHICLE_TYRE_BURST, currentVeh, wheelId, false))
                                {
                                    tyresBurstCount++;
                                    burstWheelIds.Add(wheelId.ToString(CultureInfo.InvariantCulture));
                                }
                            }
                            catch (Exception)
                            {
                                tyresMeasured = false;
                            }
                        }
                    }
                    catch (Exception ex)
                    {
                        LogModError("VehicleInspect", ex);
                    }
                }
                string burstWheelIdsJson = tyresMeasured ? "[" + string.Join(",", burstWheelIds.ToArray()) + "]" : "null";
                string isDeadJson = playerPed.IsDead ? "true" : "false";
                bool? inCombatVal = null, inCoverVal = null, isShootingVal = null;
                try { inCombatVal = playerPed.IsInCombat; } catch (Exception) { }
                try { inCoverVal = playerPed.IsInCover; } catch (Exception) { }
                try { isShootingVal = playerPed.IsShooting; } catch (Exception) { }
                string currentWeaponDetailJson;
                string weaponsListJson;
                SafeWeaponDetails(playerPed, out currentWeaponDetailJson, out weaponsListJson);

                int? wantedLevel = SafeWantedLevel();
                bool starsFlashing = wantedLevel > 0 && Function.Call<bool>(Hash.ARE_PLAYER_STARS_GREYED_OUT, Game.Player);
                bool anyTyreBurst = tyresBurstCount > 0;
                bool? anyPoliceInSight = null;
                string nearbyPoliceJson = "[]";
                if (wantedLevel.HasValue && wantedLevel.Value > 0)
                {
                    try { nearbyPoliceJson = GetNearbyPoliceJson(playerPed, out anyPoliceInSight); }
                    catch (Exception ex)
                    {
                        anyPoliceInSight = null;
                        nearbyPoliceJson = "[]";
                        LogModError("GetNearbyPoliceJson", ex);
                    }
                }
                else if (wantedLevel.HasValue && wantedLevel.Value == 0)
                {
                    anyPoliceInSight = false;
                }
                string inPoliceSightJson = anyPoliceInSight.HasValue
                    ? (anyPoliceInSight.Value ? "true" : "false")
                    : "null";
                string activeWaypointJson = GetActiveWaypointJson();

                string json = string.Format(
                    CultureInfo.InvariantCulture,
                    "{{\n" +
                    "  \"timestamp\": {0},\n" +
                    "  \"source_session\": \"{37}\",\n" +
                    "  \"waypoint_ready\": true,\n" +
                    "  \"waypoint_receipt\": {40},\n" +
                    "  \"waypoint\": {47},\n" +
                    "  \"letters_active\": {41},\n" +
                    "  \"collected_item_ids\": {38},\n" +
                    "  \"collection_status\": \"{39}\",\n" +
                    "  \"protagonist\": \"{1}\",\n" +
                    "  \"is_mission_active\": {2},\n" +
                    "  \"active_mission_script\": \"{3}\",\n" +
                    "  \"is_cutscene_active\": {31},\n" +
                    "  \"is_player_control_on\": {32},\n" +
                    "  \"interior_id\": {33},\n" +
                    "  \"location\": {{\n" +
                    "    \"x\": {4:F2},\n    \"y\": {5:F2},\n    \"z\": {6:F2},\n    \"heading\": {7:F1},\n    \"speed_mps\": {18:F2},\n" +
                    "    \"zone_name\": {8},\n    \"street_name\": {9},\n    \"zone_code\": {36}\n  }},\n" +
                    "  \"player_status\": {{\n    \"hp\": {10},\n    \"max_hp\": {11},\n" +
                    "    \"armor\": {12},\n    \"wanted_level\": {13},\n    \"is_dead\": {30},\n" +
                    "    \"in_combat\": {42},\n    \"is_in_cover\": {43},\n    \"is_shooting\": {44},\n" +
                    "    \"stars_flashing\": {19},\n    \"in_police_sight\": {20},\n" +
                    "    \"any_tyre_burst\": {21},\n    \"tyres_burst_count\": {22},\n    \"burst_wheel_ids\": {26},\n" +
                    "    \"engine_health\": {27},\n    \"is_vehicle_on_fire\": {28},\n    \"is_vehicle_upside_down\": {29},\n" +
                    "    \"gps_turn\": {23},\n    \"gps_dist_m\": {24},\n" +
                    "    \"money\": {14},\n    \"current_weapon\": {15},\n    \"current_weapon_detail\": {45},\n    \"weapons\": {46},\n    \"vehicle\": \"{16}\",\n" +
                    "    \"vehicle_model\": {34},\n    \"vehicle_model_hash\": {35}\n  }},\n" +
                    "  \"nearby_police\": {25},\n" +
                    "  \"active_objectives\": {17}\n}}",
                    DateTimeOffset.UtcNow.ToUnixTimeMilliseconds(), EscapeJson(protagonist),
                    isMissionActive ? "true" : "false", EscapeJson(activeMissionScript),
                    pos.X, pos.Y, pos.Z, heading, JsonText(zoneName), JsonText(streetName),
                    playerPed.Health - 100, playerPed.MaxHealth - 100, playerPed.Armor,
                    wantedLevel.HasValue ? wantedLevel.Value.ToString(CultureInfo.InvariantCulture) : "null",
                    Game.Player.Money, JsonText(SafeWeaponName(playerPed)),
                    EscapeJson(vehicleInfo), _objectiveBlipsJson, speedMps,
                    wantedLevel.HasValue ? (starsFlashing ? "true" : "false") : "null",
                    inPoliceSightJson,
                    tyresMeasured ? (anyTyreBurst ? "true" : "false") : "null",
                    tyresMeasured ? tyresBurstCount.ToString(CultureInfo.InvariantCulture) : "null",
                    _hasGpsTarget && _gpsDirection > 0 ? _gpsDirection.ToString(CultureInfo.InvariantCulture) : "null",
                    _hasGpsTarget ? _gpsDistM.ToString("F1", CultureInfo.InvariantCulture) : "null",
                    nearbyPoliceJson,
                    burstWheelIdsJson,
                    engineHealthJson,
                    isVehOnFireJson,
                    isVehUpsideDownJson,
                    isDeadJson,
                    _cutsceneActive ? "true" : "false",
                    playerControlOn ? "true" : "false",
                    interiorId,
                    JsonText(vehicleModel), vehicleModelHashJson, JsonText(SafeZoneCode(pos)), _sourceSession,
                    _collectionJson, _collectionStatus, JsonText(_waypointReceipt),
                    _lettersActive.HasValue ? (_lettersActive.Value ? "true" : "false") : "null",
                    inCombatVal.HasValue ? (inCombatVal.Value ? "true" : "false") : "null",
                    inCoverVal.HasValue ? (inCoverVal.Value ? "true" : "false") : "null",
                    isShootingVal.HasValue ? (isShootingVal.Value ? "true" : "false") : "null",
                    currentWeaponDetailJson,
                    weaponsListJson,
                    activeWaypointJson);

                if (_useFileBridge) QueueWrite(_telemetryFilePath, json);
                else QueueOutput("telemetry", () => PostTelemetry(json));
            }
            catch (Exception ex)
            {
                LogModError("WriteTelemetry", ex);
            }
        }

        private string GetActiveObjectiveBlipsJson(Vector3 playerPos)
        {
            List<string> blipEntries = new List<string>();
            foreach (Blip b in World.GetAllBlips())
            {
                if (b == null || !b.Exists() || (_evasionBlip != null && b.Handle == _evasionBlip.Handle)) continue;
                int colorId = (int)b.Color;
                bool isYellow = b.Color == BlipColor.Yellow || colorId == 5 || colorId == 66;
                bool isRed = b.Color == BlipColor.Red || colorId == 1 || colorId == 59;
                bool isBlue = b.Color == BlipColor.Blue || colorId == 3 || colorId == 38;
                bool isGreen = b.Color == BlipColor.Green || colorId == 2 || colorId == 25 || colorId == 69;
                bool isMissionTarget = b.ShowRoute || b.IsFlashing || isYellow || isRed || isBlue || isGreen;
                if (isMissionTarget && b.Type != 4)
                {
                    Vector3 bPos = b.Position;
                    float dist = World.GetDistance(playerPos, bPos);
                    string role = b.Color.ToString();
                    if (isYellow) role = "Destination_Route";
                    else if (isRed) role = "Enemy_Target";
                    else if (isBlue) role = "Ally_Target";
                    else if (isGreen) role = "Vehicle_Or_Item_Target";
                    OutputArgument screenX = new OutputArgument();
                    OutputArgument screenY = new OutputArgument();
                    bool isOnScreen = Function.Call<bool>((Hash)0x34E82F05DF2974F5,
                        bPos.X, bPos.Y, bPos.Z, screenX, screenY);
                    float sx = isOnScreen ? screenX.GetResult<float>() : -1f;
                    float sy = isOnScreen ? screenY.GetResult<float>() : -1f;
                    string entry = string.Format(CultureInfo.InvariantCulture,
                        "{{\"role\":\"{0}\",\"name\":\"{1}\",\"x\":{2:F1},\"y\":{3:F1},\"z\":{4:F1},\"distance_m\":{5:F1},\"has_gps_route\":{6},\"screen_x\":{7:F5},\"screen_y\":{8:F5},\"is_on_screen\":{9}}}",
                        role, EscapeJson(b.Name), bPos.X, bPos.Y, bPos.Z, dist, b.ShowRoute ? "true" : "false",
                        sx, sy, isOnScreen ? "true" : "false");
                    blipEntries.Add(entry);
                    if (blipEntries.Count >= 8) break;
                }
            }
            return "[" + string.Join(",", blipEntries.ToArray()) + "]";
        }

        private void ExportStaticBlips()
        {
            try
            {
                List<object> records = new List<object>();
                foreach (Blip blip in World.GetAllBlips())
                {
                    if (blip == null || !blip.Exists()) continue;
                    Vector3 p = blip.Position;
                    records.Add(new Dictionary<string, object>
                    {
                        { "name", blip.Name ?? "" }, { "sprite", (int)blip.Sprite },
                        { "x", p.X }, { "y", p.Y }, { "z", p.Z }, { "category", BlipCategory((int)blip.Sprite) }
                    });
                }
                QueueOutput(_staticPoisFilePath, () => WriteAtomic(_staticPoisFilePath, _serializer.Serialize(new Dictionary<string, object>
                {
                    { "exported_at", DateTimeOffset.UtcNow.ToUnixTimeMilliseconds() }, { "pois", records }
                })));
            }
            catch (Exception ex)
            {
                LogModError("ExportStaticBlips", ex);
            }
        }

        private static string BlipCategory(int sprite)
        {
            switch (sprite)
            {
                case 72: return "vehicle_mod_shop";
                case 110: return "weapon_shop";
                case 40: return "safehouse";
                case 61: return "hospital";
                case 73: return "clothing_shop";
                case 362: return "mask_shop";
                case 36: return "cable_car";
                default: return "engine_static_blip";
            }
        }

        private void ClearEvasionState()
        {
            _drawMarkers.Clear();
            _notification = null;
            _commandsExpireUtc = DateTime.MinValue;
            _hasGpsTarget = false;
            _gpsDirection = 0;
            _gpsDistM = 0f;
            _hudArrow = "";
            _hudBearingDeg = null;
            _hudText = "";
            if (_evasionBlip != null && _evasionBlip.Exists())
                _evasionBlip.Delete();
            _evasionBlip = null;
        }

        private void UpdateGpsRouteAndDirections()
        {
            if (!_hasGpsTarget || SafeWantedLevel().GetValueOrDefault() <= 0)
            {
                if (_evasionBlip != null && _evasionBlip.Exists())
                    _evasionBlip.Delete();
                _evasionBlip = null;
                _gpsDirection = 0;
                _gpsDistM = 0f;
                return;
            }
            if (_evasionBlip == null || !_evasionBlip.Exists())
            {
                _evasionBlip = World.CreateBlip(_gpsTarget);
                _evasionBlip.Sprite = BlipSprite.Standard;
                _evasionBlip.Color = BlipColor.Green;
                _evasionBlip.Name = "Evasion Cover";
                _evasionBlip.ShowRoute = true;
            }
            else if (_evasionBlip.Position.DistanceTo(_gpsTarget) > 3.0f)
            {
                _evasionBlip.Position = _gpsTarget;
                _evasionBlip.ShowRoute = true;
            }
            OutputArgument outDir = new OutputArgument();
            OutputArgument outUnk = new OutputArgument();
            OutputArgument outDist = new OutputArgument();
            Function.Call<int>((Hash)0xF90125F1F79ECDF8,
                _gpsTarget.X, _gpsTarget.Y, _gpsTarget.Z, false, outDir, outUnk, outDist);
            _gpsDirection = outDir.GetResult<int>();
            _gpsDistM = Math.Max(0f, outDist.GetResult<float>());
        }

        private void ReadCommandFile()
        {
            Dictionary<string, object> root = null;
            try
            {
                if (File.Exists(_commandsFilePath))
                    root = _serializer.Deserialize<Dictionary<string, object>>(File.ReadAllText(_commandsFilePath, Encoding.UTF8));
            }
            catch (Exception ex) { WriteModError("ReadCommands", ex); }
            Interlocked.Exchange(ref _commandSnapshot, root);
        }

        private void ApplyCommands(Dictionary<string, object> root)
        {
            if (root == null) return;
            try
            {
                long expires = Convert.ToInt64(root.ContainsKey("expires_at") ? root["expires_at"] : 0, CultureInfo.InvariantCulture);
                if (expires <= DateTimeOffset.UtcNow.ToUnixTimeMilliseconds())
                {
                    ClearEvasionState();
                    return;
                }
                _commandsExpireUtc = DateTimeOffset.FromUnixTimeMilliseconds(expires).UtcDateTime;
                _drawMarkers = new List<Dictionary<string, object>>();
                object markerValue;
                if (root.TryGetValue("draw_3d_markers", out markerValue))
                {
                    object[] markers = markerValue as object[];
                    if (markers != null)
                        foreach (object value in markers)
                        {
                            Dictionary<string, object> marker = value as Dictionary<string, object>;
                            if (marker != null) _drawMarkers.Add(marker);
                        }
                }
                object gpsValue;
                if (root.TryGetValue("gps_target", out gpsValue) && gpsValue is Dictionary<string, object>)
                {
                    Dictionary<string, object> gps = (Dictionary<string, object>)gpsValue;
                    _gpsTarget = new Vector3(Number(gps, "x"), Number(gps, "y"), Number(gps, "z"));
                    _hasGpsTarget = true;
                }
                else
                {
                    _hasGpsTarget = false;
                }
                UpdateGpsRouteAndDirections();

                object bannerValue;
                if (root.TryGetValue("hud_banner", out bannerValue) && bannerValue is Dictionary<string, object>)
                {
                    Dictionary<string, object> banner = (Dictionary<string, object>)bannerValue;
                    _hudArrow = banner.ContainsKey("arrow") ? (banner["arrow"] as string ?? "") : "";
                    _hudText = banner.ContainsKey("text") ? (banner["text"] as string ?? "") : "";
                    object bearing;
                    _hudBearingDeg = banner.TryGetValue("bearing_deg", out bearing) && bearing != null
                        ? (float?)Convert.ToSingle(bearing, CultureInfo.InvariantCulture) : null;
                    object[] cVals = banner.ContainsKey("color") ? banner["color"] as object[] : null;
                    if (cVals != null && cVals.Length >= 4)
                    {
                        int[] rgba = Array.ConvertAll(cVals, v => Convert.ToInt32(v, CultureInfo.InvariantCulture));
                        _hudColor = Color.FromArgb(Clamp(rgba[3]), Clamp(rgba[0]), Clamp(rgba[1]), Clamp(rgba[2]));
                    }
                }
                else
                {
                    _hudArrow = "";
                    _hudBearingDeg = null;
                    _hudText = "";
                }

                string notification = root.ContainsKey("in_game_notification") ? root["in_game_notification"] as string : null;
                if (!string.IsNullOrEmpty(notification) && notification != _notification)
                {
                    Screen.ShowSubtitle(notification, 3500);
                    _notification = notification;
                }
            }
            catch (Exception)
            {
                ClearEvasionState();
            }
        }

        private string FormatHudTurnLabel()
        {
            if (_hudArrow == "HOLD" || _hudArrow == "BAIL" || !_hasGpsTarget || _gpsDirection <= 0)
                return _hudText;
            string turn;
            switch (_gpsDirection)
            {
                case 1: turn = "<< 掉头"; break;
                case 3:
                case 4: turn = "<-- 左转"; break;
                case 5:
                case 6: turn = "右转 -->"; break;
                default: turn = "^^^ 直行"; break;
            }
            string dist = (_gpsDistM >= 5f && _gpsDistM < 999f) ? string.Format(CultureInfo.InvariantCulture, " {0:F0}m", _gpsDistM) : "";
            return string.IsNullOrEmpty(_hudText) ? (turn + dist) : (turn + dist + " | " + _hudText);
        }

        private string GetNearbyPoliceJson(Ped playerPed, out bool? anyInSight)
        {
            bool anySaw = false;
            bool anyLosFailed = false;
            List<string> entries = new List<string>();
            Vector3 playerPos = playerPed.Position;
            Ped[] peds = World.GetNearbyPeds(playerPed, 160f);
            foreach (Ped ped in peds)
            {
                if (ped == null || !ped.Exists() || !ped.IsAlive) continue;
                int pedType = Function.Call<int>(Hash.GET_PED_TYPE, ped);
                bool inPoliceVeh = Function.Call<bool>(Hash.IS_PED_IN_ANY_POLICE_VEHICLE, ped);
                if (pedType != 6 && pedType != 27 && !inPoliceVeh) continue;

                Entity tracker = ped.IsInVehicle() && ped.CurrentVehicle != null && ped.CurrentVehicle.Exists()
                    ? (Entity)ped.CurrentVehicle
                    : (Entity)ped;
                Vector3 pos = tracker.Position;
                Vector3 toPlayer = playerPos - pos;
                float dist = toPlayer.Length();
                if (dist > 170f) continue;

                string kind = "officer";
                if (ped.IsInHeli) kind = "helicopter";
                else if (ped.IsInVehicle()) kind = "cruiser";

                bool? hasLos = null;
                try
                {
                    hasLos = Function.Call<bool>(Hash.HAS_ENTITY_CLEAR_LOS_TO_ENTITY, tracker, playerPed, 17);
                    if (hasLos == true) anySaw = true;
                }
                catch (Exception)
                {
                    anyLosFailed = true;
                }
                float forwardDot = dist > 0.1f ? Vector3.Dot(tracker.ForwardVector, Vector3.Normalize(toPlayer)) : 1f;
                bool sweepRisk = (dist <= 65f && hasLos == true) || (dist <= 85f && forwardDot >= 0.45f);

                entries.Add(string.Format(
                    CultureInfo.InvariantCulture,
                    "{{\"kind\":\"{0}\",\"x\":{1:F1},\"y\":{2:F1},\"z\":{3:F1},\"dist\":{4:F1},\"in_sight\":{5},\"sweep_risk\":{6}}}",
                    kind, pos.X, pos.Y, pos.Z, dist,
                    hasLos.HasValue ? (hasLos.Value ? "true" : "false") : "null",
                    sweepRisk ? "true" : "false"));
                if (entries.Count >= 12) break;
            }
            anyInSight = anySaw ? (bool?)true : (anyLosFailed ? (bool?)null : (bool?)false);
            return "[" + string.Join(",", entries.ToArray()) + "]";
        }

        private float ResolveArrowHeadingDeg(Ped playerPed)
        {
            if (_hudBearingDeg.HasValue)
                return _hudBearingDeg.Value - 90f;
            if (_hasGpsTarget && _gpsDirection > 0)
            {
                switch (_gpsDirection)
                {
                    case 1: return 90f;    // U-turn / down
                    case 3:
                    case 4: return 180f;   // Left
                    case 5:
                    case 6: return 0f;     // Right
                    default: return -90f;  // Straight / up
                }
            }
            if (_hasGpsTarget)
            {
                Vector3 toTarget = _gpsTarget - playerPed.Position;
                float targetYaw = (float)(Math.Atan2(toTarget.X, toTarget.Y) * 180.0 / Math.PI);
                float delta = ((targetYaw + playerPed.Heading + 180f) % 360f + 360f) % 360f - 180f;
                return delta - 90f;
            }
            return -90f;
        }

        private void DrawCommands(Ped playerPed)
        {
            if (DateTime.UtcNow > _commandsExpireUtc) return;
            if (!playerPed.IsDead && SafeWantedLevel() > 0 && (!string.IsNullOrEmpty(_hudText) || _hasGpsTarget))
            {
                // Highway road-sign card on right side (larger icon + hold sign)
                float boxX = 0.870f;
                float boxY = 0.715f;
                Function.Call(Hash.DRAW_RECT, boxX, boxY, 0.225f, 0.118f, 255, 255, 255, 230);
                Function.Call(Hash.DRAW_RECT, boxX, boxY, 0.219f, 0.110f, 11, 78, 48, 235);
                Function.Call(Hash.DRAW_RECT, boxX, boxY - 0.052f, 0.219f, 0.007f, _hudColor.R, _hudColor.G, _hudColor.B, 255);

                if (_hudArrow == "HOLD")
                {
                    // Large graphical HOLD / pause road-sign icon
                    Function.Call(Hash.DRAW_RECT, 0.798f, boxY, 0.044f, 0.078f, 0, 180, 110, 235);
                    Function.Call(Hash.DRAW_RECT, 0.789f, boxY, 0.010f, 0.048f, 255, 255, 255, 255);
                    Function.Call(Hash.DRAW_RECT, 0.807f, boxY, 0.010f, 0.048f, 255, 255, 255, 255);
                }
                else if (_hudArrow == "BAIL" || _hudArrow == "CAUTION")
                {
                    // Large red warning badge for tire burst / bail out
                    Function.Call(Hash.DRAW_RECT, 0.798f, boxY, 0.044f, 0.078f, 210, 45, 45, 240);
                    Function.Call(Hash.DRAW_RECT, 0.798f, boxY - 0.010f, 0.009f, 0.036f, 255, 255, 255, 255);
                    Function.Call(Hash.DRAW_RECT, 0.798f, boxY + 0.020f, 0.009f, 0.012f, 255, 255, 255, 255);
                }
                else if (_hudArrow == "NAV" && (_hasGpsTarget || _hudBearingDeg.HasValue))
                {
                    if (!Function.Call<bool>(Hash.HAS_STREAMED_TEXTURE_DICT_LOADED, "commonmenu"))
                        Function.Call(Hash.REQUEST_STREAMED_TEXTURE_DICT, "commonmenu", true);
                    else
                    {
                        float arrowHeading = ResolveArrowHeadingDeg(playerPed);
                        Function.Call(Hash.DRAW_SPRITE, "commonmenu", "arrowright", 0.798f, boxY, 0.054f, 0.088f, arrowHeading, 255, 255, 255, 255);
                    }
                }

                string distStr = (_hasGpsTarget && !_hudBearingDeg.HasValue && _gpsDistM >= 5f && _gpsDistM < 999f)
                    ? string.Format(CultureInfo.InvariantCulture, "{0:F0}m ", _gpsDistM)
                    : "";
                string signText = string.IsNullOrEmpty(_hudText) ? distStr : (distStr + _hudText);
                new TextElement(signText, new PointF(Screen.ScaledWidth * 0.897f, Screen.Height * 0.694f),
                    0.45f, Color.White, GTA.UI.Font.ChaletLondon, Alignment.Center, true, false).ScaledDraw();
            }
            Vector3 playerPos = playerPed.Position;
            foreach (Dictionary<string, object> marker in _drawMarkers)
            {
                try
                {
                    float x = Number(marker, "x"), y = Number(marker, "y"), z = Number(marker, "z");
                    if (z == 0f) z = World.GetGroundHeight(new Vector2(x, y));
                    Vector3 target = new Vector3(x, y, z);
                    object[] colorValues = marker.ContainsKey("color") ? marker["color"] as object[] : null;
                    int[] rgba = colorValues == null ? null : Array.ConvertAll(colorValues, value => Convert.ToInt32(value, CultureInfo.InvariantCulture));
                    Color color = rgba != null && rgba.Length >= 4
                        ? Color.FromArgb(Clamp(rgba[3]), Clamp(rgba[0]), Clamp(rgba[1]), Clamp(rgba[2]))
                        : Color.FromArgb(180, 0, 255, 200);
                    World.DrawMarker(MarkerType.Cylinder, target + new Vector3(0f, 0f, 1.5f),
                        new Vector3(0f, 0f, 0f), new Vector3(0f, 0f, 0f), new Vector3(1.2f, 1.2f, 3f),
                        color, false, true, false, null, null, false);
                    object drawLine;
                    if (!marker.TryGetValue("draw_line_from_player", out drawLine) || Convert.ToBoolean(drawLine, CultureInfo.InvariantCulture))
                        Function.Call((Hash)0x6B7256074AE34680,
                            playerPos.X, playerPos.Y, playerPos.Z + 0.5f, target.X, target.Y, target.Z, color.R, color.G, color.B, color.A);
                }
                catch (Exception)
                {
                }
            }
        }

        private static float Number(Dictionary<string, object> values, string key)
        {
            return Convert.ToSingle(values[key], CultureInfo.InvariantCulture);
        }

        private static int Clamp(int value)
        {
            return Math.Max(0, Math.Min(255, value));
        }

        private static void PostTelemetry(string json)
        {
            byte[] bytes = Encoding.UTF8.GetBytes("{\"adapter_game_id\":\"gta5\",\"raw\":" +
                "{\"transport\":\"http_push\"," + json.Substring(1) + "}");
            var request = (HttpWebRequest)WebRequest.Create("http://127.0.0.1:17890/api/v1/telemetry");
            request.Method = "POST";
            request.ContentType = "application/json";
            request.Proxy = null;
            request.AllowAutoRedirect = false;
            request.Timeout = 650;
            request.ReadWriteTimeout = 650;
            request.ContentLength = bytes.Length;
            using (Stream stream = request.GetRequestStream()) stream.Write(bytes, 0, bytes.Length);
            using (var response = (HttpWebResponse)request.GetResponse())
            {
                if (response.StatusCode != HttpStatusCode.OK)
                    throw new IOException("Telemetry HTTP status " + (int)response.StatusCode);
                using (Stream stream = response.GetResponseStream()) stream.CopyTo(Stream.Null);
            }
        }

        private void QueueWrite(string path, string contents)
        {
            QueueOutput(path, () => WriteAtomic(path, contents));
        }

        private void QueueOutput(string key, Action write)
        {
            lock (_outputLock)
            {
                if (_stoppingOutput) return;
                // Keep the newest snapshot for each file if the disk falls behind.
                _pendingOutput[key] = write;
                Monitor.Pulse(_outputLock);
            }
        }

        private void FlushOutput()
        {
            while (true)
            {
                List<Action> batch;
                lock (_outputLock)
                {
                    while (_pendingOutput.Count == 0 && !_stoppingOutput) Monitor.Wait(_outputLock);
                    if (_pendingOutput.Count == 0) return;
                    batch = new List<Action>(_pendingOutput.Values);
                    _pendingOutput.Clear();
                }
                foreach (Action output in batch)
                {
                    try { output(); }
                    catch (Exception ex) { WriteModError("FlushOutput", ex); }
                }
            }
        }

        private static void WriteAtomic(string path, string contents)
        {
            string tempFile = path + ".tmp." + Guid.NewGuid().ToString("N");
            byte[] bytes = new UTF8Encoding(false).GetBytes(contents);
            try
            {
                File.WriteAllBytes(tempFile, bytes);
                for (int attempt = 0; attempt < 3; attempt++)
                {
                    try
                    {
                        if (File.Exists(path))
                        {
                            File.Replace(tempFile, path, null);
                        }
                        else
                        {
                            File.Move(tempFile, path);
                        }
                        return;
                    }
                    catch (IOException)
                    {
                        if (attempt == 2) throw;
                        Thread.Sleep(5);
                    }
                    catch (UnauthorizedAccessException)
                    {
                        if (attempt == 2) throw;
                        Thread.Sleep(5);
                    }
                }
            }
            finally
            {
                try
                {
                    if (File.Exists(tempFile)) File.Delete(tempFile);
                }
                catch (Exception)
                {
                }
            }
        }

        private string JsonText(string input)
        {
            return string.IsNullOrEmpty(input) ? "null" : "\"" + EscapeJson(input) + "\"";
        }

        private string EscapeJson(string input)
        {
            if (string.IsNullOrEmpty(input)) return "";
            return input.Replace("\\", "\\\\").Replace("\"", "\\\"").Replace("\n", " ").Replace("\r", "");
        }
    }
}

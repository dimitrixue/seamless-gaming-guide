using System.Collections;
using System.Collections.Concurrent;
using System.IO;
using System.Reflection;
using System.Text.Json;
using MelonLoader;
using UnityEngine;
using UnityEngine.SceneManagement;

[assembly: MelonInfo(typeof(YinLuRen.SR2ReadOnlyBridge), "YinLuRen SR2 Read-only Bridge", "0.5.1", "YinLuRen")]
[assembly: MelonGame("MonomiPark", "SlimeRancher2")]

namespace YinLuRen;

public sealed class SR2ReadOnlyBridge : MelonMod
{
    // File IPC is consumed by adapter.transform(), which forwards only schema v1.0
    // frames to the single shared server on 17890. No game-specific HTTP listener.
    private readonly string _snapshotPath = Environment.GetEnvironmentVariable("SR2_BRIDGE_SNAPSHOT_PATH")
        ?? Path.Combine(Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "YinLuRen", "sr2", "snapshot.json");
    private readonly BlockingCollection<string> _outbox = new(8);
    private readonly CancellationTokenSource _shutdown = new();
    private static readonly JsonSerializerOptions JsonOptions = new()
    {
        PropertyNamingPolicy = JsonNamingPolicy.CamelCase
    };
    private Thread _sender;
    private float _nextSampleAt;
    private float _nextDiagnosticAt;
    private int _droppedSnapshots;
    private float _nextPodSampleAt;
    private PodData _pods;
    private readonly PodBlueprintCache<GameObject> _blueprints = new();

    public override void OnSceneWasLoaded(int buildIndex, string sceneName)
    {
        GameInventoryReader.Reset();
        _blueprints.Clear();
        _pods = null;
        _nextPodSampleAt = 0;
    }

    public override void OnInitializeMelon()
    {
        _sender = new Thread(SendLoop) { IsBackground = true, Name = "SR2 read-only IPC sender" };
        _sender.Start();
        LoggerInstance.Msg("Read-only bridge started. Starlight is optional; no game state will be modified.");
    }

    public override void OnUpdate()
    {
        if (Time.unscaledTime < _nextSampleAt) return;
        _nextSampleAt = Time.unscaledTime + 0.5f;

        try
        {
            var scene = SceneManager.GetActiveScene();
            var errors = new List<string>();
            var inGame = StarlightReader.IsInGame();
            var player = StarlightReader.FindPlayer() ?? FindPlayerByTag();
            var position = player ? player.transform.position : (Vector3?)null;
            var yaw = player ? player.transform.eulerAngles.y : (float?)null;
            var starlightLoaded = StarlightReader.IsAvailable;
            var slots = player ? GameInventoryReader.Read(player, errors) : null;
            if (slots == null && inGame && starlightLoaded)
                slots = StarlightReader.ReadInventory(errors);
            var newbucks = inGame && starlightLoaded
                ? StarlightReader.ReadCurrency("Newbucks", errors)
                : (int?)null;
            var saveId = inGame ? StarlightReader.ReadSaveId() : null;
            if (!inGame || string.IsNullOrWhiteSpace(saveId))
            {
                _pods = null;
                _blueprints.Clear();
            }
            else if (_pods == null || _pods.SaveId != saveId || Time.unscaledTime >= _nextPodSampleAt)
            {
                if (_pods?.SaveId != saveId) _blueprints.Clear();
                _nextPodSampleAt = Time.unscaledTime + 2f;
                _pods = ReadPods(saveId, errors);
            }

            if (!starlightLoaded) errors.Add("starlight-unavailable");
            if (position == null) errors.Add("player-position-unavailable");
            if (!inGame && starlightLoaded) errors.Add("no-active-save-detected");

            var status = inGame && position.HasValue ? "in-game" : position.HasValue ? "partial" : "loading";
            var cameraYaw = status == "in-game" ? ReadCameraYaw() : null;
            var vitals = status == "in-game" ? ReadVitals() : null;
            var snapshot = new Snapshot(
                2,
                "slime-rancher-2",
                "0.5.1",
                DateTime.UtcNow.ToString("O"),
                status,
                new SceneData(scene.IsValid() ? scene.name : "unknown"),
                new PlayerData(position.HasValue
                    ? new Position(position.Value.x, position.Value.y, position.Value.z)
                    : null, yaw, cameraYaw, vitals, "unity-world", player && StarlightReader.PlayerFromStarlight
                        ? "starlight-scene-context-player"
                        : "unity-player-tag-fallback"),
                new InventoryData(slots != null, slots),
                new CurrencyData(newbucks.HasValue, newbucks),
                saveId, _pods,
                new CapabilityData(position.HasValue, slots != null, newbucks.HasValue, _pods != null,
                    cameraYaw.HasValue, vitals != null),
                errors);

            var line = JsonSerializer.Serialize(snapshot, JsonOptions);
            if (!_outbox.TryAdd(line)) Interlocked.Increment(ref _droppedSnapshots);

            if (Time.unscaledTime >= _nextDiagnosticAt)
            {
                _nextDiagnosticAt = Time.unscaledTime + 5f;
                LoggerInstance.Msg($"Probe status={status}; scene={snapshot.Scene.Name}; " +
                    $"position={(position.HasValue ? $"{position.Value.x:F1},{position.Value.y:F1},{position.Value.z:F1}" : "unknown")}; " +
                    $"inventory={(slots?.Length.ToString() ?? "unknown")}; newbucks={(newbucks?.ToString() ?? "unknown")}");
            }
        }
        catch (System.Exception exception)
        {
            LoggerInstance.Warning($"Snapshot read failed: {exception.GetType().Name}");
        }
    }

    public override void OnDeinitializeMelon()
    {
        _shutdown.Cancel();
        if (_sender is null || _sender.Join(1000))
        {
            _outbox.Dispose();
            _shutdown.Dispose();
        }
    }

    private static float? ReadCameraYaw()
    {
        try
        {
            var camera = Camera.main;
            if (!camera || !camera.isActiveAndEnabled) return null;
            var yaw = camera.transform.eulerAngles.y;
            return float.IsFinite(yaw) && yaw >= 0 && yaw <= 360 ? yaw : null;
        }
        catch { return null; }
    }

    private static VitalsData ReadVitals()
    {
        try
        {
            var state = StarlightReader.SceneContext?.PlayerState;
            if (!state) return null;
            int hp = state.GetCurrHealth(), maxHp = state.GetMaxHealth();
            int energy = state.GetCurrEnergy(), maxEnergy = state.GetMaxEnergy();
            if (maxHp <= 0 || hp < 0 || hp > maxHp) return null;
            bool valid = maxEnergy > 0 && energy >= 0 && energy <= maxEnergy;
            return new VitalsData(hp, maxHp, valid ? energy : null, valid ? maxEnergy : null);
        }
        catch { return null; }
    }

    private static GameObject FindPlayerByTag()
    {
        try { return GameObject.FindGameObjectWithTag("Player"); }
        catch { return null; }
    }

    // Read existing models only: never call InitializeTreasurePodModel/RegisterPod/Activate.
    private static readonly Func<GameObject, string> BlueprintReader = ReadBlueprint;

    private static string ReadBlueprint(GameObject obj)
    {
        var pod = obj.GetComponent<Il2Cpp.TreasurePod>();
        var blueprint = pod ? pod.Blueprint : null;
        return blueprint ? blueprint.name : null;
    }

    private PodData ReadPods(string saveId, List<string> errors)
    {
        try
        {
            var context = StarlightReader.SceneContext;
            var models = context?.GameModel?.pods;
            if (models == null || models.Count > 2048) return null;
            var rows = new List<PodSnapshot>();
            foreach (var pair in models)
            {
                var model = pair.Value;
                if (model == null || model.state == null || string.IsNullOrWhiteSpace(pair.Key)) continue;
                var state = model.state.Value;
                if (state != Il2Cpp.TreasurePod.State.OPEN && state != Il2Cpp.TreasurePod.State.LOCKED) continue;
                var obj = model.gameObj;
                var blueprintName = _blueprints.Resolve(pair.Key, obj ? obj : null, BlueprintReader);
                var position = obj ? obj.transform.position : (Vector3?)null;
                rows.Add(new PodSnapshot(pair.Key, state == Il2Cpp.TreasurePod.State.OPEN,
                    blueprintName,
                    position.HasValue ? new Position(position.Value.x, position.Value.y, position.Value.z) : null));
            }
            return new PodData(saveId, DateTime.UtcNow.ToString("O"), rows.ToArray());
        }
        catch (System.Exception exception)
        {
            errors.Add($"pods-read-failed:{exception.GetType().Name}");
            return null;
        }
    }

    private static class GameInventoryReader
    {
        private static Il2Cpp.PlayerState _cachedPlayerState;
        private static float _nextSceneSearchAt;

        public static void Reset() { _cachedPlayerState = null; _nextSceneSearchAt = 0; }

        public static SlotSnapshot[] Read(GameObject player, List<string> errors)
        {
            try
            {
                var playerState = FindPlayerState(player);
                if (playerState == null)
                {
                    errors.Add("inventory-player-state-not-found-in-scene");
                    return null;
                }
                var ammo = playerState.Ammo;
                if (ammo == null)
                {
                    errors.Add("inventory-ammo-manager-unavailable");
                    return null;
                }
                var slots = ammo.Slots;
                if (slots == null)
                {
                    errors.Add("inventory-slots-unavailable");
                    return null;
                }

                var result = new List<SlotSnapshot>();
                for (var index = 0; index < slots.Length; index++)
                {
                    var slot = slots[index];
                    if (slot == null || !slot.IsUnlocked) continue;
                    var identifiable = slot.Id;
                    var itemId = identifiable == null ? null : identifiable.ReferenceId;
                    result.Add(new SlotSnapshot(index, itemId, Math.Max(0, slot.Count), Math.Max(0, slot.MaxCount)));
                }
                return result.ToArray();
            }
            catch (System.Exception exception)
            {
                errors.Add($"inventory-read-failed:{exception.GetType().Name}:{exception.Message}");
                return null;
            }
        }

        private static Il2Cpp.PlayerState FindPlayerState(GameObject player)
        {
            if (_cachedPlayerState) return _cachedPlayerState;

            _cachedPlayerState = player.GetComponent<Il2Cpp.PlayerState>()
                ?? player.GetComponentInParent<Il2Cpp.PlayerState>()
                ?? player.GetComponentInChildren<Il2Cpp.PlayerState>(true);
            if (_cachedPlayerState) return _cachedPlayerState;
            if (Time.unscaledTime < _nextSceneSearchAt) return null;

            _nextSceneSearchAt = Time.unscaledTime + 2f;
            var candidates = UnityEngine.Object.FindObjectsOfType<Il2Cpp.PlayerState>();
            Il2Cpp.PlayerState firstCandidate = null;
            for (var index = 0; index < candidates.Length; index++)
            {
                var candidate = candidates[index];
                if (!candidate) continue;
                firstCandidate ??= candidate;
                var ammo = candidate.Ammo;
                if (ammo != null && ammo.Slots != null)
                {
                    _cachedPlayerState = candidate;
                    return _cachedPlayerState;
                }
            }

            _cachedPlayerState = firstCandidate;
            return _cachedPlayerState;
        }
    }

    private static class StarlightReader
    {
        private static Assembly _assembly;
        private static float _nextLookupAt;
        private static readonly Dictionary<string, Type> Types = new();
        private static readonly Dictionary<(Type, string, bool), MemberInfo> Members = new();
        private static readonly MethodCache Methods = new();
        private static Assembly StarlightAssembly
        {
            get
            {
                if (_assembly != null || Time.unscaledTime < _nextLookupAt) return _assembly;
                _nextLookupAt = Time.unscaledTime + 5f;
                _assembly = AppDomain.CurrentDomain.GetAssemblies().FirstOrDefault(a => a.GetName().Name == "Starlight");
                return _assembly;
            }
        }
        private static Type ResolveType(string name)
        {
            if (Types.TryGetValue(name, out var cached)) return cached;
            var found = StarlightAssembly?.GetType(name);
            if (found != null) Types[name] = found;
            return found;
        }
        private static Type ContextType => ResolveType("Starlight.ContextShortcuts");
        private static Type InventoryType => ResolveType("Starlight.Utils.InventoryEUtil");
        private static Type CurrencyType => ResolveType("Starlight.Utils.CurrencyEUtil");
        private static MethodInfo FindMethod(Type type, string name, Type[] parameters = null)
            => Methods.Find(type, name, parameters);

        public static bool IsAvailable => ContextType != null && InventoryType != null && CurrencyType != null;
        public static bool PlayerFromStarlight { get; private set; }
        public static Il2Cpp.SceneContext SceneContext => ReadStatic(ContextType, "sceneContext") as Il2Cpp.SceneContext;

        public static string ReadSaveId()
        {
            try
            {
                var context = ReadStatic(ContextType, "gameContext") as Il2Cpp.GameContext;
                return context?.AutoSaveDirector?.CurrentSaveGameName();
            }
            catch { return null; }
        }

        public static bool IsInGame()
        {
            try { return ReadStatic(ContextType, "inGame") is true; }
            catch { return false; }
        }

        public static GameObject FindPlayer()
        {
            PlayerFromStarlight = false;
            try
            {
                var context = ReadStatic(ContextType, "sceneContext");
                var player = ReadMember(context, "player");
                var gameObject = player switch
                {
                    GameObject obj => obj,
                    Component component => component.gameObject,
                    _ => ReadMember(player, "gameObject") as GameObject,
                };
                PlayerFromStarlight = gameObject;
                return gameObject;
            }
            catch { return null; }
        }

        public static SlotSnapshot[] ReadInventory(List<string> errors)
        {
            try
            {
                var getSlots = FindMethod(InventoryType, "GetUnlockedSlots");
                var getInfo = FindMethod(InventoryType, "GetStarlightSlotInfo");
                var getCount = FindMethod(InventoryType, "GetSlotItemCount");
                var getCapacity = FindMethod(InventoryType, "GetSlotMaxItemCount");
                if (getSlots == null || getInfo == null || getCount == null || getCapacity == null)
                    throw new MissingMethodException("Starlight inventory read API was not found.");

                var result = new List<SlotSnapshot>();
                if (getSlots.Invoke(null, null) is not IEnumerable indices)
                    throw new InvalidOperationException("Starlight returned no inventory slot list.");

                foreach (var value in indices)
                {
                    if (value == null) continue;
                    var index = Convert.ToInt32(value);
                    var info = getInfo.Invoke(null, new object[] { index });
                    var identifiable = ReadMember(info, "IdentifiableType");
                    var itemId = ReadMember(identifiable, "ReferenceId") as string;
                    var count = Convert.ToInt32(getCount.Invoke(null, new object[] { index }));
                    var capacity = Convert.ToInt32(getCapacity.Invoke(null, new object[] { index }));
                    result.Add(new SlotSnapshot(index, itemId, count, capacity));
                }
                return result.ToArray();
            }
            catch (System.Exception exception)
            {
                errors.Add($"inventory-read-failed:{exception.GetType().Name}");
                return null;
            }
        }

        public static int? ReadCurrency(string currencyId, List<string> errors)
        {
            try
            {
                var method = FindMethod(CurrencyType, "GetCurrency", new[] { typeof(string) });
                if (method == null) throw new MissingMethodException("Starlight currency read API was not found.");
                var value = Convert.ToInt32(method.Invoke(null, new object[] { currencyId }));
                return value >= 0 ? value : null;
            }
            catch (System.Exception exception)
            {
                var cause = exception is TargetInvocationException { InnerException: not null } invocation
                    ? invocation.InnerException
                    : exception;
                var detail = cause.Message.Length > 160 ? cause.Message[..160] : cause.Message;
                errors.Add($"currency-read-failed:{cause.GetType().Name}:{detail}");
                return ReadNativeCurrency(currencyId, errors);
            }
        }

        private static int? ReadNativeCurrency(string currencyId, List<string> errors)
        {
            string stage = "game-context";
            try
            {
                var gameContext = ReadStatic(ContextType, "gameContext");
                if (gameContext == null) throw new InvalidOperationException("null");

                stage = "lookup-director";
                var lookupDirector = ReadMember(gameContext, "LookupDirector");
                if (lookupDirector == null) throw new InvalidOperationException("null");

                stage = "currency-list";
                var currencyList = ReadMember(lookupDirector, "CurrencyList");
                if (currencyList == null) throw new InvalidOperationException("null");

                stage = "currency-definition";
                var referenceId = $"CurrencyDefinition.{currencyId}";
                var findCurrency = FindMethod(currencyList.GetType(), "FindCurrencyByReferenceId", new[] { typeof(string) });
                if (findCurrency == null) throw new MissingMethodException("FindCurrencyByReferenceId(string)");
                var definition = findCurrency.Invoke(currencyList, new object[] { referenceId });
                if (definition == null)
                {
                    stage = "currency-list-enumeration";
                    var currencies = ReadMember(currencyList, "Currencies") as IEnumerable;
                    var referenceIds = new List<string>();
                    if (currencies != null)
                    {
                        foreach (var candidate in currencies)
                        {
                            var candidateId = ReadMember(candidate, "ReferenceId") as string;
                            if (string.IsNullOrWhiteSpace(candidateId)) continue;
                            if (referenceIds.Count < 12) referenceIds.Add(candidateId);
                            if (string.Equals(candidateId, currencyId, StringComparison.OrdinalIgnoreCase) ||
                                candidateId.EndsWith($".{currencyId}", StringComparison.OrdinalIgnoreCase) ||
                                (string.Equals(currencyId, "Newbucks", StringComparison.OrdinalIgnoreCase) &&
                                    string.Equals(candidateId, "CurrencyDefinition.newbuck", StringComparison.OrdinalIgnoreCase)))
                            {
                                definition = candidate;
                                break;
                            }
                        }
                    }
                    if (definition == null)
                        throw new InvalidOperationException(referenceIds.Count == 0
                            ? "not-found; currency list was empty or not enumerable"
                            : $"not-found; available={string.Join(",", referenceIds)}");
                }

                stage = "scene-context-player-state";
                var sceneContext = ReadStatic(ContextType, "sceneContext");
                var playerState = ReadMember(sceneContext, "PlayerState");
                if (playerState == null) throw new InvalidOperationException("null");

                stage = "player-currency-model";
                if (playerState is not Il2Cpp.PlayerState typedPlayerState)
                    throw new InvalidCastException("sceneContext.PlayerState is not Il2Cpp.PlayerState");
                if (definition is not Il2CppInterop.Runtime.InteropTypes.Il2CppObjectBase currencyObject)
                    throw new InvalidCastException("Newbucks definition is not an IL2CPP object");
                var currency = currencyObject.Cast<Il2CppMonomiPark.SlimeRancher.Economy.ICurrency>();
                var amount = typedPlayerState.GetCurrency(currency);
                return amount >= 0 ? amount : null;
            }
            catch (System.Exception exception)
            {
                var cause = exception is TargetInvocationException { InnerException: not null } invocation
                    ? invocation.InnerException
                    : exception;
                var detail = cause.Message.Length > 100 ? cause.Message[..100] : cause.Message;
                errors.Add($"currency-native-read-failed:{stage}:{cause.GetType().Name}:{detail}");
                return null;
            }
        }

        private static object ReadStatic(Type type, string name) => ReadCached(type, null, name, true);

        private static object ReadCached(Type type, object target, string name, bool isStatic)
        {
            if (type == null) return null;
            var key = (type, name.ToLowerInvariant(), isStatic);
            if (!Members.TryGetValue(key, out var member))
            {
                var flags = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.IgnoreCase
                    | (isStatic ? BindingFlags.Static : BindingFlags.Instance);
                member = (MemberInfo)type.GetProperty(name, flags) ?? type.GetField(name, flags);
                Members[key] = member;
            }
            return member is PropertyInfo property ? property.GetValue(target) : (member as FieldInfo)?.GetValue(target);
        }

        private static object ReadMember(object target, string name)
        {
            if (target == null) return null;
            return ReadCached(target.GetType(), target, name, false);
        }
    }

    private void SendLoop()
    {
        var lastPipeWarningUtc = DateTime.MinValue;
        while (!_shutdown.IsCancellationRequested)
        {
            try
            {
                var line = _outbox.Take(_shutdown.Token);
                while (_outbox.TryTake(out var newer)) line = newer;
                SnapshotFiles.EnsureDirectory(_snapshotPath);
                var temporary = _snapshotPath + ".tmp";
                File.WriteAllText(temporary, line, new System.Text.UTF8Encoding(false));
                SnapshotFiles.Replace(temporary, _snapshotPath, _shutdown.Token);
            }
            catch (OperationCanceledException) when (_shutdown.IsCancellationRequested) { break; }
            catch (System.Exception exception) when (exception is IOException or UnauthorizedAccessException)
            {
                if (DateTime.UtcNow - lastPipeWarningUtc > TimeSpan.FromSeconds(10))
                {
                    LoggerInstance.Warning($"Local IPC send failed; will retry: {exception.GetType().Name}");
                    lastPipeWarningUtc = DateTime.UtcNow;
                }
            }
            catch (ObjectDisposedException) { return; }
        }
        var dropped = Interlocked.Exchange(ref _droppedSnapshots, 0);
        if (dropped > 0) LoggerInstance.Warning($"Dropped {dropped} snapshots while the local bridge was unavailable.");
    }

    private sealed class Snapshot
    {
        public Snapshot(int protocolVersion, string gameId, string modVersion, string capturedAtUtc,
            string status, SceneData scene, PlayerData player, InventoryData inventory,
            CurrencyData currencies, string saveId, PodData treasurePods, CapabilityData capabilities, List<string> errors)
        {
            ProtocolVersion = protocolVersion; GameId = gameId; ModVersion = modVersion;
            CapturedAtUtc = capturedAtUtc; Status = status; Scene = scene; Player = player;
            Inventory = inventory; Currencies = currencies; Capabilities = capabilities; Errors = errors;
            SaveId = saveId; TreasurePods = treasurePods;
        }
        public int ProtocolVersion { get; }
        public string GameId { get; }
        public string ModVersion { get; }
        public string CapturedAtUtc { get; }
        public string Status { get; }
        public SceneData Scene { get; }
        public PlayerData Player { get; }
        public InventoryData Inventory { get; }
        public CurrencyData Currencies { get; }
        public string SaveId { get; }
        public PodData TreasurePods { get; }
        public CapabilityData Capabilities { get; }
        public List<string> Errors { get; }
    }

    private sealed class SceneData
    {
        public SceneData(string name) => Name = name;
        public string Name { get; }
    }

    private sealed class VitalsData
    {
        public VitalsData(int health, int maxHealth, int? energy, int? maxEnergy)
        { Health = health; MaxHealth = maxHealth; Energy = energy; MaxEnergy = maxEnergy; }
        public int Health { get; }
        public int MaxHealth { get; }
        public int? Energy { get; }
        public int? MaxEnergy { get; }
    }

    private sealed class PlayerData
    {
        public PlayerData(Position position, float? yaw, float? cameraYaw, VitalsData vitals, string positionSpace, string source)
        { Position = position; Yaw = yaw; CameraYaw = cameraYaw; Vitals = vitals; PositionSpace = positionSpace; Source = source; }
        public Position Position { get; }
        public float? Yaw { get; }
        public float? CameraYaw { get; }
        public VitalsData Vitals { get; }
        public string PositionSpace { get; }
        public string Source { get; }
    }

    private sealed class Position
    {
        public Position(float x, float y, float z) { X = x; Y = y; Z = z; }
        public float X { get; }
        public float Y { get; }
        public float Z { get; }
    }

    private sealed class InventoryData
    {
        public InventoryData(bool available, SlotSnapshot[] slots) { Available = available; Slots = slots; }
        public bool Available { get; }
        public SlotSnapshot[] Slots { get; }
    }

    private sealed class SlotSnapshot
    {
        public SlotSnapshot(int index, string itemId, int count, int capacity)
        { Index = index; ItemId = itemId; Count = count; Capacity = capacity; }
        public int Index { get; }
        public string ItemId { get; }
        public int Count { get; }
        public int Capacity { get; }
    }

    private sealed class CurrencyData
    {
        public CurrencyData(bool available, int? newbucks) { Available = available; Newbucks = newbucks; }
        public bool Available { get; }
        public int? Newbucks { get; }
    }

    private sealed class CapabilityData
    {
        public CapabilityData(bool position, bool inventory, bool currency, bool treasurePods, bool camera, bool vitals)
        { Position = position; Inventory = inventory; Currency = currency; TreasurePods = treasurePods; Camera = camera; Vitals = vitals; }
        public bool Position { get; }
        public bool Inventory { get; }
        public bool Currency { get; }
        public bool TreasurePods { get; }
        public bool Camera { get; }
        public bool Vitals { get; }
    }

    private sealed class PodData
    {
        public PodData(string saveId, string capturedAtUtc, PodSnapshot[] items)
        { SaveId = saveId; CapturedAtUtc = capturedAtUtc; Items = items; }
        public string SaveId { get; }
        public string CapturedAtUtc { get; }
        public PodSnapshot[] Items { get; }
    }
    private sealed class PodSnapshot
    {
        public PodSnapshot(string gameId, bool opened, string blueprintName, Position position)
        { GameId = gameId; Opened = opened; BlueprintName = blueprintName; Position = position; }
        public string GameId { get; }
        public bool Opened { get; }
        public string BlueprintName { get; }
        public Position Position { get; }
    }
}

using System.Reflection;

namespace YinLuRen;

// All caches are used exclusively on the game thread.
internal sealed class MethodCache
{
    private readonly Dictionary<(Type, string, string), MethodInfo> _methods = new();

    public MethodInfo Find(Type type, string name, Type[] parameters = null)
    {
        if (type == null) return null;
        // Distinguish unconstrained lookup from the parameterless overload.
        var signature = parameters == null ? "*" : string.Join("|", parameters.Select(t => t.AssemblyQualifiedName));
        var key = (type, name, signature);
        if (_methods.TryGetValue(key, out var method)) return method;
        const BindingFlags flags = BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance | BindingFlags.Static;
        method = parameters == null ? type.GetMethod(name, flags) : type.GetMethod(name, flags, null, parameters, null);
        _methods[key] = method;
        return method;
    }
}

internal sealed class PodBlueprintCache<T> where T : class
{
    private readonly Dictionary<string, (T Object, string Name)> _entries = new();

    public string Resolve(string id, T obj, Func<T, string> read)
    {
        if (obj == null)
        {
            _entries.Remove(id);
            return null;
        }
        if (_entries.TryGetValue(id, out var previous) && EqualityComparer<T>.Default.Equals(previous.Object, obj))
            return previous.Name;
        var name = read(obj);
        _entries[id] = (obj, name);
        return name;
    }

    public void Clear() => _entries.Clear();
}

internal static class SnapshotFiles
{
    public static void EnsureDirectory(string path)
    {
        var dir = Path.GetDirectoryName(path);
        if (!string.IsNullOrEmpty(dir)) Directory.CreateDirectory(dir);
    }

    public static void Replace(string temporary, string path, CancellationToken token)
        => Retry(() => File.Move(temporary, path, overwrite: true), token);

    internal static void Retry(Action move, CancellationToken token)
    {
        for (int attempt = 0; ; attempt++)
        {
            token.ThrowIfCancellationRequested();
            try
            {
                move();
                return;
            }
            catch (Exception ex) when (attempt < 2 && (ex is IOException or UnauthorizedAccessException))
            {
                token.WaitHandle.WaitOne(15);
            }
        }
    }
}

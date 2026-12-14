// Dependency-free unit checks on the production helpers, without loading Unity.
using YinLuRen;

static void Assert(bool passed, string message)
{
    if (!passed) throw new InvalidOperationException(message);
}

var methods = new MethodCache();
var number = methods.Find(typeof(Example), "Overload", new[] { typeof(int) });
var text = methods.Find(typeof(Example), "Overload", new[] { typeof(string) });
Assert(number.GetParameters()[0].ParameterType == typeof(int), "int overload");
Assert(text.GetParameters()[0].ParameterType == typeof(string), "string overload");
Assert(methods.Find(typeof(Example), "Overload", Type.EmptyTypes) == null, "missing overload");
Assert(methods.Find(typeof(Example), "Overload", new[] { typeof(int) }) == number, "repeat lookup");

var pods = new PodBlueprintCache<object>();
var first = new object();
int reads = 0;
string Read(object _) => (++reads).ToString();
Assert(pods.Resolve("id", first, Read) == "1", "initial read");
Assert(pods.Resolve("id", first, Read) == "1", "same object must hit cache");
Assert(pods.Resolve("id", new object(), Read) == "2", "replacement must refresh");
Assert(pods.Resolve("id", null, Read) == null, "unloaded object");
Assert(pods.Resolve("id", first, Read) == "3", "reloaded object");
pods.Clear();
Assert(pods.Resolve("id", first, Read) == "4", "scene reset");

SnapshotFiles.EnsureDirectory("snapshot.json");
var attempts = 0;
SnapshotFiles.Retry(() =>
{
    attempts++;
    if (attempts == 1) throw new IOException();
    if (attempts == 2) throw new UnauthorizedAccessException();
}, CancellationToken.None);
Assert(attempts == 3, "transient failures should recover");
attempts = 0;
try
{
    SnapshotFiles.Retry(() => { attempts++; throw new IOException(); }, CancellationToken.None);
    throw new InvalidOperationException("last error swallowed");
}
catch (IOException) { Assert(attempts == 3, "retry limit"); }
try
{
    SnapshotFiles.Retry(() => attempts++, new CancellationToken(true));
    throw new InvalidOperationException("cancellation ignored");
}
catch (OperationCanceledException) { Assert(attempts == 3, "no write after cancellation"); }
Console.WriteLine("Bridge helper checks passed: overloads, pod identity, directory, retries, cancellation.");

class Example
{
    public void Overload(int _) { }
    public void Overload(string _) { }
}

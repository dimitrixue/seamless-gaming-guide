# GTA V Story Mode plugin

The App owns the Python runtime, knowledge, routes, speech models and this plugin kit at `plugins/gta5/`. Install only `GTAVTelemetryServer.dll` in the game's `scripts` folder. Do not put the matching `.cs` beside it; SHVDN would load both.

Game root prerequisites, installed separately for the matching game release:

- ScriptHookV.dll
- ASI loader: dinput8.dll or xinput1_4.dll
- SHVDN bootstrap: ScriptHookVDotNet.asi or ScriptHookVDotNet-Loader.asi
- ScriptHookVDotNet3.dll and any accompanying dependencies from that release

Build on Windows with .NET Framework 4's C# compiler:

```powershell
.\build_gtav_mod.ps1 -Shvdn3Reference 'C:\chosen-sdk\ScriptHookVDotNet3.dll'
```

Pass `-Compiler` or `-OutputDirectory` when needed. `bin/build-manifest.json` records source, reference and artifact SHA-256 and reference assembly version. Never substitute an old telemetry binary for a matching SHVDN3 reference. A source-only kit requires this build before game deployment.

Optional explicit deployment, after closing GTA:

```powershell
.\build_gtav_mod.ps1 -Shvdn3Reference 'C:\chosen-sdk\ScriptHookVDotNet3.dll' -Deploy -GameDirectory 'C:\chosen-game'
```

Deployment validates prerequisites and the reference hash, then backs up the existing DLL/source under `yinluren-plugin-backups/` outside `scripts` to avoid double-loading. To restore, pass `-RollbackBackup` with that exact backup folder and the same `-GameDirectory`; rollback runs without compiling or requiring an SDK. It validates both directories and requires exactly one recoverable DLL or source before moving current files. An empty, missing or dual-file backup is rejected (select a reviewed single artifact to avoid double-loading). A failed restore automatically moves the original files back. No other game files are changed. Keep GTA closed during deployment/rollback. Start the App before GTA; check its diagnostics, SHVDN load log, matching source session, current map target and `sent:<token>` receipt before relying on the purple route. Until confirmation, follow the App arrow. No online play is supported.

Desktop packaging includes only this source, build script, deployment guide and, when checksum-verified, `bin/GTAVTelemetryServer.dll` plus its build manifest. Unknown source-tree DLLs are excluded; repackaging removes obsolete plugin DLLs/manifests from the output plugin subtree while preserving personal settings and `.env`.

# Windows Installer

Run the release build from PowerShell:

```powershell
.\build_windows.ps1 -BuildRoot D:\TranslitoBuild
```

The script creates an isolated CPU-only build environment, runs PyInstaller, checks the frozen EXE's dependencies and a native CPU tensor calculation, packages the portable app, and wraps the result with Inno Setup. A failed probe stops packaging; `runtime-check.json` accompanies successful builds. To rebuild without reinstalling dependencies:

```powershell
.\build_windows.ps1 -SkipDependencies -BuildRoot D:\TranslitoBuild
```

Outputs:

- Portable ZIP: `output\2.0.11\TranslitoPortable-2.0.11.zip`
- Installer: `output\2.0.11\TranslitoSetup-2.0.11.exe`

Pass `-BuildRoot <path>` to keep the virtual environment, PyInstaller files, and `output/` on another drive. Use a short path such as `D:\TranslitoBuild`; deeply nested Windows paths can exceed Inno Setup's file path limit.

Each unpacked build is staged in a new `.p\<build-id>` folder under the short
build root. Compact staging avoids Inno's path limit with nested dependency licenses.
Existing release ZIP/EXE files are preserved: choose another `-OutputDirectory`
for a rebuild if the same filenames already exist. `installer/VERSION`, Inno
and EXE metadata must agree before packaging starts.

Settings are saved to `%LOCALAPPDATA%\Translito\config.ini`, independently of the installation folder or launch directory. On first save, existing settings beside the executable or in the legacy working folder are preserved. User settings take precedence on subsequent launches.

On upgrade, the previous `_internal` runtime is moved intact to a unique
`runtime-history/<timestamp>` folder inside the selected installation directory.
Fresh files then populate `_internal`. This prevents old dependency metadata
from taking precedence over the new versions. No old runtime is deleted;
settings/transcripts stay outside this operation. The installer checks absolute
source/backup paths and refuses linked runtime/history directories before moving.
Close Translito before upgrading; an interrupted install retains its runtime
backup and restores it when no replacement directory was created.

Before moving the previous runtime, the installer requires enough free space for
the entire measured new app plus 256 MiB. It does not count the retained runtime
as space that an overwrite will recover. If space is insufficient, installation
stops before archiving any runtime. Compile through `build_windows.ps1` so this
requirement reflects the actual packaged files.

To verify an installed or portable build without opening the GUI or downloading
models, run `Translito.exe --check-runtime D:\new-report.json` and wait for exit.
The absolute report path must not already exist. Exit 0 means the dependency
probe passed; 1 means a dependency failed, and 2 means the report arguments or
file could not be used. The JSON includes each import result.

Models are not bundled. Basic models for the current languages prepare automatically; cloud translation prepares local translation as a lower priority backup. Settings > Models provides optional models and Pause/Resume/Cancel controls. Sessions and preloading use verified local files. On Windows, downloads validate HTTPS certificates against the Windows certificate store.

The quality branch bundles the official unchanged VB-CABLE Pack45 ZIP. Its
optional installer task starts unchecked, requires explicit consent and verifies
the archive and setup hashes before an elevated vendor child runs. Translito's
installer stays unprivileged. See [setup/licensing](../docs/quality/VIRTUAL_MIC.md).

Listen's optional App audio source uses a bundled x64 in-memory WASAPI bridge,
with no driver or original-audio file. Its source is `native_windows/process_loopback.cpp`.
To rebuild it with Visual Studio C++ tools and a recent Windows SDK, run
`./build_process_loopback.ps1 -BuildRoot D:\TranslitoNativeBuild`.
This updates its binary/source SHA-256 manifest; run the process-audio tests before
packaging. The normal build collects the pinned DLL and notices under
`engines/data/windows`. The API needs Windows build 20348 or later.

Unsigned installers can trigger SmartScreen. Users can choose "More info" and "Run anyway", or the installer can be signed later with a code-signing certificate.

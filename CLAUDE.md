# OpenStacks - guide for agents

OpenStacks runs BlueStacks 5 Android images (Android 7, 9, 11, 13) on QEMU, on Windows (WHPX)
and Linux (KVM). BlueStacks' paravirtual devices are reimplemented as QEMU devices, graphics go
through Google's gfxstream (or BlueStacks' own renderer DLL, per instance), and a PySide6
front-end replaces the BlueStacks app. Images are downloaded from BlueStacks' CDN and patched
locally. The repo is `lasatre/OpenStacks` on GitHub; this folder (`dev/`) is the whole repo.

Read in this order when you pick up work: this file, `BACKLOG.md` (open work),
`TESTSTORUN.md` (what still needs a run on a real host) and `GAPS.md` (known limitations that are
not planned), then the relevant section of `NOTES.md` (the engineering log, numbered sections) and `docs/re/` (protocol
specs). `README.md` is user-facing.

## Layout

| Path | What |
|---|---|
| `qemu/hw/misc/` | The QEMU devices. `bst_vmsg.c` (host calls, props, input/touch frames), `bst_pgaipc.c` (HST transport for GL clients), `gr_render.c` (render bridge: gfxstream or BlueStacks' `libOpenglRender.dll`; `gr_display_x11.c.inc` for Linux), `bst_audio.c`, `hvmem.c`, `vmmdev.c` (VirtualBox VMMDev: guest props, shared folders in `vmmdev_shfl*.c.inc`). The only canonical device source. |
| `qemu/apply_to_tree.py` | Copies the devices into a QEMU 11.1 tree and applies text patches to QEMU itself (each marked `bst-patch: ...`). `qemu/build.cmd` / `build.sh` fetch QEMU into `deps/` and build. |
| `qemu/tests/` | Standalone tests: `shfl_host_test.c` (shared-folder host layer, run by selftest when gcc exists), `shfl_probe.c` (static guest tool sending raw HGCM requests through `/dev/vboxguest`). |
| `renderer/` | `ost_renderer.dll/.so`: gfxstream host renderer. Upstream is pinned in `build_gfxstream.cmd/.sh`; our changes are `renderer/gfxstream-patches/*.patch`, applied in order to `deps/gfxstream`. |
| `frontend/openstacks/` | The app. `manager.py` (instance list), `player.py` (player window, one tab per instance), `qemu_engine.py` (argv + process lifecycle), `config.py` (instances.conf), `images.py` (download, patch, re-patch), `adb.py`, `transfer.py` (Import/Export through the shared folder, adb fallback), `native.py` / `display.py` (screen), `controls/` (game controls: BlueStacks keymap files, `engine.py` touch output, `runtime.py` control types such as Pan/DPad), `selftest.py`. |
| `patches/` | Image patches run after download (`patches/README.md`): debloat + Lawnchair, wallpaper, Magisk, GL read-back rule, HPP app hotfix. Images re-patch themselves when these files change. |
| `packaging/` | PyInstaller spec, `assemble.py` (release folder/ZIP), `build_linux.sh` (AppImage), `set_version.py`. |
| `tools/` | Dev scripts: `prepare_assets.py`, `mon.py` (QEMU monitor), `shot.py`, `grade.py`, `re/`. |
| `docs/re/` | Reverse-engineering specs (HST/HPP transport, hotfix HPP, controls `kmm_controls.md`, rotation, image download, notifications). |
| `.github/workflows/build.yml` | One workflow, Windows + Linux jobs. Tags `v*` also create a draft release. |

Gitignored and local only: `build/`, `build-linux/`, `deps/` (QEMU, gfxstream sources and build
trees), `assets/`, `instances/`, `work/`, `release/`. Never commit BlueStacks binaries; the
images are fetched from BlueStacks' servers at run time.

The parent folder (`F:\Projects\BluestacksReversing`) holds years of older experiments
(`grbridge/`, `qemu_bst/`, `FINDINGS.md`, ...). It's history and often wrong; `NOTES.md` §1
lists the corrections. Don't build on it without checking.

## Build and run (Windows dev box)

- QEMU: `qemu\build.cmd` (MSYS2 ucrt64). It taskkills running QEMU first; set
  `OST_NO_KILL=1` when instances must keep running. Output in `build/`.
- Renderer: `renderer\build_gfxstream.cmd` (VS 2022 + ClangCL). Incremental builds take about a
  minute and copy `ost_renderer.dll` into `build/`.
- App from source: `python frontend\run_player.py` (data in `frontend/instances.conf`, logs in
  `frontend/logs/`). `python -m openstacks.selftest` (from `frontend/`) runs headless checks;
  `run_player.py --smoke` is what CI runs against the packaged app.
- Linux: the `.sh` equivalents; `packaging/build_linux.sh` does everything + the AppImage.
  The `OpenStacksDev` WSL distro has gcc/clang/gdb (useful for static Linux tools for the
  guest too). Don't modify the `Debian` distro or the global `.wslconfig`, and avoid
  `wsl --shutdown`.

Per-instance logs: `logs/<name>.qemu.log` (devices, renderer, `bstvmsg`/`gr_render` lines),
`<name>.serial.log` (guest kernel), `<name>.activity.log`, `<name>.bst.props`. Each instance has an
adb port (5555+) and a QEMU monitor port (`monitor_port`, e.g. 4446); `quit` on the monitor stops
it (the guest ignores `system_powerdown`). Run `adb shell sync` first, or the guest's last
seconds of writes are lost; the app's Shut down does both (NOTES 10af.1).

The dev box's source instances (`frontend/instances.conf`): Pie64 5555, Android11 (Rvc64) 5556,
Android13 (Tiramisu64) 5557, Android7 (Nougat64) 5558. The maintainer also keeps an extracted
release build elsewhere for release-like testing; packaged builds can fail where source runs
work (e.g. a DLL dropped by `packaging/openstacks.spec`), so check those too.

## Debugging recipes that worked

- Guest shell: `adb -s 127.0.0.1:<port> shell su -c '...'`. In Git Bash set
  `MSYS_NO_PATHCONV=1` or `/system/...` paths get rewritten.
- Graphics hang (app stuck, black screen): find threads in D state in `bstpgaipc_wait_host`
  (`/proc/<pid>/task/*/wchan`); the host never answered. Check the qemu log for
  `gles2: ... BlueStacks opcode` lines. BlueStacks' guest GLES protocol diverges from gfxstream
  at opcode 2477+ (NOTES 10z; patches 0010/0011).
- Map BlueStacks' guest encoder opcodes: pull `/vendor/lib64/libGLESv2_enc.so`, disassemble
  with `C:\msys64\ucrt64\bin\objdump`, search `movl $0x<opcode>,(%rax)`; the `*_enc` name string
  sits next to it. Stream vtable: +0x50 alloc, +0x60 readback, +0x70 flush.
- Native crashes with no tombstone (houdini/ARM apps): `echo 1 >
  /proc/sys/kernel/print-fatal-signals` then `dmesg` gives the fatal RIP; snapshot
  `/proc/<pid>/maps` in a loop to map it. For non-fatal first faults, a small static ptrace
  tool (built in WSL with `gcc -static`) works; the guest's `gdbserver64` ignores `--attach`.
  `strace` is in the guest image.
- houdini: Android 11 = 11.0.1, Android 13 = 13.0.1 (obfuscated). Stop-the-world and thread
  bookkeeping notes are in BACKLOG/issue #14.
- Windows UI checks of the packaged app: PowerShell UI Automation (enumerate `TabItem`s etc.).
- Ghidra (via REA) rejects these ELF files; use objdump. For HD-Player.exe REA/Ghidra works.

## Working rules

- **Commits:** end messages with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`
  (or your model). PR bodies and GitHub comments end with
  `🤖 Generated with [Claude Code](https://claude.com/claude-code)`.
- **CI is slow; batch it.** Land several branches together: merge locally, mark intermediate
  merges `[skip ci]`, push master once. Open the PR for the record, then cancel its redundant
  PR run if master is being pushed anyway.
- **Releases:** bump `__version__` in `frontend/openstacks/__init__.py`, push master, wait for
  the master build, then push tag `vX.Y.Z`. The tag build creates a draft release; replace
  the generated notes with hand-written ones (style of v0.4.0: what's new, fixes, known
  issues, getting started) and publish.
- **Issue replies and release notes are for players.** Lead with a plain summary: what was
  wrong, whether it's fixed, which release, what to do. Technical detail goes after, in a
  collapsed `<details>` block.
- **Language:** refer to the guest as "the guest" / "it", never she/her (the old canon did).
- **The user's BlueStacks install** (5.21.550 at `C:\ProgramData\BlueStacks_nxt`) is used for
  work. Don't update it or break its instances; any change must be additive, backed up and
  reversible, and asked about first.
- **Game accounts:** don't create accounts or join online/ranked matches on the user's game
  accounts (e.g. don't press START in Free Fire). Anti-tamper/HPP replication beyond what
  BlueStacks itself ships is off the table.
- Keep `NOTES.md` (new numbered section per finding/fix) and `BACKLOG.md` (remove landed
  items, add new gaps) current in the same commit as the change. Also keep `TESTSTORUN.md`
  (add what the change needs tested on another host; remove it once run) and `GAPS.md`
  (accepted limitations and blocked items) current.

## Open threads

See `BACKLOG.md`. Notable: Free Fire freezes on Android 13 (#14, houdini stop-the-world
deadlock); ARM-only APKs (e.g. modded Minecraft) crash in houdini on world load (#26, also on
BlueStacks); peripherals plan (#15).

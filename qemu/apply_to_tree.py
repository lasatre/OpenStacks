#!/usr/bin/env python3
"""
Apply the BlueStacks virtual-PCI-device add-on to a QEMU source tree.

Usage:
    python apply_to_tree.py [path-to-qemu-source-tree]

Default tree: <repo>\\deps\\qemu-11.1.0 (qemu\\build.cmd fetches it).
The operation is idempotent: running it twice does not duplicate hooks.
"""

import os
import shutil
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

FAILED: list = []


def fail(msg: str) -> None:
    """A hunk that did not apply is an error: the build must not go on with a half-patched tree."""
    print("WARNING: " + msg)
    FAILED.append(msg)


def read_lf(path: str):
    """(text with LF endings, original line ending). Text mode would turn a LF file into CRLF on
    Windows when written back, and later hunks would no longer match their LF anchors."""
    with open(path, "r", encoding="utf-8", newline="") as f:
        t = f.read()
    return t.replace("\r\n", "\n"), ("\r\n" if "\r\n" in t else "\n")


def write_lf(path: str, text: str, eol: str) -> None:
    with open(path, "w", encoding="utf-8", newline="") as f:
        f.write(text.replace("\n", eol) if eol != "\n" else text)

DEFAULT_TREE = os.path.normpath(os.path.join(HERE, "..", "deps", "qemu-11.1.0"))

SOURCES = ["bst_vmsg.c", "bst_pgaipc.c", "bst_audio.c", "bst_camera.c", "bst_camera_conv.h", "ost_chan_auth.h", "ost_gcal_typed.h",
           "hvmem.c", "vmmdev.c",
           "vmmdev_shfl.c.inc", "vmmdev_shfl_host.c.inc",
           "gr_render.c", "gr_render.h", "gr_display_x11.c.inc"]

KCONFIG_BLOCK = """
config BST_VMSG
    bool
    default y if PCI_DEVICES
    depends on PCI

config BST_PGAIPC
    bool
    default y if PCI_DEVICES
    depends on PCI

config BST_AUDIO
    bool
    default y if PCI_DEVICES
    depends on PCI

config HVMEM
    bool
    default y if PCI_DEVICES
    depends on PCI

config VMMDEV
    bool
    default y if PCI_DEVICES
    depends on PCI
"""

MESON_BLOCK = """
# BlueStacks paravirtual PCI devices
system_ss.add(when: 'CONFIG_BST_VMSG', if_true: files('bst_vmsg.c'))
system_ss.add(when: 'CONFIG_BST_PGAIPC', if_true: files('bst_pgaipc.c'))
system_ss.add(when: 'CONFIG_BST_AUDIO', if_true: files('bst_audio.c'))
system_ss.add(when: 'CONFIG_HVMEM', if_true: files('hvmem.c'))
system_ss.add(when: 'CONFIG_VMMDEV', if_true: files('vmmdev.c'))
"""

VMMDEV_KCONFIG_ONLY = """
config VMMDEV
    bool
    default y if PCI_DEVICES
    depends on PCI
"""

BST_CAMERA_KCONFIG = """
config BST_CAMERA
    bool
    default y if PCI_DEVICES
    depends on PCI
"""

BST_CAMERA_MESON = "system_ss.add(when: 'CONFIG_BST_CAMERA', if_true: files('bst_camera.c'))\n"

VMMDEV_MESON_ONLY = "system_ss.add(when: 'CONFIG_VMMDEV', if_true: files('vmmdev.c'))\n"


def main() -> int:
    tree = os.path.normpath(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_TREE
    hw_misc = os.path.join(tree, "hw", "misc")
    if not os.path.isdir(hw_misc):
        print(f"error: {hw_misc} not found - is {tree} a QEMU tree?", file=sys.stderr)
        return 1

    src_dir = os.path.join(HERE, "hw", "misc")
    for name in SOURCES:
        shutil.copyfile(os.path.join(src_dir, name), os.path.join(hw_misc, name))
        print(f"copied hw/misc/{name}")

    kconfig_path = os.path.join(hw_misc, "Kconfig")
    with open(kconfig_path, "r", encoding="utf-8") as f:
        kconfig = f.read()
    if "config VMMDEV" not in kconfig:
        with open(kconfig_path, "r+", encoding="utf-8", newline="\n") as f:
            kconfig = f.read()
            if "config BST_VMSG" not in kconfig:
                f.write(KCONFIG_BLOCK)
                print("patched hw/misc/Kconfig (full block)")
            else:
                f.write(VMMDEV_KCONFIG_ONLY)
                print("patched hw/misc/Kconfig (VMMDEV block)")
    else:
        print("hw/misc/Kconfig already patched")

    meson_path = os.path.join(hw_misc, "meson.build")
    with open(meson_path, "r", encoding="utf-8") as f:
        meson = f.read()
    if "CONFIG_VMMDEV" not in meson:
        with open(meson_path, "r+", encoding="utf-8", newline="\n") as f:
            meson = f.read()
            if "CONFIG_BST_VMSG" not in meson:
                f.write(MESON_BLOCK)
                print("patched hw/misc/meson.build (full block)")
            else:
                f.write(VMMDEV_MESON_ONLY)
                print("patched hw/misc/meson.build (VMMDEV line)")
    else:
        print("hw/misc/meson.build already patched")

    # gr_render.c rides CONFIG_BST_PGAIPC; append its line if missing
    # (idempotent; trees patched by earlier runs need only this part).
    with open(meson_path, "r", encoding="utf-8") as f:
        meson = f.read()
    if "gr_render.c" not in meson:
        with open(meson_path, "a", encoding="utf-8", newline="\n") as f:
            f.write("system_ss.add(when: 'CONFIG_BST_PGAIPC', "
                    "if_true: files('gr_render.c'))\n")
        print("patched hw/misc/meson.build (gr_render.c line)")
    else:
        print("hw/misc/meson.build already has gr_render.c")

    # bstcamera (NOTES 10ad): its own Kconfig symbol, appended to trees patched before it
    # existed (idempotent)
    with open(kconfig_path, "r", encoding="utf-8") as f:
        kconfig = f.read()
    if "config BST_CAMERA" not in kconfig:
        with open(kconfig_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(BST_CAMERA_KCONFIG)
        print("patched hw/misc/Kconfig (BST_CAMERA block)")
    with open(meson_path, "r", encoding="utf-8") as f:
        meson = f.read()
    if "bst_camera.c" not in meson:
        with open(meson_path, "a", encoding="utf-8", newline="\n") as f:
            f.write(BST_CAMERA_MESON)
        print("patched hw/misc/meson.build (bst_camera.c line)")
    else:
        print("hw/misc/meson.build already has bst_camera.c")

    # Windows without Developer Mode cannot create the qemu-bundle symlinks
    # that meson's post-configure script makes; they are not needed to run
    # from the build dir, so disable it (idempotent).
    top = os.path.join(tree, "meson.build")
    with open(top, "r", encoding="utf-8") as f:
        topm = f.read()
    hook = "meson.add_postconf_script(find_program('scripts/symlink-install-tree.py'))"
    if ("# " + hook) not in topm and hook in topm:
        topm = topm.replace(
            hook, "# [bst-patch] needs Developer Mode on Windows; disabled\n# " + hook, 1)
        with open(top, "w", encoding="utf-8", newline="\n") as f:
            f.write(topm)
        print("patched meson.build (symlink-install-tree postconf disabled)")
    else:
        print("meson.build already patched")

    # WHPX CPUID leaf 0xD: sub-leaf 0 EBX (XSAVE size for the CURRENT XCR0)
    # and sub-leaf 1 EBX (XCR0|XSS) are the dynamic ones; upstream takes the
    # hypervisor value for 1 and 2 (2 = fixed AVX offset) and leaves 0 at
    # QEMU's model, which still sees XCR0 = x87|SSE (576 B). With AVX the
    # guest then sizes its XSAVE buffers too small and corrupts memory
    # (initramfs sh jumps to 0). Phase 78.
    whpx = os.path.join(tree, "target", "i386", "whpx", "whpx-all.c")
    if os.path.exists(whpx):
        src, eol = read_lf(whpx)
        old = ("                if (vcpu->exit_ctx.CpuidAccess.Rcx == 1\n"
               "                    || vcpu->exit_ctx.CpuidAccess.Rcx == 2) {")
        new = ("                if (vcpu->exit_ctx.CpuidAccess.Rcx == 0 /* bst-patch */\n"
               "                    || vcpu->exit_ctx.CpuidAccess.Rcx == 1) {")
        if "Rcx == 0 /* bst-patch */" in src:
            print("whpx-all.c CPUID 0xD hunk already patched")
        elif old in src:
            write_lf(whpx, src.replace(old, new, 1), eol)
            print("patched target/i386/whpx/whpx-all.c (CPUID 0xD sub-leaf 0 dynamic)")
        else:
            fail("whpx-all.c CPUID 0xD hunk not found")

    # WHPX xsave read: whpx_get_xsave_state sizes its buffer from CPUID 0xD sub-leaf 0 ECX (the
    # host's non-compacted maximum, 2432 B here) but WHvGetVirtualProcessorState(XsaveState)
    # wants a few bytes more (2472): it answered WHV_E_INSUFFICIENT_BUFFER (0x80370301) with the
    # needed size in BytesWritten, upstream printed "failed to get xsave state: No error" (errno
    # was never set) once per vCPU at every stop, returned success and leaked the buffer, and the
    # guest's FPU/SSE/AVX state was never read back. Retry once with the size the call reports;
    # a real failure still prints, with the HRESULT, and frees the buffer. NOTES 10ao.5.
    if os.path.exists(whpx):
        src, eol = read_lf(whpx)
        old_get = (
            "    xsavec_buf = qemu_memalign(page, xsavec_buf_len);\n"
            "    memset(xsavec_buf, 0, xsavec_buf_len);\n"
            "\n"
            "    if (!whpx_is_legacy_os()) {\n"
            "        hr = whp_dispatch.WHvGetVirtualProcessorState(\n"
            "            whpx->partition, cpu->cpu_index,\n"
            "            WHvVirtualProcessorStateTypeXsaveState,\n"
            "            xsavec_buf,\n"
            "            xsavec_buf_len, &bytes_written);")
        new_get = (
            "    xsavec_buf = qemu_memalign(page, xsavec_buf_len);\n"
            "    memset(xsavec_buf, 0, xsavec_buf_len);\n"
            "    bool bst_retried = false; /* bst-patch: xsave get size */\n"
            "\n"
            "bst_xsave_again:\n"
            "    if (!whpx_is_legacy_os()) {\n"
            "        hr = whp_dispatch.WHvGetVirtualProcessorState(\n"
            "            whpx->partition, cpu->cpu_index,\n"
            "            WHvVirtualProcessorStateTypeXsaveState,\n"
            "            xsavec_buf,\n"
            "            xsavec_buf_len, &bytes_written);")
        old_err = (
            "    if (FAILED(hr) || bytes_written == 0) {\n"
            "        error_report(\"failed to get xsave state: %s\", strerror(errno));\n"
            "        return -errno;\n"
            "    }\n"
            "\n"
            "    ret = decompact_xsave_area(")
        new_err = (
            "    if (!bst_retried && hr == (HRESULT)0x80370301 /* WHV_E_INSUFFICIENT_BUFFER */\n"
            "        && bytes_written > xsavec_buf_len && bytes_written <= (1u << 20)) {\n"
            "        bst_retried = true;\n"
            "        qemu_vfree(xsavec_buf);\n"
            "        xsavec_buf_len = bytes_written;\n"
            "        xsavec_buf = qemu_memalign(page, xsavec_buf_len);\n"
            "        memset(xsavec_buf, 0, xsavec_buf_len);\n"
            "        goto bst_xsave_again;\n"
            "    }\n"
            "    if (FAILED(hr) || bytes_written == 0) {\n"
            "        error_report(\"failed to get xsave state: hr=0x%lx, %u bytes (buffer %zu)\",\n"
            "                     (long)hr, (unsigned)bytes_written, xsavec_buf_len);\n"
            "        qemu_vfree(xsavec_buf);\n"
            "        return -EIO;\n"
            "    }\n"
            "\n"
            "    ret = decompact_xsave_area(")
        if "bst-patch: xsave get size" in src:
            print("whpx-all.c xsave get already patched")
        elif old_get in src and old_err in src:
            write_lf(whpx, src.replace(old_get, new_get, 1).replace(old_err, new_err, 1), eol)
            print("patched target/i386/whpx/whpx-all.c (xsave state read: retry with the reported size)")
        else:
            fail("whpx-all.c xsave get hunk not found")

    # WHPX xsave write-back: when the read above fails for real (not the size case it retries),
    # QEMU's copy of the vCPU's FPU/SSE/AVX state is stale; the next register write would push
    # that stale state into the guest. Remember the failed read per vCPU and skip the write then
    # (the hypervisor keeps the real state). NOTES 10ao.5.
    if os.path.exists(whpx):
        src, eol = read_lf(whpx)
        pairs = [
            ("static size_t whpx_get_xsave_max_len(void)\n{",
             "static bool bst_xsave_unread[1024]; /* bst-patch: xsave unread */\n\n"
             "static size_t whpx_get_xsave_max_len(void)\n{"),
            ("        qemu_vfree(xsavec_buf);\n        return -EIO;\n",
             "        qemu_vfree(xsavec_buf);\n"
             "        bst_xsave_unread[cpu->cpu_index & 1023] = true;\n"
             "        return -EIO;\n"),
            ("\n    ret = decompact_xsave_area(xsavec_buf, xsavec_buf_len, env);\n"
             "    qemu_vfree(xsavec_buf);\n    if (ret < 0) {\n"
             "        error_report(\"failed to decompact xsave area\");\n",
             "\n    ret = decompact_xsave_area(xsavec_buf, xsavec_buf_len, env);\n"
             "    qemu_vfree(xsavec_buf);\n"
             "    bst_xsave_unread[cpu->cpu_index & 1023] = ret < 0;\n    if (ret < 0) {\n"
             "        error_report(\"failed to decompact xsave area\");\n"),
            ("            whpx_set_xsave_state(cpu);\n        } else {",
             "            if (!bst_xsave_unread[cpu->cpu_index & 1023]) {\n"
             "                whpx_set_xsave_state(cpu);\n"
             "            }\n        } else {"),
        ]
        if "bst-patch: xsave unread" in src:
            print("whpx-all.c xsave write-back guard already patched")
        elif all(src.count(a) == 1 for a, _ in pairs):
            for a, b in pairs:
                src = src.replace(a, b, 1)
            write_lf(whpx, src, eol)
            print("patched target/i386/whpx/whpx-all.c (no stale xsave write-back after a failed read)")
        else:
            fail("whpx-all.c xsave write-back hunk not found: " +
                 str([a[:30] for a, _ in pairs if src.count(a) != 1]))

    # A reset-level register write (machine reset, vCPU reset) makes QEMU's state the truth
    # again: forget a failed xsave read so the write above is not skipped for good.
    if os.path.exists(whpx):
        src, eol = read_lf(whpx)
        a = "            if (!bst_xsave_unread[cpu->cpu_index & 1023]) {\n"
        b = ("            if (level >= WHPX_LEVEL_RESET_STATE) { /* bst-patch: xsave reset */\n"
             "                bst_xsave_unread[cpu->cpu_index & 1023] = false;\n"
             "            }\n" + a)
        if "bst-patch: xsave reset" in src:
            print("whpx-all.c xsave reset hunk already patched")
        elif "bst-patch: xsave unread" in src and src.count(a) == 1:
            write_lf(whpx, src.replace(a, b, 1), eol)
            print("patched target/i386/whpx/whpx-all.c (xsave unread flag cleared on a reset write)")
        else:
            fail("whpx-all.c xsave reset hunk not found")

    # Windows main loop: slirp's sockets are polled with one select() whose fd_set
    # holds FD_SETSIZE (64 with MinGW) sockets, and FD_SET silently skips the rest.
    # With many guest TCP connections open (a game downloading assets), the later
    # sockets - typically a game's UDP socket - are never read while the host
    # drops their datagrams (Roblox error 277, issue #22). Use a larger set.
    mainloop = os.path.join(tree, "util", "main-loop.c")
    if os.path.exists(mainloop):
        with open(mainloop, "r", encoding="utf-8", newline="") as f:
            src = f.read()
        start = src.find("static int pollfds_fill(GArray *pollfds, fd_set *rfds")
        end = src.find("static NotifierList main_loop_poll_notifiers", start)
        if "bst-patch: big fd_set" in src:
            print("util/main-loop.c already patched")
        elif start < 0 or end < 0:
            fail("util/main-loop.c select() block not found")
        else:
            block = src[start:end]
            reps = [
                ("fd_set *", "BstFdSet *"),
                ("FD_SET(fd, ", "BST_FD_SET(fd, "),
                ("FD_ISSET(fd, ", "BST_FD_ISSET(fd, "),
                ("    fd_set rfds, wfds, xfds;", "    static BstFdSet rfds, wfds, xfds; /* 96 KiB: keep off the stack */"),
                ("    FD_ZERO(&rfds);\n    FD_ZERO(&wfds);\n    FD_ZERO(&xfds);",
                 "    rfds.fd_count = wfds.fd_count = xfds.fd_count = 0;"),
                ("select(nfds + 1, &rfds, &wfds, &xfds, &tv0)",
                 "select(nfds + 1, (fd_set *)&rfds, (fd_set *)&wfds, (fd_set *)&xfds, &tv0)"),
            ]
            missing = [a for a, _ in reps if a not in block]
            if missing:
                fail(f"util/main-loop.c hunks not found: {missing}")
            else:
                for a, b in reps:
                    block = block.replace(a, b)
                header = (
                    "/* bst-patch: big fd_set. Winsock's fd_set holds FD_SETSIZE (64) sockets\n"
                    " * and FD_SET ignores the rest, so with many slirp sockets some were never\n"
                    " * polled. Winsock's select() takes any fd_count. */\n"
                    "typedef struct BstFdSet {\n"
                    "    u_int fd_count;\n"
                    "    SOCKET fd_array[4096];\n"
                    "} BstFdSet;\n"
                    "#define BST_FD_SET(fd, s) do { \\\n"
                    "        if ((s)->fd_count < G_N_ELEMENTS((s)->fd_array)) { \\\n"
                    "            (s)->fd_array[(s)->fd_count++] = (SOCKET)(fd); \\\n"
                    "        } \\\n"
                    "    } while (0)\n"
                    "#define BST_FD_ISSET(fd, s) __WSAFDIsSet((SOCKET)(fd), (fd_set *)(s))\n\n")
                src = src[:start] + header + block + src[end:]
                with open(mainloop, "w", encoding="utf-8", newline="") as f:
                    f.write(src)
                print("patched util/main-loop.c (fd_set larger than FD_SETSIZE)")

    # dsound: realize() failed outright when DirectSoundCapture could not be created or
    # initialised (a PC without any recording device, or microphone access denied), so
    # the whole instance refused to start even though playback was fine and the guest
    # only needs capture when an app records. Make it non-fatal: no capture object means
    # audio_be_open_in fails (dsound_init_in checks it) and bstaudio delivers silence.
    dsa = os.path.join(tree, "audio", "dsoundaudio.c")
    if os.path.exists(dsa):
        with open(dsa, "r", encoding="utf-8", newline="") as f:
            src = f.read()
        if "bst-patch: capture optional" in src:
            print("audio/dsoundaudio.c already patched")
        else:
            eol = "\r\n" if "\r\n" in src else "\n"
            a1 = ('        dserror_set(errp, hr, "Could not create DirectSoundCapture instance");' + eol +
                  '        return false;' + eol)
            a2 = ('        dserror_set(errp, hr, "Could not initialize DirectSoundCapture");' + eol +
                  '        return false;' + eol)
            a3 = '    hr = IDirectSoundCapture_Initialize (s->dsound_capture, NULL);' + eol
            if a1 not in src or a2 not in src or a3 not in src:
                # all three anchors or nothing: a half-applied patch would call Initialize on NULL
                print("ERROR: audio/dsoundaudio.c capture init block not found (QEMU version "
                      "changed?); refusing to build with a half-patched dsound")
                return 1
            else:
                n = ('        /* bst-patch: capture optional */' + eol +
                     '        warn_report("dsound: no usable capture device (0x%lx), recording off",' + eol +
                     '                    (unsigned long)hr);' + eol)
                src = src.replace(a1, n + '        s->dsound_capture = NULL;' + eol)
                src = src.replace(a3, '    hr = s->dsound_capture ?' + eol +
                                  '         IDirectSoundCapture_Initialize(s->dsound_capture, NULL) : S_OK;' + eol)
                src = src.replace(a2, '        if (s->dsound_capture) {' + eol +
                                  n.replace('        ', '            ') +
                                  '            IDirectSoundCapture_Release(s->dsound_capture);' + eol +
                                  '            s->dsound_capture = NULL;' + eol + '        }' + eol)
                with open(dsa, "w", encoding="utf-8", newline="") as f:
                    f.write(src)
                print("patched audio/dsoundaudio.c (DirectSoundCapture optional)")

    # char-socket: a disconnect QEMU starts itself (bstvmsg/bstcamera dropping a client that
    # did not authenticate, NOTES 10af.4) left the TCP connection open on Windows:
    # closesocket() returned 0 but sent no FIN (CLOSE_WAIT forever, one leaked socket per
    # refused client). A shutdown() first ends it. Harmless elsewhere: the socket is closed
    # right after, and a peer that already hung up just makes shutdown() fail.
    cs = os.path.join(tree, "chardev", "char-socket.c")
    with open(cs, "r", encoding="utf-8", newline="") as f:
        src = f.read()
    if "bst-patch: shutdown before close" in src:
        print("chardev/char-socket.c already patched")
    else:
        eol = "\r\n" if "\r\n" in src else "\n"
        anchor = ("    if (s->ioc) {" + eol + "        qio_channel_close(s->ioc, NULL);" + eol)
        if src.count(anchor) != 1:
            print("ERROR: chardev/char-socket.c tcp_chr_free_connection close not found "
                  "(QEMU version changed?)")
            return 1
        src = src.replace(anchor, (
            "    if (s->ioc) {" + eol +
            "        /* bst-patch: shutdown before close (Windows sent no FIN) */" + eol +
            "        qio_channel_shutdown(s->ioc, QIO_CHANNEL_SHUTDOWN_BOTH, NULL);" + eol +
            "        qio_channel_close(s->ioc, NULL);" + eol))
        with open(cs, "w", encoding="utf-8", newline="") as f:
            f.write(src)
        print("patched chardev/char-socket.c (shutdown before close)")

    if FAILED:
        print(f"FAILED: {len(FAILED)} hunk(s) did not apply: " + "; ".join(FAILED))
        return 1
    print("done - now run configure and ninja")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""
Builds a .deb of this Polychromatic fork without meson or debhelper.
The layout follows meson.build with the prefix /usr.

Requires dpkg-deb. Uses msgfmt (gettext) if present, otherwise a built-in writer.

Usage: build-deb.py <source directory> <output directory>
"""
import gzip
import hashlib
import os
import shutil
import subprocess
import sys
import tempfile

PACKAGE = "polychromatic-g102"
VERSION = "0.9.8+g102.1"
UPSTREAM_PACKAGES = ["polychromatic", "polychromatic-common", "polychromatic-controller",
                     "polychromatic-cli", "polychromatic-tray-applet"]
DEPENDS = ["python3", "python3-colorama", "python3-colour", "python3-dbus", "python3-gi",
           "python3-requests", "python3-setproctitle", "python3-pyqt6", "python3-pyqt6.qtsvg",
           "python3-pyqt6.qtwebengine", "pyqt6-dev-tools", "ratbagd"]
RECOMMENDS = ["gir1.2-gtk-3.0", "gir1.2-ayatanaappindicator3-0.1"]
SUGGESTS = ["openrazer-daemon", "python3-openrazer"]
EXECUTABLES = ["polychromatic-controller", "polychromatic-tray-applet", "polychromatic-cli",
               "polychromatic-helper"]

UDEV_RULES = """\
# Logitech G102 LIGHTSYNC: allow the logged in user to control the lighting
KERNEL=="hidraw*", ATTRS{idVendor}=="046d", ATTRS{idProduct}=="c092", TAG+="uaccess"
"""

POSTINST = """\
#!/bin/sh
set -e
if [ "$1" = "configure" ]; then
    if command -v update-icon-caches >/dev/null 2>&1; then
        update-icon-caches /usr/share/icons/hicolor/ || true
    fi
    if command -v udevadm >/dev/null 2>&1; then
        udevadm control --reload || true
        udevadm trigger --subsystem-match=hidraw || true
    fi
fi
exit 0
"""

PRERM = """\
#!/bin/sh
set -e
if [ -d /usr/lib/python3/dist-packages/polychromatic ]; then
    find /usr/lib/python3/dist-packages/polychromatic -name __pycache__ -prune -exec rm -rf {} +
fi
exit 0
"""


def _unquote(text):
    return bytes(text[1:-1], "utf-8").decode("unicode_escape").encode("latin-1").decode("utf-8")


def write_mo(po_path, mo_path):
    """
    Minimal replacement for msgfmt. Skips fuzzy and untranslated entries.
    """
    import struct
    messages = {}
    entry = {}
    key = None
    fuzzy = False

    def finish():
        nonlocal entry, key, fuzzy
        if "msgid" in entry and not fuzzy:
            msgid = entry["msgid"]
            if "msgctxt" in entry:
                msgid = entry["msgctxt"] + "\x04" + msgid
            if "msgid_plural" in entry:
                msgid += "\x00" + entry["msgid_plural"]
                forms = [entry[k] for k in sorted(entry) if k.startswith("msgstr[")]
                msgstr = "\x00".join(forms)
            else:
                msgstr = entry.get("msgstr", "")
            if msgstr.replace("\x00", "") or msgid == "":
                messages[msgid] = msgstr
        entry, key, fuzzy = {}, None, False

    with open(po_path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if line.startswith("#,") and "fuzzy" in line:
                if "msgid" in entry:
                    finish()
                fuzzy = True
            elif line.startswith("#~") or (line.startswith("#") and "msgid" in entry):
                if line.startswith("#~"):
                    continue
                finish()
            elif line.startswith("#") or not line:
                if not line and "msgid" in entry:
                    finish()
            elif line.startswith("\""):
                if key:
                    entry[key] += _unquote(line)
            else:
                word, _, rest = line.partition(" ")
                if word == "msgctxt" or (word == "msgid" and "msgid" in entry):
                    if "msgid" in entry:
                        finish()
                key = word
                entry[key] = _unquote(rest)
    finish()

    # The header (empty msgid) must exist
    ids = sorted(messages)
    id_blob, str_blob, id_table, str_table = b"", b"", [], []
    for msgid in ids:
        a, b = msgid.encode("utf-8"), messages[msgid].encode("utf-8")
        id_table.append((len(a), len(id_blob)))
        str_table.append((len(b), len(str_blob)))
        id_blob += a + b"\0"
        str_blob += b + b"\0"

    count = len(ids)
    id_start = 28 + count * 16
    str_start = id_start + len(id_blob)
    output = struct.pack("Iiiiiii", 0x950412de, 0, count, 28, 28 + count * 8, 0, 0)
    for length, offset in id_table:
        output += struct.pack("II", length, id_start + offset)
    for length, offset in str_table:
        output += struct.pack("II", length, str_start + offset)
    with open(mo_path, "wb") as f:
        f.write(output + id_blob + str_blob)


def build(source, output):
    root = tempfile.mkdtemp(prefix="deb-root-")

    def target(path):
        full = os.path.join(root, path.lstrip("/"))
        os.makedirs(os.path.dirname(full), exist_ok=True)
        return full

    def copy(path, destination):
        shutil.copyfile(os.path.join(source, path), target(destination))

    def copy_tree(path, destination):
        shutil.copytree(os.path.join(source, path), target(destination), dirs_exist_ok=True,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))

    def write(destination, text):
        with open(target(destination), "w", encoding="utf-8") as f:
            f.write(text)

    for name in EXECUTABLES:
        copy(name, "/usr/bin/" + name)

        for language in ["", "ru"]:
            page = os.path.join(source, "man", language, name + ".1")
            with open(page, "rb") as f:
                content = f.read()
            destination = os.path.join("/usr/share/man", language, "man1", name + ".1.gz")
            with open(target(destination), "wb") as f:
                f.write(gzip.compress(content, 9, mtime=0))

    copy_tree("data", "/usr/share/polychromatic")
    copy_tree("polychromatic", "/usr/lib/python3/dist-packages/polychromatic")
    copy_tree("sources/hicolor", "/usr/share/icons/hicolor")
    copy("sources/launchers/polychromatic.desktop", "/usr/share/applications/polychromatic.desktop")
    copy("sources/launchers/polychromatic-autostart.desktop",
         "/etc/xdg/autostart/polychromatic-autostart.desktop")
    copy("sources/launchers/polychromatic-lighting.desktop",
         "/etc/xdg/autostart/polychromatic-lighting.desktop")
    copy("debian/copyright", f"/usr/share/doc/{PACKAGE}/copyright")
    write("/usr/lib/udev/rules.d/60-polychromatic-g102.rules", UDEV_RULES)

    # Translations
    for filename in sorted(os.listdir(os.path.join(source, "locale"))):
        if not filename.endswith(".po"):
            continue
        language = filename[:-3]
        po = os.path.join(source, "locale", filename)
        mo = target(f"/usr/share/locale/{language}/LC_MESSAGES/polychromatic.mo")
        if shutil.which("msgfmt"):
            subprocess.run(["msgfmt", po, "-o", mo], check=True)
        else:
            write_mo(po, mo)

    # Permissions, checksums and size
    checksums = []
    size = 0
    for directory, folders, files in os.walk(root):
        os.chmod(directory, 0o755)
        for filename in files:
            full = os.path.join(directory, filename)
            relative = os.path.relpath(full, root)
            os.chmod(full, 0o755 if relative.startswith("usr/bin/") else 0o644)
            size += os.path.getsize(full)
            with open(full, "rb") as f:
                checksums.append(f"{hashlib.md5(f.read()).hexdigest()}  {relative}\n")

    control = "\n".join([
        f"Package: {PACKAGE}",
        f"Version: {VERSION}",
        "Section: x11",
        "Priority: optional",
        "Architecture: all",
        f"Installed-Size: {size // 1024 + 1}",
        "Maintainer: Local build <root@localhost>",
        "Depends: " + ", ".join(DEPENDS),
        "Recommends: " + ", ".join(RECOMMENDS),
        "Suggests: " + ", ".join(SUGGESTS),
        "Conflicts: " + ", ".join(UPSTREAM_PACKAGES),
        "Replaces: " + ", ".join(UPSTREAM_PACKAGES),
        "Homepage: https://github.com/polychromatic/polychromatic",
        "Description: Polychromatic fork with Logitech G102 LIGHTSYNC support",
        " Controls lighting, brightness and pointer speed of the Logitech G102, and",
        " Razer devices through OpenRazer. Includes a redesigned interface.",
        ""
    ])

    write("/DEBIAN/control", control)
    write("/DEBIAN/md5sums", "".join(sorted(checksums)))
    write("/DEBIAN/conffiles", "/etc/xdg/autostart/polychromatic-autostart.desktop\n"
                               "/etc/xdg/autostart/polychromatic-lighting.desktop\n")
    for name, script in [("postinst", POSTINST), ("prerm", PRERM)]:
        write("/DEBIAN/" + name, script)
        os.chmod(os.path.join(root, "DEBIAN", name), 0o755)
    os.chmod(os.path.join(root, "DEBIAN"), 0o755)

    os.makedirs(output, exist_ok=True)
    package = os.path.join(output, f"{PACKAGE}_{VERSION}_all.deb")
    subprocess.run(["dpkg-deb", "--root-owner-group", "-Zxz", "--build", root, package], check=True)
    shutil.rmtree(root)
    return package


if __name__ == "__main__":
    if len(sys.argv) != 3:
        sys.exit(__doc__)
    build(os.path.abspath(sys.argv[1]), os.path.abspath(sys.argv[2]))

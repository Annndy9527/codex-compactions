"""Build the portable Windows x64 ZIP in a fresh, ignored directory."""
import hashlib
import os
from pathlib import Path
import shutil
import struct
import subprocess
import sys
import tempfile
import winreg
import zipfile

ROOT = Path(__file__).resolve().parents[1]
APP = "CodexCompactions"
VERSION = "1.1.0"
ARCHIVE = APP + "-Windows-x64.zip"


def make_ico(path):
    sys.path.insert(0, str(ROOT))
    from tray_native import icon_bitmap

    sizes = [16, 24, 32, 48, 64, 128, 256]
    header = struct.pack("<HHH", 0, 1, len(sizes))
    images = bytearray()
    for size in sizes:
        data = icon_bitmap(size)
        offset = 6 + 16 * len(sizes) + len(images)
        header += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0,
                              1, 32, len(data), offset)
        images.extend(data)
    path.write_bytes(header + images)


def git_runtime():
    for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\GitForWindows") as key:
                root = Path(winreg.QueryValueEx(key, "InstallPath")[0])
        except OSError:
            continue
        for name in ("ucrt64", "mingw64"):
            folder = root / name
            if folder.is_absolute() and (folder / "bin/libzstd.dll").is_file():
                return folder
    raise FileNotFoundError("Git for Windows with libzstd.dll is required to build the ZIP")


def include_notices(folder, git):
    notices = folder / "licenses"
    notices.mkdir()
    python = Path(sys.base_prefix)
    shutil.copyfile(python / "LICENSE.txt", notices / "Python.txt")
    shutil.copyfile(ROOT / "tools/Tcl-LICENSE.txt", notices / "Tcl.txt")
    shutil.copyfile(python / "tcl/tk8.6/license.terms", notices / "Tk.txt")
    for name in ("zstd", "openssl", "zlib"):
        shutil.copyfile(git / "share/licenses" / name / "LICENSE", notices / (name + ".txt"))


def archive(folder, dest):
    with zipfile.ZipFile(dest, "x", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as out:
        for path in sorted(folder.rglob("*")):
            if path.is_symlink() or path.is_junction():
                raise ValueError("Unexpected link in bundle")
            if not path.is_file():
                continue
            rel = path.relative_to(folder)
            if "runtime" in rel.parts or path.suffix.lower() in {".log", ".sqlite", ".jsonl", ".pdb"}:
                raise ValueError("Unexpected local file in bundle")
            info = zipfile.ZipInfo((Path(APP) / rel).as_posix())
            info.create_system = 0
            info.external_attr = 0x20
            out.writestr(info, path.read_bytes(), compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)
    digest = hashlib.sha256(dest.read_bytes()).hexdigest()
    dest.with_suffix(".zip.sha256").write_text(f"{digest}  {dest.name}\n", encoding="ascii", newline="\n")


def build():
    if sys.version_info[:2] != (3, 12) or sys.platform != "win32" or struct.calcsize("P") != 8:
        raise SystemExit("Use CPython 3.12 x64 for Windows")
    git = git_runtime()
    output = ROOT / "runtime/release"
    output.mkdir(parents=True, exist_ok=True)
    work = Path(tempfile.mkdtemp(prefix=f"v{VERSION}-", dir=output))
    print("Output:", work, flush=True)
    icon = work / "tray.ico"
    make_ico(icon)
    version = work / "version.txt"
    numbers = (*map(int, VERSION.split(".")), 0)
    version.write_text(f"""VSVersionInfo(
        ffi=FixedFileInfo(filevers={numbers}, prodvers={numbers}, fileType=1),
        kids=[StringFileInfo([StringTable('040904B0', [
            StringStruct('ProductName', 'Codex Compactions'),
            StringStruct('FileDescription', 'Codex session statistics'),
            StringStruct('OriginalFilename', '{APP}.exe'),
            StringStruct('FileVersion', '{VERSION}'),
            StringStruct('ProductVersion', '{VERSION}')])]),
            VarFileInfo([VarStruct('Translation', [1033, 1200])])])""", encoding="utf-8")
    # Keep unrelated runtimes on the developer's PATH out of DLL discovery.
    system = Path(os.environ["SystemRoot"])
    python = Path(sys.base_prefix)
    env = os.environ.copy()
    env["PATH"] = os.pathsep.join(map(str, (python, python / "DLLs", system / "System32", system)))
    subprocess.run([
        sys.executable, "-I", "-B", "-m", "PyInstaller", "--onedir", "--windowed",
        "--noupx", "--name", APP, "--icon", str(icon), "--version-file", str(version),
        "--add-binary", str(git / "bin/libzstd.dll") + ":.",
        "--distpath", str(work / "dist"), "--workpath", str(work / "build"),
        "--specpath", str(work), str(ROOT / "tray.pyw"),
    ], cwd=ROOT, env=env, check=True)
    folder = work / "dist" / APP
    for name in ("LICENSE", "README.md", "tray-task.ps1"):
        shutil.copyfile(ROOT / name, folder / name)
    include_notices(folder, git)
    env["PATH"] = os.pathsep.join(map(str, (system / "System32", system)))
    subprocess.run([str(folder / (APP + ".exe")), "--self-test"],
                   cwd=work, env=env, timeout=30, check=True)
    archive(folder, work / ARCHIVE)
    print("Created:", work / ARCHIVE)


if __name__ == "__main__":
    build()

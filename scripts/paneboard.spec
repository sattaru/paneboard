# PyInstaller spec for Paneboard. Run through scripts/build_exe.py (which pins PyInstaller), or directly:
#     pyinstaller --noconfirm scripts/paneboard.spec
# Default output is a ONE-FOLDER bundle dist/paneboard/ (fewer antivirus false positives, faster start).
# Set PANEBOARD_ONEFILE=1 for a single self-extracting executable (slower start, more antivirus hits).
import os

SPEC_DIR = os.path.abspath(SPECPATH)  # SPECPATH is the folder holding this spec file (scripts/)
ROOT = os.path.dirname(SPEC_DIR)
ONEFILE = os.environ.get("PANEBOARD_ONEFILE") == "1"

# paneboard/server.py loads mcp_scan and mcp_snippets with importlib.import_module(), which PyInstaller cannot
# see, so every submodule is listed explicitly.
# Listed from the folder, not with collect_submodules(): that imports the package and finds nothing when it is not
# installed in the build environment.
hidden = sorted("paneboard." + f[:-3] for f in os.listdir(os.path.join(ROOT, "paneboard")) if f.endswith(".py") and f != "__init__.py")

# The same files as the wheel (pyproject.toml package-data). They land in <bundle>/_internal/paneboard/..., the
# folder paneboard/resources.py already finds through os.path.dirname(__file__): no frozen-path code is needed.
datas = [
    (os.path.join(ROOT, "paneboard", "static", "index.html"), os.path.join("paneboard", "static")),
    (os.path.join(ROOT, "paneboard", "data", "toolbox_catalog.json"), os.path.join("paneboard", "data")),
    (os.path.join(ROOT, "paneboard", "data", "mcp_catalog.json"), os.path.join("paneboard", "data")),
]

a = Analysis(
    [os.path.join(SPEC_DIR, "paneboard_entry.py")],
    pathex=[ROOT],
    datas=datas,
    hiddenimports=hidden,
    excludes=["tkinter", "unittest", "pydoc", "test", "idlelib", "turtle", "lib2to3"],
    noarchive=False,
)
pyz = PYZ(a.pure)

if ONEFILE:
    exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="paneboard", console=True, upx=False)
else:
    exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name="paneboard", console=True, upx=False)
    coll = COLLECT(exe, a.binaries, a.datas, name="paneboard", upx=False)

# -*- mode: python ; coding: utf-8 -*-


a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[('lp/WebView2Loader.dll', 'lp')],
    datas=[('web', 'web'), ('lp/raccoon.ico', 'lp')],
    hiddenimports=['lp.autostart_task', 'lp.hwprofile', 'lp.pdtier', 'lp.errlog', 'lp.gpupick', 'lp.logtrim', 'lp.departure', 'lp.onlinemodel', 'lp.gpuintent'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='笔记本电源自适应',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['lp/raccoon.ico'],
)

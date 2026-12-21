# PyInstaller spec: one windowed exe with the web UI and the icon inside
a = Analysis(['midi_router.py'], datas=[('web/index.html', 'web'), ('midi_router.ico', '.')],
             hiddenimports=['rtmidi', 'pystray._win32'])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name='MidiRouter', console=False, icon='midi_router.ico', upx=False)

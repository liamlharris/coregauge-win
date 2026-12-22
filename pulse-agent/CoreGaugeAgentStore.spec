# -*- mode: python ; coding: utf-8 -*-
# Store (MSIX) build of the agent: a plain folder instead of one self-extracting
# exe, so nothing is unpacked to %TEMP% and stopping the process stops all of it.
#   python -m PyInstaller --noconfirm CoreGaugeAgentStore.spec

a = Analysis(['pulse_agent_main.py'])
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, [], exclude_binaries=True, name='CoreGaugeAgent',
          icon='../ui/app-icon.ico', upx=False, console=True)
coll = COLLECT(exe, a.binaries, a.datas, name='CoreGaugeAgent', upx=False)

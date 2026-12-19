@echo off
title Extensa Server - Overnight Loop
cd /d D:\extensa

:loop
build\extensa.exe serve D:\models\Qwen4-35B-A3B-NVFP4 ^
  --dflash D:\models\Qwen4-35B-A3B-Dflash2 ^
  --host 127.0.0.1 ^
  --port 8087 ^
  --kv-mode int4 ^
  --ctx 32768 ^
  --vram-headroom 1024 ^
  --idle-sleep 300 ^
  --prefix-cache-dir D:\extensa\prefix-cache

echo [!] Extensa exited. Restarting in 5 seconds...
timeout /t 5 /nobreak >nul
goto loop
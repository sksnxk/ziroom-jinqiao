@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo 正在启动上海9号线自如房源地图（在线实时版）...
python -X utf8 server.py
pause

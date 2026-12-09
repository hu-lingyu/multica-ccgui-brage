@echo off
rem MCB（Multica Claude 会话桥）companion — 启动本地面板 + 导出服务
rem 浏览器打开 http://127.0.0.1:8787
cd /d "%~dp0"
python companion.py serve

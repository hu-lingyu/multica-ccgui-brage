@echo off
rem MCB（Multica Claude 会话桥）companion — 启动本地面板 + 导出服务
rem 纯本地使用：明文 HTTP，不需要证书。浏览器打开 http://127.0.0.1:8787
rem 不要加 --https：本机浏览器访问自签证书会 ERR_CONNECTION_RESET，
rem 那个开关只给 Multica 插件模式（CSP 要求 https）用。
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo [MCB] 未找到 python，请先安装 Python 3.8+ 并勾选 "Add to PATH"。
  pause
  exit /b 1
)

python companion.py serve %*

rem serve 退出后才到这里：报错信息已在上方输出，窗口保留供查看。
if errorlevel 1 pause

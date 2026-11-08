@echo off
setlocal
cd /d "%~dp0backend"

set "PY=%~dp0Aisocial\Scripts\python.exe"
if not exist "%PY%" goto NOVENV

"%PY%" -c "import websockets" >nul 2>&1
if not errorlevel 1 goto WSOK
echo [提示] 虚拟环境缺少 websockets，正在自动安装...
"%PY%" -m pip install websockets >nul 2>&1
"%PY%" -c "import websockets" >nul 2>&1
if errorlevel 1 goto WSFAIL
:WSOK

set "PYTHONPATH=%~dp0backend"

echo ============================================================
echo   AI 虚拟社会模拟 --- 纯博弈生存模式
echo   自动关闭设施 : 餐厅 / 医院 / 武器库
echo   玩法         : 采集维生 + 材料够自动打造升级武器
echo                  结盟 / 背叛 / 攻击，无决斗、无药可买
echo   入口网址     : http://127.0.0.1:8000/play
echo   停止服务     : 在本窗口按 Ctrl+C
echo ============================================================
echo.
echo 正在启动服务，5 秒后自动打开浏览器...
echo.
set "WORLD_START_MODE=survival"
start "" /min cmd /c "timeout /t 5 >nul & start http://127.0.0.1:8000/play"
"%PY%" run.py
echo.
echo 服务已停止。
echo 想回到文明模式：双击 start.bat 启动，或在页面右上角 [模型配置] 里把三个开关打开并保存，
echo 也可以直接运行: backend\set_mode.py civilized
pause
exit /b 0

:NOVENV
echo [错误] 找不到项目虚拟环境
echo 预期路径: %PY%
echo.
echo 请先在项目根目录（youtube）执行下面两条命令：
echo     python -m venv Aisocial
echo     Aisocial\Scripts\python.exe -m pip install fastapi uvicorn sqlalchemy websockets
echo.
pause
exit /b 1

:WSFAIL
echo [错误] websockets 安装失败，前端将无法建立实时连接。
echo 手动安装: "%PY%" -m pip install websockets
pause
exit /b 1

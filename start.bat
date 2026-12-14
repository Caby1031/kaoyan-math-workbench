@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
  echo [启动失败] 未检测到 python 命令。
  echo   请先安装 Python 3.10 或更高版本，安装时勾选 "Add Python to PATH"。
  echo   安装完成后重新双击本脚本即可。
  pause
  exit /b 1
)

echo 正在启动考研数学学习工作台...
echo.
python server.py %*
if errorlevel 1 (
  echo.
  echo [异常退出] 请查看上方提示信息。
  echo   若提示端口被占用，可换一个端口启动，例如：start.bat --port 18660
  echo   若不想自动打开浏览器，可使用：start.bat --no-browser
  pause
  exit /b 1
)

endlocal

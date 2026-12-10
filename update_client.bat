@echo off
chcp 65001 >nul
cd /d "%~dp0"
echo [ag-quota-pool] 正在检查并校验 SHA256 更新客户端...
python "%~dp0client_agent.py" --update
if errorlevel 1 (
  echo [ag-quota-pool] 更新失败，请检查网络或 client_config.json 配置。
) else (
  echo [ag-quota-pool] 检查完成。若已升级，请重新双击 start_client.vbs 或刷新 Antigravity 插件。
)
pause

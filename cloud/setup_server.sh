#!/usr/bin/env bash
set -euo pipefail

APP_DIR="$(cd "$(dirname "$0")" && pwd)"
CURRENT_USER="$(whoami)"

echo "==> 工作目录: $APP_DIR (用户: $CURRENT_USER)"

if [ ! -f "$APP_DIR/.env" ]; then
    cp "$APP_DIR/.env.example" "$APP_DIR/.env"
    echo "已生成 .env 模板，请先编辑 $APP_DIR/.env 填入 FEISHU_APP_ID / FEISHU_APP_SECRET / GEMINI_API_KEY 后再重新运行本脚本。"
    exit 1
fi

echo "==> 创建 Python 虚拟环境并安装依赖..."
python3 -m venv "$APP_DIR/.venv"
"$APP_DIR/.venv/bin/pip" install --upgrade pip
"$APP_DIR/.venv/bin/pip" install -r "$APP_DIR/requirements.txt"

echo "==> 配置 systemd 常驻服务..."
sed \
    -e "s|^User=.*|User=$CURRENT_USER|" \
    -e "s|/opt/feishu-job-agent/cloud|$APP_DIR|g" \
    "$APP_DIR/feishu-job-bot.service" | sudo tee /etc/systemd/system/feishu-job-bot.service >/dev/null

sudo systemctl daemon-reload
sudo systemctl enable feishu-job-bot.service
sudo systemctl restart feishu-job-bot.service

echo "==> 部署完成！查看实时日志命令："
echo "    sudo journalctl -u feishu-job-bot -f"
sudo systemctl status feishu-job-bot.service --no-pager | head -n 15

#!/bin/bash
# 一键上线脚本：本地跑 Streamlit + Cloudflare Tunnel 暴露公网 URL
# 使用：
#   chmod +x run_online.sh    # 第一次要执行权限
#   ./run_online.sh           # 启动
# 停止：Ctrl+C（会同时关掉两个进程）
#
# 前置依赖（只需一次）：
#   brew install cloudflared

set -e
cd "$(dirname "$0")"

if ! command -v cloudflared >/dev/null 2>&1; then
    echo "❌ 没装 cloudflared，先跑： brew install cloudflared"
    exit 1
fi

PORT=8501
STREAMLIT_LOG=/tmp/apex_streamlit.log
TUNNEL_LOG=/tmp/apex_tunnel.log

cleanup() {
    echo ""
    echo "🛑 停止服务..."
    [ -n "$STREAMLIT_PID" ] && kill $STREAMLIT_PID 2>/dev/null || true
    [ -n "$TUNNEL_PID" ] && kill $TUNNEL_PID 2>/dev/null || true
    wait 2>/dev/null || true
    exit 0
}
trap cleanup INT TERM

# 清理可能残留的老进程
pkill -f "streamlit run auto_spec_sheet.py" 2>/dev/null || true
pkill -f "cloudflared tunnel" 2>/dev/null || true
sleep 1

echo "🚀 启动 Streamlit..."
python3 -m streamlit run auto_spec_sheet.py \
    --server.headless true \
    --server.port $PORT \
    --server.address 0.0.0.0 \
    --browser.gatherUsageStats false \
    > "$STREAMLIT_LOG" 2>&1 &
STREAMLIT_PID=$!

# 等 Streamlit 起来
for i in {1..20}; do
    if curl -s -o /dev/null "http://localhost:$PORT"; then
        break
    fi
    sleep 1
done
if ! curl -s -o /dev/null "http://localhost:$PORT"; then
    echo "❌ Streamlit 启动失败，看日志：$STREAMLIT_LOG"
    cleanup
fi
echo "✅ Streamlit 本地: http://localhost:$PORT"

echo "🌐 启动 Cloudflare Tunnel..."
cloudflared tunnel --url "http://localhost:$PORT" > "$TUNNEL_LOG" 2>&1 &
TUNNEL_PID=$!

# 等 tunnel URL 出现
echo "   等 Cloudflare 分配公网地址..."
PUBLIC_URL=""
for i in {1..30}; do
    PUBLIC_URL=$(grep -oE 'https://[a-z0-9-]+\.trycloudflare\.com' "$TUNNEL_LOG" 2>/dev/null | head -1)
    [ -n "$PUBLIC_URL" ] && break
    sleep 1
done

if [ -z "$PUBLIC_URL" ]; then
    echo "❌ 没拿到 Cloudflare URL，看日志：$TUNNEL_LOG"
    cleanup
fi

echo ""
echo "=========================================="
echo "🎉 已上线！公网地址（分享给客户）："
echo ""
echo "   $PUBLIC_URL"
echo ""
echo "=========================================="
echo "📋 注意："
echo "  • Mac 合盖后不能休眠 —— 终端里先跑：  caffeinate -d &"
echo "  • 想停服务：Ctrl+C"
echo "  • Streamlit 日志：$STREAMLIT_LOG"
echo "  • Tunnel 日志：$TUNNEL_LOG"
echo ""
echo "⏳ 运行中... (Ctrl+C 退出)"

# 挂起等前台信号
wait

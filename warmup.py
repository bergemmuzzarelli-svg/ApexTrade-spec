"""
WAF 一次性预热脚本。
运行后弹出真浏览器窗口，手动访问易车 + 解掉验证码（如果弹出），
然后按 Enter 保存 cookies 到 .yiche_storage.json。
后续 scraper.py headless 抓取会自动带上这些 cookies，绕过 WAF。

使用：
    python3 warmup.py
"""

import os
import sys
from playwright.sync_api import sync_playwright

STORAGE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".yiche_storage.json")

def warmup():
    print("🌐 启动浏览器，即将打开易车首页...")
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False,  # 必须显示界面，你要手动解验证码
            args=[
                '--disable-blink-features=AutomationControlled',
                '--no-first-run',
                '--no-default-browser-check',
                '--lang=zh-CN,zh',
            ],
        )
        context_kwargs = {
            "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.3 Safari/605.1.15",
            "viewport": {'width': 1440, 'height': 900},
            "locale": "zh-CN",
            "timezone_id": "Asia/Shanghai",
            "extra_http_headers": {"Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
        }
        if os.path.exists(STORAGE_PATH):
            context_kwargs["storage_state"] = STORAGE_PATH
            print(f"📦 已加载现有 cookies ({STORAGE_PATH})")
        context = browser.new_context(**context_kwargs)
        context.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
            Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en']});
        """)
        page = context.new_page()
        page.goto("https://car.yiche.com/", timeout=60000)

        print()
        print("=" * 60)
        print("📋 手动操作指南：")
        print("  1. 看弹出来的浏览器窗口")
        print("  2. 如果有验证码（滑块/点字/点图），手动解完")
        print("  3. 可以再随便点一两个车系配置页（如捷途 X70 PLUS）")
        print("  4. 确认能看到正常内容后，回到这里按 Enter")
        print("=" * 60)
        print()
        try:
            input("👉 解完验证码后按 Enter 保存 cookies... ")
        except KeyboardInterrupt:
            print("\n取消。")
            browser.close()
            return

        context.storage_state(path=STORAGE_PATH)
        print(f"✅ Cookies 已保存：{STORAGE_PATH}")
        print("   现在跑 streamlit / ./run_online.sh，抓取应该不再被 WAF 拦。")
        browser.close()

if __name__ == "__main__":
    warmup()

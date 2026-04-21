import sys
import os
import json
import re
import time
from playwright.sync_api import sync_playwright

def normalize_yiche_url(url):
    # 易车单款页形如 /{series}/m{id}/peizhi/，只返回单款数据，配置对比接口没有 carList。
    # 剥掉 /m\d+/ 段后，访问车系级配置页，能拿到全部款式用于对比表。
    normalized = re.sub(r'/m\d+/', '/', url)
    return normalized

CAPTCHA_MARKERS = [
    "TCaptcha",
    "captcha.gtimg.com",
    "WafCaptcha",
    "t.captcha.qq.com",
    "tcaptcha",
]

def extract_series_from_title(title):
    # 易车标题通用格式：【{品牌}_{车系}_{年款}_{款式名...}】报价_图片_..-参数_易车
    # 策略：取【】里的内容，按 _ 拆分，找"中英文混合"的段（车系几乎都带数字/字母：X70/EV/DM-i/ID.6），
    # 找不到就回落到第 2 段（典型 brand_series 结构）。
    if not title:
        return ""
    m = re.search(r'【([^】]+)】', title)
    body = m.group(1) if m else re.split(r'[_\-]\s*(报价|参数|图片|车型|易车)', title)[0]
    parts = [p.strip() for p in re.split(r'[_|]', body) if p.strip()]
    # 过滤掉明显不是车系的段
    parts = [p for p in parts if p not in {"易车", "报价", "图片", "参数", "配置", "车型", "品牌"}
             and not re.match(r'^\d+款$', p)]
    if not parts:
        return ""
    # 优先：中英混合段（车系一般含英文型号/数字，如"X70 PLUS"、"汉EV"、"ID.6"）
    result = ""
    for p in parts:
        if re.search(r'[A-Za-z]', p) and re.search(r'[\u4e00-\u9fa5]', p):
            result = p
            break
    if not result:
        # 回落：2 段以上时返回第 2 段（典型 brand_series 结构）
        result = parts[1] if len(parts) >= 2 else parts[0]
    # 去掉易车标题常带的尾缀
    for suffix in ("配置", "报价", "参数", "车型"):
        if result.endswith(suffix):
            result = result[:-len(suffix)]
    return result.strip()

def detect_blocker(html, final_url, title):
    # 返回一段人类能看的原因字符串；None 表示没检测到已知阻断。
    if not html or len(html) < 500:
        return f"页面内容过短 (body={len(html) if html else 0} bytes)"
    for m in CAPTCHA_MARKERS:
        if m in html:
            return f"腾讯 WAF 验证码拦截（检测到 `{m}`）——IP 被风控，换代理或换 IP 再试"
    low = html.lower()
    if "access denied" in low or "forbidden" in low:
        return "服务器返回 Access Denied / Forbidden"
    if not title:
        return "页面 title 为空（可能被跳转到反爬页）"
    return None

def scrape(url, proxy_server=None):
    # 核心修复: 必须在任何打印语句或 API 监听之前设置 stdout 的编码
    sys.stdout.reconfigure(encoding='utf-8', errors='ignore')

    original_url = url
    # 不再预处理 URL：易车服务端会根据 /m{id}/peizhi/ 返回单款数据，
    # /peizhi/ 返回全系列。我们尊重用户给的 URL，不替他做决定。
    # （normalize_yiche_url 函数保留，仅作未来需要时的工具）
    api_data = None
    api_hits = []  # 记录所有命中的接口，方便诊断

    def handle_response(response):
        nonlocal api_data
        u = response.url
        if "config/getconfig" in u and response.status == 200:
            try:
                data = response.json()
                data_section = data.get("data", {}) if isinstance(data.get("data"), dict) else {}
                api_hits.append({
                    "url": u[:200],
                    "top_keys": list(data.keys()) if isinstance(data, dict) else None,
                    "data_keys": list(data_section.keys()) if data_section else None,
                    "has_carList": "carList" in data_section,
                    "car_count": len(data_section.get("carList", [])) if data_section else 0,
                })
                if data and "data" in data and "carList" in data["data"]:
                    api_data = data
            except Exception as e:
                api_hits.append({"url": u[:200], "parse_error": str(e)})

    diag = {
        "original_url": original_url,
        "scraped_url": url,  # 现在始终 == original_url；保留字段兼容诊断面板
        "proxy_used": bool(proxy_server),
    }

    try:
        with sync_playwright() as p:
            launch_kwargs = {
                "headless": True,
                "args": [
                    '--disable-blink-features=AutomationControlled',
                    '--no-sandbox',
                    '--disable-setuid-sandbox',
                    '--disable-dev-shm-usage',
                    '--disable-infobars',
                    '--no-first-run',
                    '--no-default-browser-check',
                    '--disable-features=IsolateOrigins,site-per-process',
                    '--lang=zh-CN,zh',
                ],
            }
            if proxy_server:
                launch_kwargs["proxy"] = {"server": proxy_server}
            browser = p.chromium.launch(**launch_kwargs)

            # 持久化 cookies/storage：每次抓取复用同一份浏览器数据。
            # 第一次访问时 WAF 可能仍弹验证码，但只要一次成功通过（自动或人工），
            # 后续再访问会自动带上 cookie 让 WAF 把你当"熟客"，减少被拦概率。
            storage_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".yiche_storage.json")
            context_kwargs = {
                "user_agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) Version/17.3 Safari/605.1.15",
                "viewport": {'width': 1920, 'height': 1080},
                "locale": "zh-CN",
                "timezone_id": "Asia/Shanghai",
                "extra_http_headers": {
                    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                },
            }
            if os.path.exists(storage_path):
                try:
                    context_kwargs["storage_state"] = storage_path
                except Exception:
                    pass
            context = browser.new_context(**context_kwargs)

            # 反自动化检测：这些是常见 WAF（包括腾讯 WAF）在 JS 层检查的点位。
            context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
                Object.defineProperty(navigator, 'languages', {get: () => ['zh-CN', 'zh', 'en']});
                Object.defineProperty(navigator, 'plugins', {get: () => [
                    {name: 'PDF Viewer', filename: 'internal-pdf-viewer'},
                    {name: 'Chrome PDF Viewer', filename: 'internal-pdf-viewer'},
                    {name: 'Native Client', filename: 'internal-nacl-plugin'},
                ]});
                Object.defineProperty(navigator, 'platform', {get: () => 'MacIntel'});
                window.chrome = { runtime: {}, loadTimes: function(){}, csi: function(){} };
                const origQuery = window.navigator.permissions && window.navigator.permissions.query;
                if (origQuery) {
                    window.navigator.permissions.query = (p) =>
                        p.name === 'notifications'
                            ? Promise.resolve({state: Notification.permission})
                            : origQuery(p);
                }
                // WebGL 厂商伪装
                const getParameter = WebGLRenderingContext.prototype.getParameter;
                WebGLRenderingContext.prototype.getParameter = function(p) {
                    if (p === 37445) return 'Intel Inc.';
                    if (p === 37446) return 'Intel Iris OpenGL Engine';
                    return getParameter.apply(this, arguments);
                };
            """)

            page = context.new_page()
            page.on("response", handle_response)

            page.goto(url, timeout=60000)

            try:
                page.wait_for_selector(".param-table", state="attached", timeout=15000)
            except: pass

            for _ in range(3):
                page.evaluate("window.scrollBy(0, 1000)")
                page.wait_for_timeout(1000)
                if api_data: break

            if not api_data:
                page.wait_for_timeout(3000)

            content = page.content()
            diag["final_url"] = page.url
            diag["page_title"] = page.title()
            diag["series_from_title"] = extract_series_from_title(diag["page_title"])
            diag["body_length"] = len(content)
            diag["api_hits"] = api_hits

            # 成功抓到 API 数据时保存 storage_state，下次直接复用 cookies/localStorage 绕 WAF 初次挑战
            if api_data:
                try:
                    context.storage_state(path=storage_path)
                    diag["storage_saved"] = True
                except Exception as e:
                    diag["storage_save_error"] = str(e)

            browser.close()

        blocker = detect_blocker(content, diag["final_url"], diag["page_title"])
        if blocker:
            diag["blocker"] = blocker

        # --- 输出 ---
        # 先输出诊断 block（不管成功失败都输出），方便排查
        print("DIAG_START")
        print(json.dumps(diag, ensure_ascii=False))
        print("DIAG_END")

        if api_data:
            print("JSON_START")
            print(json.dumps(api_data, ensure_ascii=False))
        elif blocker:
            # 被阻断时，不输出 HTML（省流且避免下游把验证码当正文解析）
            print("BLOCKED_START")
            print(blocker)
        else:
            # 未阻断但也没 API，输出 HTML 给 BeautifulSoup 兜底
            print("HTML_START")
            print(content)

    except Exception as e:
        diag["exception"] = str(e)
        print("DIAG_START")
        print(json.dumps(diag, ensure_ascii=False))
        print("DIAG_END")
        print(f"ERROR: {str(e)}")

if __name__ == "__main__":
    if len(sys.argv) > 1:
        target_url = sys.argv[1]
        proxy_arg = sys.argv[2] if len(sys.argv) > 2 else None
        scrape(target_url, proxy_arg)
    else:
        print("ERROR: No URL provided")

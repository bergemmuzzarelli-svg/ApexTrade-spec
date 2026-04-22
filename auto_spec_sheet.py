import streamlit as st
import json
import re
import subprocess
import sys
import math
import time
import os
import base64
import requests
import pandas as pd
from concurrent.futures import ThreadPoolExecutor
from bs4 import BeautifulSoup
from deep_translator import GoogleTranslator
from jinja2 import Template
from urllib.parse import quote


class DeepSeekTranslator:
    # 放一个和 deep_translator.GoogleTranslator 一样的 translate(text) 接口，方便直接替换。
    # 走 LLM 做汽车术语翻译，比机翻拼音/字面翻准得多，且国内直连不用 VPN。
    LANGUAGE_NAMES = {"en": "English", "fr": "French", "es": "Spanish"}
    ENDPOINT = "https://api.deepseek.com/v1/chat/completions"

    def __init__(self, api_key, target_language="en"):
        self.api_key = api_key
        self.target_name = self.LANGUAGE_NAMES.get(target_language, "English")
        self.session = requests.Session()
        self.session.headers.update({
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        })
        self.system_prompt = (
            f"You are a professional Chinese-to-{self.target_name} translator for "
            "automotive export specification sheets. "
            "Translation rules: "
            "(1) Use standard industry terminology (e.g., 前置前驱→FWD, 多连杆→Multi-link, 涡轮增压→Turbocharged, 适时四驱→On-demand 4WD). "
            "(2) Preserve ALL numbers, units, measurements, and Chinese price notation (元, 万元, 万) EXACTLY — do not translate or convert (e.g., '7000元' stays '7000元'). "
            "(3) Keep Chinese car brand names in their official international form (BYD, Chery, Jetour, NIO, Geely, GWM, Zeekr, etc.). "
            "(4) Preserve ● (standard) and ○ (optional) markers at the exact same position in output. "
            "(5) DO NOT add the word 'Optional' or equivalent after ○ — the symbol alone conveys 'optional'. "
            "(6) Preserve newlines (\\n) and the line structure of the input exactly. "
            "(7) Keep the output concise — it's a spec-table cell, not a sentence. "
            "(8) Return ONLY the translation. No quotes, no explanation, no markdown, no leading/trailing whitespace."
        )

    @staticmethod
    def _strip_marker(text):
        # 返回 (marker, body)。标记只可能是 "● " / "○ " / 纯 "●" / 纯 "○"。
        # 由客户端控制再加回去，不让 LLM 自己处理——LLM 经常把 ○ 翻成 "Optional"、丢 ●/元。
        if not text: return "", text
        if text in ("●", "○"): return text, ""
        if text.startswith("● "): return "● ", text[2:]
        if text.startswith("○ "): return "○ ", text[2:]
        return "", text

    def translate(self, text):
        if not text or not text.strip():
            return text
        marker, body = self._strip_marker(text)
        if not body:
            return marker  # 纯标记，无须翻译
        if not re.search(r'[\u4e00-\u9fa5]', body):
            return f"{marker}{body}" if marker else body  # 无中文，不调 LLM
        try:
            resp = self.session.post(
                self.ENDPOINT,
                json={
                    "model": "deepseek-chat",
                    "messages": [
                        {"role": "system", "content": self.system_prompt},
                        {"role": "user", "content": body},
                    ],
                    "temperature": 0.1,
                    "max_tokens": 200,
                },
                timeout=30,
            )
            resp.raise_for_status()
            translated = resp.json()["choices"][0]["message"]["content"].strip()
            return f"{marker}{translated}" if marker else translated
        except Exception:
            return text

    def bulk_translate(self, texts, batch_size=30, max_workers=5):
        # 一次 prompt 翻一整个 batch，返回 JSON 数组。比单条调快 5-10 倍。
        # 关键：所有 ●/○ 标记 + 无中文项在此函数里完全跳过 LLM，保证标记不丢、数字不乱。
        if not texts:
            return {}
        unique = list(dict.fromkeys(str(t) for t in texts))

        # 第一遍：剥标记，挑出真正需要送 LLM 的纯中文 body
        marker_map = {}  # orig → (marker, body)
        to_translate = []
        seen_body = set()
        for orig in unique:
            marker, body = self._strip_marker(orig)
            marker_map[orig] = (marker, body)
            if body and re.search(r'[\u4e00-\u9fa5]', body) and body not in seen_body:
                seen_body.add(body)
                to_translate.append(body)

        body_translations = {}
        if to_translate:
            batches = [to_translate[i:i+batch_size] for i in range(0, len(to_translate), batch_size)]

            def translate_batch(batch):
                user_prompt = (
                    "Translate each Chinese item in the JSON array below. "
                    "CRITICAL: preserve ALL numbers, units, and Chinese currency (元, 万元, 万) EXACTLY. "
                    "Do NOT output 'Optional' or equivalent — this tool adds standard/optional markers itself. "
                    "Return ONLY a JSON object {\"translations\": [...]} with the SAME length and ORDER as input. "
                    "Do not merge, split, or reorder.\n\n"
                    f"Items: {json.dumps(batch, ensure_ascii=False)}"
                )
                try:
                    r = self.session.post(
                        self.ENDPOINT,
                        json={
                            "model": "deepseek-chat",
                            "messages": [
                                {"role": "system", "content": self.system_prompt},
                                {"role": "user", "content": user_prompt},
                            ],
                            "temperature": 0.1,
                            "response_format": {"type": "json_object"},
                            "max_tokens": 4000,
                        },
                        timeout=90,
                    )
                    r.raise_for_status()
                    raw = r.json()["choices"][0]["message"]["content"]
                    parsed = json.loads(raw)
                    arr = parsed.get("translations") if isinstance(parsed, dict) else None
                    if not isinstance(arr, list) or len(arr) != len(batch):
                        return None
                    return dict(zip(batch, (str(x).strip() for x in arr)))
                except Exception:
                    return None

            with ThreadPoolExecutor(max_workers=max_workers) as ex:
                for batch, partial in zip(batches, ex.map(translate_batch, batches)):
                    if partial is None:
                        for t in batch:
                            body_translations[t] = self.translate(t)  # 回退逐条
                    else:
                        body_translations.update(partial)

        # 第二遍：把标记加回去
        result = {}
        for orig, (marker, body) in marker_map.items():
            if not body:
                result[orig] = marker  # 纯 ● / 纯 ○
            elif body in body_translations:
                result[orig] = f"{marker}{body_translations[body]}"
            else:
                # 无中文 body / LLM 漏翻 → 保留 body 原文，仍挂上 marker
                result[orig] = f"{marker}{body}"
        return result

# ==========================================
# 🏷️ Chinese Car Brand → Official International Name
# ==========================================
BRAND_DICT = {
    "捷途": "Jetour",
    "奇瑞": "Chery",
    "比亚迪": "BYD",
    "吉利": "Geely",
    "长城": "GWM",
    "哈弗": "Haval",
    "坦克": "Tank",
    "欧拉": "ORA",
    "魏牌": "WEY",
    "长安": "Changan",
    "深蓝": "Deepal",
    "启源": "Qiyuan",
    "红旗": "Hongqi",
    "奔腾": "Bestune",
    "荣威": "Roewe",
    "名爵": "MG",
    "五菱": "Wuling",
    "宝骏": "Baojun",
    "广汽": "GAC",
    "传祺": "Trumpchi",
    "埃安": "Aion",
    "昊铂": "Hyptec",
    "蔚来": "NIO",
    "小鹏": "XPeng",
    "理想": "Li Auto",
    "零跑": "Leapmotor",
    "哪吒": "Neta",
    "极氪": "Zeekr",
    "领克": "Lynk & Co",
    "极越": "Jiyue",
    "智己": "IM Motors",
    "飞凡": "R Auto",
    "方程豹": "Fangchengbao",
    "仰望": "Yangwang",
    "腾势": "Denza",
    "问界": "AITO",
    "智界": "Luxeed",
    "享界": "Stelato",
    "启辰": "Venucia",
    "东风": "Dongfeng",
    "风行": "Forthing",
    "风神": "Aeolus",
    "岚图": "Voyah",
    "猛士": "Mengshi",
    "日产": "Nissan",
    "丰田": "Toyota",
    "本田": "Honda",
    "大众": "Volkswagen",
    "奥迪": "Audi",
    "宝马": "BMW",
    "奔驰": "Mercedes-Benz",
}

# ==========================================
# 📚 Local Automotive Dictionary
# ==========================================
AUTO_DICT = {
    "厂商指导价": "MSRP", "厂商": "Manufacturer", "级别": "Class", "能源类型": "Energy Type",
    "上市时间": "Launch Date", "最大功率": "Max Power", "最大扭矩": "Max Torque",
    "发动机": "Engine", "变速箱": "Transmission", "长*宽*高": "L*W*H", "车身结构": "Body Style",
    "最高车速": "Max Speed", "官方0-100km/h加速": "0-100km/h Accel", "实测0-100km/h加速": "0-100km/h (Tested)",
    "整车质保": "Vehicle Warranty", "首任车主质保政策": "First Owner Warranty",
    "环保标准": "Emission Std", "国VI": "China VI", "国六": "China VI", "国V": "China V", "国6": "China VI",
    "排量": "Displacement", "进气形式": "Intake", "气缸数": "Cylinders",
    "涡轮增压": "Turbo", "自然吸气": "NA", "双离合": "DCT", "手自一体": "AT", "无级变速": "CVT", "固定齿比": "Fixed Gear",
    "前置前驱": "FWD", "前置四驱": "AWD/4WD", "后置后驱": "RWD", "适时四驱": "Real-time 4WD",
    "麦弗逊": "McPherson", "多连杆": "Multi-link", "双叉臂": "Double Wishbone",
    "磷酸铁锂": "LFP", "三元锂": "NMC", "纯电续航": "Range", "CLTC纯电续航": "CLTC Range",
    "快充时间": "Fast Charge Time", "慢充时间": "Slow Charge Time", "快充": "DC Charge", "慢充": "AC Charge",
    "对外放电": "V2L", "最大对外放电功率": "V2L Power",
    "前制动器": "Front Brake", "后制动器": "Rear Brake", "驻车制动": "Parking Brake",
    "通风盘式": "Ventilated Disc", "电子驻车": "EPB",
    "并线辅助": "BSD (Blind Spot)", "车道偏离预警": "LDW", "车道保持": "LKA", "主动刹车": "AEB",
    "360度全景影像": "360 Camera", "全速自适应巡航": "Full-speed ACC", "自动驻车": "Auto Hold", "上坡辅助": "HAC",
    "全景天窗": "Panoramic Sunroof", "电动天窗": "Electric Sunroof", "无钥匙进入": "Keyless Entry",
    "真皮": "Leather", "仿皮": "Faux Leather", "全液晶仪表盘": "Full LCD Cluster",
    "中控彩色液晶屏": "Center Screen", "LED日间行车灯": "LED DRL", "自动头灯": "Auto Headlights",
    "自动空调": "Auto AC", "后座出风口": "Rear Vents", "双温区": "Dual-zone",
    "WLTC纯电续航": "WLTC Range", "NEDC纯电续航": "NEDC Range"
}

LANGUAGE_CONFIGS = {
    "英语": {
        "code": "en",
        "series_label": "车系英文名 (表头)",
        "optional": "Optional",
        "template": {
            "html_lang": "en",
            "parameter": "Parameter",
            "quotation": "Quotation"
        }
    },
    "法语": {
        "code": "fr",
        "series_label": "车系法语名 (表头)",
        "optional": "En option",
        "template": {
            "html_lang": "fr",
            "parameter": "Paramètre",
            "quotation": "Devis"
        }
    },
    "西班牙语": {
        "code": "es",
        "series_label": "车系西班牙语名 (表头)",
        "optional": "Opcional",
        "template": {
            "html_lang": "es",
            "parameter": "Parámetro",
            "quotation": "Cotización"
        }
    }
}

LANGUAGE_CONFIGS_BY_CODE = {cfg["code"]: cfg for cfg in LANGUAGE_CONFIGS.values()}

BRAND = {
    "company_name": "Apex Trade",
    "page_title": "Apex Trade Spec Studio",
    "app_title": "🚘 Apex Trade 配置表生成器",
    "tagline": "Global Vehicle Configuration Matrix",
    "contact_title": "Apex Trade Sales Team",
    "contact_phone": "+86 18687779757",
    "contact_subtitle": "Scan WeChat or WhatsApp QR to connect",
    "download_name": "apex_trade_spec_sheet.html",
    "wechat_paths": ["apex_wechat.png"],
    "whatsapp_paths": ["apex_whatsapp.png"],
}

THEME = {
    "page_bg": "#eef2ff",
    "text": "#1f2937",
    "panel_bg": "#ffffff",
    "panel_border": "#2563eb",
    "panel_shadow": "rgba(15, 23, 42, 0.14)",
    "header_bg": "#0f172a",
    "header_border": "#1e293b",
    "header_text": "#ffffff",
    "header_subtext": "#94a3b8",
    "contact_accent": "#38bdf8",
    "contact_subtext": "#cbd5e1",
    "table_border": "#dbe3f0",
    "label_bg": "#f8fafc",
    "label_text": "#334155",
    "sticky_divider": "#cbd5e1",
    "model_header_bg": "#dbeafe",
    "model_header_text": "#0f172a",
    "section_bg": "#1e3a8a",
    "section_text": "#eff6ff",
    "diff_bg": "#eff6ff",
    "diff_text": "#1d4ed8",
    "quote_text": "#c2410c",
    "optional_text": "#f59e0b",
    "dark_cell_bg": "#172033",
    "watermark_fill": "rgba(37, 99, 235, 0.07)",
}

st.set_page_config(page_title=BRAND["page_title"], page_icon="🧾", layout="wide")

# Initialize Session State
if 'step' not in st.session_state: st.session_state.step = 1
if 'raw_data' not in st.session_state: st.session_state.raw_data = None
if 'processed_data' not in st.session_state: st.session_state.processed_data = None
if 'suggested_series' not in st.session_state: st.session_state.suggested_series = ""
if 'debug_logs' not in st.session_state: st.session_state.debug_logs = []
if 'output_language' not in st.session_state: st.session_state.output_language = "英语"
if 'suggested_series_language' not in st.session_state: st.session_state.suggested_series_language = "英语"
if 'car_series_name' not in st.session_state: st.session_state.car_series_name = ""
if 'last_selected_models' not in st.session_state: st.session_state.last_selected_models = []
if 'last_quotes_map' not in st.session_state: st.session_state.last_quotes_map = {}
if 'processed_data_language' not in st.session_state: st.session_state.processed_data_language = ""
if 'last_diag' not in st.session_state: st.session_state.last_diag = None


def extract_yiche_car_id(url):
    # 从易车 URL 抽出 m{id}，没有返回 None。
    m = re.search(r'/m(\d+)/', url or '')
    return m.group(1) if m else None


def filter_raw_to_car_id(raw, target_id):
    # 把 car_ids / models / 每条 spec 的 row_values 同步过滤到 target_id 对应的那一列。
    # 找不到就原样返回 + False（调用方可据此给警告）。
    car_ids = raw.get("car_ids") or []
    if not car_ids or not target_id:
        return raw, False
    try:
        idx = car_ids.index(str(target_id))
    except ValueError:
        return raw, False
    filtered = {
        "series_name": raw.get("series_name", ""),
        "models": [raw["models"][idx]],
        "car_ids": [car_ids[idx]],
        "specs": [
            {
                "section": r["section"],
                "label": r["label"],
                "row_values": [r["row_values"][idx]] if idx < len(r.get("row_values", [])) else ["-"],
            }
            for r in raw.get("specs", [])
        ],
    }
    return filtered, True


def build_series_suggestion(raw_data, tool):
    # 车系名来源优先级：
    #   1. scraper 从 <title> 解析的 series_from_title（最可靠）
    #   2. API 返回的 serialName（raw_data['series_name']）
    #   3. HTML 面包屑（parse_html_data 兜底）
    # 不再用车型名兜底——那只会把"冠军版 1.5T PRO"翻成 series，完全错。
    diag = st.session_state.get('last_diag') or {}
    detected_series = (diag.get('series_from_title') or '').strip() or raw_data.get('series_name', '').strip()

    if not detected_series:
        tool.log("⚠️ 没能从 title / API / 面包屑里拿到车系名，请手动填写")
        return ""

    detected_series = tool.clean_name_string(detected_series)
    detected_series = re.sub(r'^\s*[\d\.]+[wW万]?\s*', '', detected_series)

    translated_series = tool.translate_text(detected_series).strip()
    translated_series = tool.clean_name_string(translated_series)

    tool.log(f"Series: '{detected_series}' -> '{translated_series}'")
    return translated_series


def _space_before_price(s):
    # 中文和数字直接相连时插空格：
    #   "通风7000元" → "通风 7000元"
    #   "加热3300"  → "加热 3300"
    #   "选配22400元" → "选配 22400元"
    # 不动纯字母数字组合（"2.0L"、"LED"、"4749*1900"）。
    return re.sub(r'([\u4e00-\u9fa5])(\d)', r'\1 \2', s)


def normalize_compound_value(s):
    """
    把 Yiche 一个单元格里的复合值（多个 ●/○ + 价格）拆成标准多行形式：
      "●加热○通风7000元"  → "●加热\n○通风 7000元"
      "选配 2400元"       → "○ 2400元"            (选配 = ○)
      "选装22400元"       → "○ 22400元"
      "2.0L 涡轮"         → "2.0L 涡轮"           (没有标记，保留原样)
    返回的字符串用 \n 分隔每一项，渲染时转成 <br>。
    """
    if s is None: return "-"
    s = str(s).strip()
    if not s or s in ("-", "●", "○"):
        return s or "-"

    # "选配"/"选装" 无标记时转为 ○ 前缀，保证和其他选装项渲染一致
    if not re.search(r'[●○]', s):
        s = re.sub(r'^\s*选[配装]\s*', '○ ', s)

    if re.search(r'[●○]', s):
        # 按 ●/○ 切分，保留分隔符
        tokens = re.split(r'(●|○)', s)
        items = []
        i = 0
        if tokens and tokens[0].strip():
            items.append(_space_before_price(tokens[0].strip()))
            i = 1
        while i < len(tokens):
            if tokens[i] in ('●', '○'):
                marker = tokens[i]
                body = tokens[i + 1].strip() if i + 1 < len(tokens) else ""
                items.append(f"{marker} {_space_before_price(body)}" if body else marker)
                i += 2
            else:
                i += 1
        return '\n'.join(filter(None, items)) or s

    # 无标记的纯文本，只确保数字前有空格
    return _space_before_price(s)


class SpecLogic:
    def __init__(self, yiche_proxy=None, translator_proxy=None, target_language="en",
                 translator_engine="deepseek", deepseek_api_key=None):
        # 易车要国内 IP（WAF 风控），Google Translate 要海外网络 —— 必须分开走。
        # DeepSeek 走 api.deepseek.com，国内直连，不需要翻译代理。
        self.yiche_proxy = (yiche_proxy or "").strip() or None
        translator_proxy = (translator_proxy or "").strip() or None
        if translator_proxy:
            os.environ['http_proxy'] = translator_proxy
            os.environ['https_proxy'] = translator_proxy
        else:
            os.environ.pop('http_proxy', None)
            os.environ.pop('https_proxy', None)
        self.target_language = target_language
        self.language_config = LANGUAGE_CONFIGS_BY_CODE.get(target_language, LANGUAGE_CONFIGS["英语"])
        self.translator_engine = translator_engine
        if translator_engine == "deepseek" and deepseek_api_key:
            self.translator = DeepSeekTranslator(deepseek_api_key, target_language)
        else:
            self.translator = GoogleTranslator(source='auto', target=target_language)
        self.cache = {}

    def log(self, message):
        st.session_state.debug_logs.append(message)
        print(message)

    def fetch_url(self, url):
        command = [sys.executable, "scraper.py", url]
        if self.yiche_proxy:
            command.append(self.yiche_proxy)
        for attempt in range(2):
            try:
                result = subprocess.run(
                    command, capture_output=True, text=True, encoding='utf-8',
                    errors='ignore', check=False, timeout=100
                )
                output = result.stdout.strip()
                if result.stderr.strip():
                    self.log(f"⚠️ Scraper warning: {result.stderr.strip()}")

                if output.startswith("ERROR:"): raise Exception(output)
                if not output: raise Exception("Empty result")
                return output
            except Exception as e:
                if attempt == 1: raise e
                time.sleep(2)

    def extract_diag(self, content):
        # 从 scraper 输出里取出 DIAG block（JSON）。失败返回 None。
        m = re.search(r'DIAG_START\s*\n(.*?)\nDIAG_END', content, re.DOTALL)
        if not m:
            return None
        try:
            return json.loads(m.group(1))
        except Exception:
            return None

    def smart_parse(self, content):
        diag = self.extract_diag(content)
        if diag:
            st.session_state.last_diag = diag
            self.log(f"DIAG: scraped_url={diag.get('scraped_url')} body={diag.get('body_length')} title={diag.get('page_title')!r}")
            if diag.get("api_hits"):
                self.log(f"命中 {len(diag['api_hits'])} 次 config/getconfig 接口")

        if "BLOCKED_START" in content:
            reason = content.split("BLOCKED_START")[1].strip()
            raise Exception(f"🚫 抓取被阻断: {reason}")

        if "JSON_START" in content:
            self.log("✅ Detected JSON format")
            return self.parse_json_data(content.split("JSON_START")[1].strip())
        elif "HTML_START" in content:
            self.log("⚠️ Detected HTML format (fallback)")
            return self.parse_html_data(content.split("HTML_START")[1].strip())
        else:
            try: return self.parse_json_data(content)
            except: return self.parse_html_data(content)

    def parse_json_data(self, json_content):
        data = json.loads(json_content) if isinstance(json_content, str) else json_content
        yiche = data.get("data", {})

        series_name = yiche.get("serialName", "")
        self.log(f"JSON Extracted: Series={series_name}")

        car_list = yiche.get("carList", [])
        car_models = [f"{c.get('name','')} [{c.get('price','')}w]" if c.get('price') else c.get('name','') for c in car_list]
        # carId 用于按 URL 里的 m{id} 过滤到指定款式
        car_ids = [str(c.get("carId") or c.get("carid") or c.get("id") or "") for c in car_list]
        specs = []
        for cat in yiche.get("baseInfoList", []) + yiche.get("configList", []):
            for param in cat.get("list", []):
                vals = []
                for vobj in param.get("valueslist", []):
                    v = vobj.get("value", "-")
                    if v is None or v == "": v = "-"
                    if str(v) == "1": v = "●"
                    elif str(v) == "2": v = "○"  # 不再带 " Optional"，○ 符号本身就表示选配
                    else: v = normalize_compound_value(str(v))
                    vals.append(v)
                if len(vals) < len(car_models): vals.extend(["-"] * (len(car_models) - len(vals)))
                specs.append({"section": cat.get("name", "General"), "label": param.get("name", ""), "row_values": vals})

        return {"models": car_models, "specs": specs, "series_name": series_name, "car_ids": car_ids}

    def parse_html_data(self, html_content):
        soup = BeautifulSoup(html_content, 'html.parser')

        series_name = ""

        bread_crumbs = soup.select(".bread-nav a")

        if bread_crumbs and len(bread_crumbs) >= 3:
            raw_series = bread_crumbs[2].get_text(strip=True)
            series_name = re.sub(r"[（）\(\)]", "", raw_series)
            self.log(f"Breadcrumb Extracted: Series={series_name}")

        else:
            title_tag = soup.find("title")
            if title_tag:
                title_text = title_tag.get_text()
                match = re.search(r'【(.*?)配置】', title_text)
                if match:
                    series_name = match.group(1)
                    series_name = series_name.replace("品牌", "")
                    series_name = re.sub(r"[（）\(\)]", "", series_name)
                    self.log(f"Title Extracted: Series={series_name}")

        seen = set()
        models = []
        for box in soup.select(".selected-car-box"):
            if 'style' in box.attrs and 'none' in box.attrs['style']: continue
            nm = box.select_one(".car-style-info") or box.select_one(".car-name")
            pr = box.select_one(".car-price")
            if nm:
                raw = str(nm.get("title") or nm.get_text(strip=True) or "")
                clean = re.sub(r'\d+(\.\d+)?(万|元).*', '', raw).strip()
                if not clean: continue
                p_txt = pr.get_text(strip=True).replace("万", "w") if pr else ""
                uid = f"{clean}_{p_txt}"
                if uid not in seen:
                    seen.add(uid)
                    models.append(f"{clean} [{p_txt}]" if p_txt else clean)

        if not models:
            for n in soup.select(".car-style-info, .car-name"):
                c = re.sub(r'\d+(\.\d+)?(万|元).*', '', n.get_text(strip=True)).strip()
                if c and c not in seen: seen.add(c); models.append(c)

        specs = []
        curr_sec = "Basic Info"
        for row in soup.find_all("tr"):
            if "param-carInfo" in row.get("class", []) or row.find("h3"):
                curr_sec = row.get_text(strip=True) or curr_sec
                continue
            cells = row.find_all(["td", "th"])
            if not cells: continue

            label = cells[0].get_text(strip=True)

            vals = []
            for i, c in enumerate(cells[1:]):
                if i >= len(models): break
                txt = c.get_text(strip=True)
                v = txt
                if "●" in txt: v = txt.replace("●","").strip() or "●"
                elif "icon-ok" in str(c) and not v: v = "●"
                elif not v: v = "-"
                elif "○" in txt: v = txt.replace("○","").strip() or "○"
                v = v.replace("万", "w").replace("元", "")
                v = re.sub(r'\(暂无\)', '', v)
                if "选配" in v and "Optional" not in v: v = v.replace("选配", "Optional")

                if "指导价" not in label and "Price" not in label and "MSRP" not in label:
                     if re.search(r'\d+(\.\d+)?[w万]起?', v):
                         if "Range" in label or "续航" in label:
                             if 'w' in v or '万' in v:
                                 v = "-"

                vals.append(v)
            if vals: specs.append({"section": curr_sec, "label": label, "row_values": vals})

        return {"models": models, "specs": specs, "series_name": series_name, "car_ids": []}

    def translate_text(self, text):
        if not text or text in ["-", "●", "○"]: return text
        # 多行字符串按行翻译 —— LLM 处理单行更稳，避免换行/格式被弄乱。
        # normalize_compound_value 产出的 "● 加热\n○ 通风 7000元" 会逐行走过下面的逻辑。
        if isinstance(text, str) and '\n' in text:
            return '\n'.join(self.translate_text(line) for line in text.split('\n'))
        if text in self.cache: return self.cache[text]

        working_text = text
        # 品牌词典对所有语言生效（官方国际品牌名跨语言通用）。
        # 必须在 AUTO_DICT / 机翻 之前，避免"捷途"被翻成拼音 Jietu。
        for zh, intl in BRAND_DICT.items():
            if zh in working_text:
                working_text = working_text.replace(zh, intl)

        if self.target_language == "en":
            for k, v in AUTO_DICT.items():
                if k == working_text:
                    self.cache[text] = v
                    return v
                if k in working_text:
                    working_text = working_text.replace(k, v)
            if re.search(r'[\u4e00-\u9fa5]', working_text):
                try:
                    translated = self.translator.translate(working_text)
                except:
                    translated = working_text
                self.cache[text] = translated
                return translated
            self.cache[text] = working_text
            return working_text

        if "选配" in working_text:
            working_text = working_text.replace("选配", self.language_config["optional"])

        if re.search(r'[\u4e00-\u9fa5A-Za-z]', working_text):
            try:
                translated = self.translator.translate(working_text)
            except:
                translated = working_text
            self.cache[text] = translated
            return translated

        self.cache[text] = working_text
        return working_text

    def clean_name_string(self, text):
        if not text: return ""
        text = re.sub(r'\[.*?\]', '', text)
        text = re.sub(r'\d{2,4}款', '', text)
        text = re.sub(r'(\d+\.?\d*)\s*[wW万]', '', text)
        text = text.replace("起", "")
        text = re.sub(r"[（）\(\)]", "", text)
        return text.strip()

    def _prefetch_translations(self, data):
        # 仅 DeepSeek 走批量。GoogleTranslator 单条调用已经很快，没必要加 batch。
        if not isinstance(self.translator, DeepSeekTranslator):
            return
        to_translate = []
        seen = set()
        def collect(s):
            if not s: return
            s = str(s)
            if s in seen or s in self.cache: return
            if s in ("-", "●", "○"): return
            processed = s
            for zh, intl in BRAND_DICT.items():
                if zh in processed:
                    processed = processed.replace(zh, intl)
            if not re.search(r'[\u4e00-\u9fa5]', processed):
                self.cache[s] = processed
                return
            seen.add(s)
            to_translate.append((s, processed))

        def collect_multiline(s):
            # 多行字符串拆成单行去批量翻译 —— LLM 对单行更精确，cache 也更容易命中重复项
            if not s: return
            for line in str(s).split('\n'):
                collect(line.strip())

        for m in data.get('models', []):
            collect_multiline(self.clean_name_string(m))
        for r in data.get('specs', []):
            collect_multiline(r.get('section', ''))
            collect_multiline(r.get('label', ''))
            for v in r.get('row_values', []):
                collect_multiline(v)

        if not to_translate:
            return
        processed_list = [p for _, p in to_translate]
        bulk = self.translator.bulk_translate(processed_list)
        for original, processed in to_translate:
            if processed in bulk:
                self.cache[original] = bulk[processed]
        self.log(f"Prefetch: {len(to_translate)} 条中文 → 批量翻译完成 (cache 现有 {len(self.cache)} 条)")

    def batch_translate(self, data, status_func, series_name_out, quotes_map):
        status_func(f"🤖 批量预翻译 (引擎: {self.translator_engine})...")
        self._prefetch_translations(data)

        status_func("🚀 正在构建标准车型名称...")
        new_models = []
        quotes_list = []

        for m in data['models']:
            user_quote = quotes_map.get(m, "")
            quotes_list.append(user_quote)

            clean = self.clean_name_string(m)

            if series_name_out:
                translated_trim = self.translate_text(clean)
                translated_trim = self.clean_name_string(translated_trim)

                if series_name_out.lower() in translated_trim.lower():
                    pattern = re.compile(re.escape(series_name_out), re.IGNORECASE)
                    translated_trim = pattern.sub('', translated_trim).strip()

                ym = re.search(r'(\d{2})款', m)
                yr = f"20{ym.group(1)}" if ym else ""

                parts = [p for p in [yr, series_name_out, translated_trim] if p]
            else:
                full_trans = self.translate_text(clean)
                full_trans = self.clean_name_string(full_trans)

                ym = re.search(r'(\d{2})款', m)
                yr = f"20{ym.group(1)}" if ym else ""
                parts = [p for p in [yr, full_trans] if p]

            new_models.append(" ".join(parts))

        data['models'] = new_models
        data['model_quotes'] = quotes_list

        specs = data['specs']
        status_func(f"🚀 正在并发翻译 {len(specs)} 条配置...")
        def proc(r):
            source_label = r['label']
            r['section'] = self.translate_text(r['section'])
            r['label'] = self.translate_text(source_label)

            new_vals = []
            for v in r['row_values']:
                trans_v = self.translate_text(v)
                if ("续航" in source_label or "Range" in source_label) and ("w" in trans_v or "Start" in trans_v):
                     trans_v = "-"
                new_vals.append(trans_v)
            r['row_values'] = new_vals
            return r

        with ThreadPoolExecutor(max_workers=10) as ex:
            data['specs'] = list(ex.map(proc, specs))
        return data

    def render_html(self, data):
        def first_existing_path(paths):
            for path in paths:
                if os.path.exists(path):
                    return path
            return ""

        def img_b64(path):
            if os.path.exists(path):
                ext = os.path.splitext(path)[1].lower()
                mime = "image/png" if ext == ".png" else "image/jpeg"
                with open(path, "rb") as f:
                    return f"data:{mime};base64,{base64.b64encode(f.read()).decode()}"
            return ""

        wc_img = img_b64(first_existing_path(BRAND["wechat_paths"]))
        wa_img = img_b64(first_existing_path(BRAND["whatsapp_paths"]))
        watermark_svg = quote(
            f"<svg width='300' height='300' xmlns='http://www.w3.org/2000/svg'>"
            f"<text x='50%' y='50%' font-family='Arial' font-weight='900' font-size='28' "
            f"fill='{THEME['watermark_fill']}' transform='rotate(-45 150 150)' text-anchor='middle'>"
            f"{BRAND['company_name']}</text></svg>"
        )

        clean_models = []
        for m in data['models']:
             m = self.clean_name_string(m)
             clean_models.append(m)

        d_data = data.copy()
        d_data['models'] = clean_models

        labels = self.language_config["template"]
        f_specs = []
        for r in d_data['specs']:
            l = r['label'].lower()
            if any(x in l for x in ["msrp", "指导价", "price", "prix", "precio", "tarif", "pdsf"]): continue
            r['is_diff'] = len(set(r['row_values'])) > 1
            f_specs.append(r)
        d_data['specs'] = f_specs

        has_quotes = False
        if 'model_quotes' in d_data:
            for q in d_data['model_quotes']:
                if q and str(q).strip():
                    has_quotes = True
                    break

        template = """
<!DOCTYPE html>
<html lang="{{ labels.html_lang }}">
<head>
<meta charset="UTF-8">
<style>
    body {
        font-family: 'Segoe UI', Roboto, Helvetica, Arial, sans-serif;
        background: linear-gradient(180deg, {{ theme.page_bg }} 0%, #f8fbff 100%);
        margin: 0; padding: 20px;
        color: {{ theme.text }}; font-size: 13px;
    }

    .watermark-overlay {
        position: fixed;
        top: 0; left: 0; width: 100%; height: 100%;
        z-index: 9999;
        pointer-events: none;
        background-image: url("data:image/svg+xml,{{ watermark_svg }}");
        background-repeat: repeat;
    }

    .container {
        max-width: 98%; margin: 0 auto;
        background: {{ theme.panel_bg }};
        border-top: 6px solid {{ theme.panel_border }};
        box-shadow: 0 14px 36px {{ theme.panel_shadow }};
        position: relative;
        z-index: 1;
        border-radius: 18px;
        overflow: hidden;
    }

    .header {
        background: linear-gradient(135deg, {{ theme.header_bg }} 0%, #1d4ed8 100%);
        padding: 22px 30px;
        color: {{ theme.header_text }};
        display: flex;
        justify-content: space-between;
        align-items: center;
        border-bottom: 1px solid {{ theme.header_border }};
    }

    .brand-box h1 { margin: 0; font-size: 28px; font-weight: 900; letter-spacing: 1.5px; color: {{ theme.header_text }}; }
    .brand-box p { margin: 5px 0 0; font-size: 11px; color: {{ theme.header_subtext }}; text-transform: uppercase; letter-spacing: 1.4px; }

    .header-right { display: flex; align-items: center; gap: 25px; }

    .contact-info { text-align: right; }
    .contact-row { display: block; color: {{ theme.contact_accent }}; font-weight: 700; font-size: 16px; margin-bottom: 4px; }
    .contact-phone { display: block; color: {{ theme.header_text }}; font-weight: 600; font-size: 14px; margin-bottom: 4px; }
    .contact-sub { display: block; color: {{ theme.contact_subtext }}; font-size: 11px; }

    .qr-group { display: flex; gap: 15px; }
    .qr-frame {
        width: 100px; height: 100px;
        border: 4px solid rgba(255,255,255,0.28);
        border-radius: 12px;
        background: #fff;
        box-shadow: 0 8px 20px rgba(15,23,42,0.28);
        display: flex; align-items: center; justify-content: center;
    }
    .qr-frame img { width: 100%; height: 100%; object-fit: contain; display: block; }

    .table-wrapper { overflow-x: auto; width: 100%; border-top: 1px solid #e5edf8; }
    table { width: 100%; border-collapse: collapse; min-width: 1200px; }

    th, td { padding: 12px 15px; border: 1px solid {{ theme.table_border }}; text-align: center; vertical-align: middle; font-size: 13px; }

    .label-col {
        position: sticky; left: 0;
        background-color: {{ theme.label_bg }};
        width: 220px; min-width: 220px;
        text-align: left; font-weight: 600; color: {{ theme.label_text }};
        z-index: 10; border-right: 2px solid {{ theme.sticky_divider }}; padding-left: 20px;
    }

    .model-header {
        background-color: {{ theme.model_header_bg }}; color: {{ theme.model_header_text }}; font-weight: 700; font-size: 14px;
        height: 70px; position: sticky; top: 0; z-index: 20; border-bottom: 3px solid {{ theme.panel_border }}; line-height: 1.4;
    }

    .quote-row td {
        background-color: #fff;
        color: {{ theme.quote_text }};
        font-weight: 800;
        font-size: 15px;
        border-bottom: 2px solid {{ theme.panel_border }};
        padding: 15px;
    }
    .quote-row .label-col {
        background-color: #fff;
        color: {{ theme.text }};
        font-weight: 800;
        text-transform: uppercase;
    }

    .section-row td {
        background-color: {{ theme.section_bg }}; color: {{ theme.section_text }}; text-align: left; font-weight: 700;
        text-transform: uppercase; padding: 10px 20px; font-size: 14px; letter-spacing: 1px;
    }

    .diff { background-color: {{ theme.diff_bg }} !important; }
    .diff .label-col { background-color: {{ theme.diff_bg }} !important; color: {{ theme.diff_text }}; border-right: 2px solid {{ theme.panel_border }}; }

    .dot { color: {{ theme.panel_border }}; font-weight: 900; font-size: 16px; margin-right: 4px; }
    .opt { color: {{ theme.optional_text }}; font-weight: 900; font-size: 16px; margin-right: 4px; }
</style>
</head>
<body>

<div class="watermark-overlay"></div>

<div class="container">
    <div class="header">
        <div class="brand-box">
            <h1>{{ brand.company_name }}</h1>
            <p>{{ brand.tagline }}</p>
        </div>

        <div class="header-right">
            <div class="contact-info">
                <span class="contact-row">{{ brand.contact_title }}</span>
                <span class="contact-phone">{{ brand.contact_phone }}</span>
                <span class="contact-sub">{{ brand.contact_subtitle }}</span>
            </div>
            <div class="qr-group">
                {% if wechat_img %}
                <div class="qr-frame">
                    <img src="{{ wechat_img }}" alt="WeChat">
                </div>
                {% endif %}
                {% if whatsapp_img %}
                <div class="qr-frame">
                    <img src="{{ whatsapp_img }}" alt="WhatsApp">
                </div>
                {% endif %}
            </div>
        </div>
    </div>

    <div class="table-wrapper">
        <table>
            <thead>
                <tr>
                    <th class="label-col" style="background:{{ theme.dark_cell_bg }}; color:#fff;">{{ labels.parameter }}</th>
                    {% for model in data.models %}
                    <th class="model-header">{{ model }}</th>
                    {% endfor %}
                </tr>
            </thead>
            <tbody>
                {% if has_quotes %}
                <tr class="quote-row">
                    <td class="label-col">{{ labels.quotation }}</td>
                    {% for quote in data.model_quotes %}
                    <td>{{ quote }}</td>
                    {% endfor %}
                </tr>
                {% endif %}

                {% set ns = namespace(current_sec = "") %}
                {% for row in data.specs %}
                    {% if row.section != ns.current_sec %}
                        <tr class="section-row"><td colspan="{{ data.models|length + 1 }}">{{ row.section }}</td></tr>
                        {% set ns.current_sec = row.section %}
                    {% endif %}
                    <tr class="{{ 'diff' if row.is_diff else '' }}">
                        <td class="label-col">{{ row.label }}</td>
                        {% for val in row['row_values'] %}
                        <td>
                            {%- set lines = (val|string).split('\n') -%}
                            {%- for line in lines -%}
                                {%- if not loop.first %}<br>{% endif -%}
                                {%- set stripped = line.strip() -%}
                                {%- if stripped == "●" -%}<span class="dot">●</span>
                                {%- elif stripped == "○" -%}<span class="opt">○</span>
                                {%- elif stripped.startswith("● ") -%}<span class="dot">●</span>{{ stripped[1:] }}
                                {%- elif stripped.startswith("●") -%}<span class="dot">●</span> {{ stripped[1:] }}
                                {%- elif stripped.startswith("○ ") -%}<span class="opt">○</span>{{ stripped[1:] }}
                                {%- elif stripped.startswith("○") -%}<span class="opt">○</span> {{ stripped[1:] }}
                                {%- else -%}{{ stripped }}
                                {%- endif -%}
                            {%- endfor -%}
                        </td>
                        {% endfor %}
                    </tr>
                {% endfor %}
            </tbody>
        </table>
    </div>
</div>
</body>
</html>
        """
        return Template(template).render(
            data=d_data,
            wechat_img=wc_img,
            whatsapp_img=wa_img,
            has_quotes=has_quotes,
            brand=BRAND,
            theme=THEME,
            labels=labels,
            watermark_svg=watermark_svg,
        )


def build_live_editor(html, download_name):
    html_json = json.dumps(html)
    name_json = json.dumps(download_name)
    return f"""
<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="UTF-8">
<style>
    * {{ box-sizing: border-box; }}
    body {{
        margin: 0;
        font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
        background: #f8fafc;
        color: #0f172a;
    }}
    .toolbar {{
        position: sticky;
        top: 0;
        z-index: 10;
        display: flex;
        align-items: center;
        gap: 12px;
        padding: 14px 16px;
        background: rgba(15, 23, 42, 0.96);
        border-bottom: 1px solid rgba(148, 163, 184, 0.28);
    }}
    .toolbar button {{
        border: 0;
        border-radius: 10px;
        padding: 10px 14px;
        font-size: 14px;
        font-weight: 700;
        cursor: pointer;
    }}
    .primary {{ background: #2563eb; color: #fff; }}
    .secondary {{ background: #e2e8f0; color: #0f172a; }}
    .hint {{ color: #cbd5e1; font-size: 13px; }}
    iframe {{
        width: 100%;
        height: 980px;
        border: 0;
        background: #fff;
    }}
</style>
</head>
<body>
    <div class="toolbar">
        <button class="primary" id="downloadBtn">下载当前 HTML</button>
        <button class="secondary" id="toggleEditBtn">关闭编辑</button>
        <button class="secondary" id="resetBtn">恢复原稿</button>
        <span class="hint">直接在下方预览中点击文字或表格内容即可修改，然后下载当前版本</span>
    </div>
    <iframe id="previewFrame"></iframe>
<script>
    const originalHtml = {html_json};
    const downloadName = {name_json};
    const frame = document.getElementById('previewFrame');
    const toggleEditBtn = document.getElementById('toggleEditBtn');
    let editable = true;

    function injectEditorStyle(doc) {{
        if (doc.getElementById('apex-live-editor-style')) return;
        const style = doc.createElement('style');
        style.id = 'apex-live-editor-style';
        style.textContent = `
            * {{
                caret-color: #2563eb !important;
            }}
            *:focus {{
                outline: 2px dashed rgba(37, 99, 235, 0.75) !important;
                outline-offset: 2px !important;
            }}
            ::selection {{
                background: rgba(56, 189, 248, 0.35);
            }}
        `;
        doc.head.appendChild(style);
    }}

    function applyEditableState() {{
        const doc = frame.contentDocument;
        if (!doc) return;
        injectEditorStyle(doc);
        doc.designMode = editable ? 'on' : 'off';
        toggleEditBtn.textContent = editable ? '关闭编辑' : '开启编辑';
    }}

    function loadHtml(html) {{
        frame.srcdoc = html;
    }}

    frame.addEventListener('load', () => {{
        setTimeout(applyEditableState, 60);
    }});

    document.getElementById('toggleEditBtn').addEventListener('click', () => {{
        editable = !editable;
        applyEditableState();
    }});

    document.getElementById('resetBtn').addEventListener('click', () => {{
        editable = true;
        loadHtml(originalHtml);
    }});

    document.getElementById('downloadBtn').addEventListener('click', () => {{
        const doc = frame.contentDocument;
        if (!doc) return;
        const finalHtml = '<!DOCTYPE html>\\n' + doc.documentElement.outerHTML;
        const blob = new Blob([finalHtml], {{ type: 'text/html;charset=utf-8' }});
        const url = URL.createObjectURL(blob);
        const link = document.createElement('a');
        link.href = url;
        link.download = downloadName;
        document.body.appendChild(link);
        link.click();
        link.remove();
        URL.revokeObjectURL(url);
    }});

    loadHtml(originalHtml);
</script>
</body>
</html>
    """


def load_deepseek_key():
    # 本地优先读 .streamlit/secrets.toml，Render/线上读环境变量。
    try:
        key = st.secrets.get("DEEPSEEK_API_KEY")
        if key: return key
    except Exception:
        pass
    return os.environ.get("DEEPSEEK_API_KEY")


def render_diag_panel():
    d = st.session_state.get("last_diag")
    if not d:
        st.caption("（没有诊断信息——可能是 scraper 进程还没输出 DIAG block）")
        return
    c1, c2 = st.columns(2)
    with c1:
        st.metric("Body 字节数", d.get("body_length", 0))
        st.metric("config/getconfig 接口命中", len(d.get("api_hits", [])))
    with c2:
        st.text(f"Final URL: {d.get('final_url', '-')}")
        st.text(f"Page Title: {d.get('page_title', '-') or '(空)'}")
        if d.get("series_from_title"):
            st.text(f"Series from Title: {d['series_from_title']}")
    if d.get("blocker"):
        st.error(f"🚫 {d['blocker']}")
    if d.get("exception"):
        st.error(f"Scraper 异常: {d['exception']}")
    if d.get("api_hits"):
        st.markdown("**API 命中明细：**")
        st.json(d["api_hits"])


# ================= UI =================
with st.sidebar:
    st.header("⚙️ Apex Trade 设置")
    output_language = st.selectbox("输出语言", list(LANGUAGE_CONFIGS.keys()), key="output_language")

    translator_engine_label = st.selectbox(
        "翻译引擎",
        ["DeepSeek (LLM, 国内直连)", "Google Translate (免费, 需海外网络)"],
        help="DeepSeek 走 LLM，汽车术语更地道，国内直连无需代理。需要在 secrets.toml 或环境变量里配 DEEPSEEK_API_KEY",
    )
    translator_engine = "deepseek" if "DeepSeek" in translator_engine_label else "google"
    deepseek_api_key = load_deepseek_key() if translator_engine == "deepseek" else None

    if translator_engine == "deepseek":
        if deepseek_api_key:
            st.success(f"🔑 DeepSeek Key 已加载 (sk-...{deepseek_api_key[-4:]})")
        else:
            st.error("❌ 未找到 DEEPSEEK_API_KEY\n本地填 .streamlit/secrets.toml\n线上填 Render 环境变量")

    yiche_proxy = st.text_input(
        "🇨🇳 易车代理（国内 IP）",
        help="易车被腾讯 WAF 风控，需国内代理绕开。格式: http://host:port / socks5://host:port",
    )
    translator_proxy = st.text_input(
        "🌐 翻译代理（海外网络，仅 Google Translate 用）",
        help="DeepSeek 不需要这个字段。Google Translate 需要海外网络时填。",
        disabled=(translator_engine == "deepseek"),
    )

    debug_mode = st.checkbox("🐞 显示调试信息 (Debug)", value=False)

    if st.button("🔄 重置"):
        st.session_state.step = 1
        st.session_state.raw_data = None
        st.session_state.processed_data = None
        st.session_state.suggested_series = ""
        st.session_state.car_series_name = ""
        st.session_state.last_selected_models = []
        st.session_state.last_quotes_map = {}
        st.session_state.processed_data_language = ""
        st.session_state.debug_logs = []
        st.session_state.last_diag = None
        st.rerun()

    if debug_mode and st.session_state.debug_logs:
        st.markdown("### Debug Logs")
        for log in st.session_state.debug_logs:
            st.text(log)

st.title(BRAND["app_title"])
language_config = LANGUAGE_CONFIGS[st.session_state.output_language]


if st.session_state.step == 1:
    url = st.text_input("🔗 易车网址", "https://car.yiche.com/songplusdm/peizhi/")
    if st.button("🚀 抓取", type="primary"):
        if not url: st.error("输入网址")
        else:
            with st.spinner("⏳ Fetching..."):
                try:
                    tool = SpecLogic(yiche_proxy, translator_proxy, target_language=language_config["code"], translator_engine=translator_engine, deepseek_api_key=deepseek_api_key)
                    st.session_state.debug_logs = []
                    st.session_state.last_diag = None
                    raw = tool.smart_parse(tool.fetch_url(url))

                    # URL 指向单款 /m{id}/ 但服务端返回多款时，按 carId 兜底过滤
                    target_car_id = extract_yiche_car_id(url)
                    if target_car_id and len(raw.get("models", [])) > 1:
                        raw, matched = filter_raw_to_car_id(raw, target_car_id)
                        if matched:
                            st.info(f"🎯 URL 指向单款 (carId={target_car_id})，客户端兜底过滤到这一款：**{raw['models'][0]}**")

                    st.session_state.raw_data = raw

                    if not st.session_state.raw_data['models']:
                        d = st.session_state.get("last_diag") or {}
                        reason = d.get("blocker") or "HTML 页面解析完但没找到车型块 (.selected-car-box) 和 API 数据——可能页面结构变了或被跳转"
                        st.error(f"🚫 抓不到车型数据：{reason}")
                        with st.expander("🔍 诊断详情（把这个截图发给我）", expanded=True):
                            render_diag_panel()
                    else:
                        st.session_state.suggested_series = build_series_suggestion(st.session_state.raw_data, tool)
                        st.session_state.suggested_series_language = st.session_state.output_language
                        st.session_state.car_series_name = st.session_state.suggested_series
                        st.session_state.step = 2
                        st.rerun()
                except Exception as e:
                    err_str = str(e)
                    st.error(err_str)
                    if "WAF" in err_str or "验证码" in err_str or "TCaptcha" in err_str:
                        st.warning(
                            "🔓 **一次性解决方案：终端跑 `python3 warmup.py`**\n\n"
                            "浏览器会弹出易车首页，手动解一次验证码 + 浏览一两个页面 + 回终端按 Enter 保存 cookies，"
                            "之后抓取就不再被拦。cookies 失效时（通常几天/几周）再跑一次即可。"
                        )
                    with st.expander("🔍 诊断详情", expanded=True):
                        render_diag_panel()

elif st.session_state.step == 2:
    raw = st.session_state.raw_data
    all_m = raw['models']

    if st.session_state.get('suggested_series_language') != st.session_state.output_language:
        tool = SpecLogic(yiche_proxy, translator_proxy, target_language=language_config["code"], translator_engine=translator_engine, deepseek_api_key=deepseek_api_key)
        st.session_state.suggested_series = build_series_suggestion(raw, tool)
        st.session_state.suggested_series_language = st.session_state.output_language
        st.session_state.car_series_name = st.session_state.suggested_series

    st.sidebar.markdown("---")
    st.sidebar.markdown("##### 📝 命名优化")
    st.sidebar.text_input(
        language_config["series_label"],
        key="car_series_name",
        help="系统已尝试自动翻译，你可以手动修改。"
    )

    st.subheader("🛠️ 车型选择与单独报价")
    st.info("👇 请在下方表格的 'Quotation' 列输入每款车的价格（例如：$15,000 FOB）")

    sel = st.multiselect(f"选择车型 ({len(all_m)})", all_m, default=all_m)

    if not sel:
        st.warning("至少选择一款车型！")
    else:
        quote_df = pd.DataFrame({
            "Model Name (Original)": sel,
            "Quotation": [""] * len(sel)
        })

        edited_df = st.data_editor(
            quote_df,
            hide_index=True,
            use_container_width=True,
            column_config={
                "Model Name (Original)": st.column_config.TextColumn(disabled=True),
                "Quotation": st.column_config.TextColumn("Quotation (Edit Here)")
            }
        )

        st.divider()
        st.caption("预览部分配置数据：")
        st.dataframe([{"Label": r['label'], **{m: v for m, v in zip(all_m, r['row_values']) if m in sel}} for r in raw['specs'][:3]])

        if st.button("✨ 生成 HTML", type="primary"):
            quotes_map = dict(zip(edited_df["Model Name (Original)"], edited_df["Quotation"]))

            idxs = [all_m.index(m) for m in sel]
            new_specs = []
            for r in raw["specs"]:
                row_values = r.get("row_values") or []
                picked_values = [row_values[i] if i < len(row_values) else "-" for i in idxs]
                new_specs.append({"section": r["section"], "label": r["label"], "row_values": picked_values})

            tool = SpecLogic(yiche_proxy, translator_proxy, target_language=language_config["code"], translator_engine=translator_engine, deepseek_api_key=deepseek_api_key)
            st.empty()
            try:
                st.session_state.last_selected_models = sel
                st.session_state.last_quotes_map = quotes_map
                st.session_state.processed_data = tool.batch_translate(
                    {"models": sel, "specs": new_specs},
                    lambda x: None,
                    st.session_state.get('car_series_name', ''),
                    quotes_map=quotes_map
                )
                st.session_state.processed_data_language = st.session_state.output_language
                st.session_state.step = 3
                st.rerun()
            except Exception as e:
                st.error(str(e))

elif st.session_state.step == 3:
    if st.session_state.get('processed_data_language') != st.session_state.output_language and st.session_state.raw_data and st.session_state.last_selected_models:
        raw = st.session_state.raw_data
        all_m = raw['models']
        tool = SpecLogic(yiche_proxy, translator_proxy, target_language=language_config["code"], translator_engine=translator_engine, deepseek_api_key=deepseek_api_key)
        st.session_state.suggested_series = build_series_suggestion(raw, tool)
        st.session_state.suggested_series_language = st.session_state.output_language
        st.session_state.car_series_name = st.session_state.suggested_series
        idxs = [all_m.index(m) for m in st.session_state.last_selected_models]
        new_specs = []
        for r in raw["specs"]:
            row_values = r.get("row_values") or []
            picked_values = [row_values[i] if i < len(row_values) else "-" for i in idxs]
            new_specs.append({"section": r["section"], "label": r["label"], "row_values": picked_values})
        st.session_state.processed_data = tool.batch_translate(
            {"models": st.session_state.last_selected_models, "specs": new_specs},
            lambda x: None,
            st.session_state.get('car_series_name', ''),
            quotes_map=st.session_state.last_quotes_map
        )
        st.session_state.processed_data_language = st.session_state.output_language

    tool = SpecLogic(target_language=language_config["code"])
    html = tool.render_html(st.session_state.processed_data)
    col1, col2 = st.columns([1, 5])
    with col1:
        if st.button("⬅️ 返回修改"): st.session_state.step = 2; st.rerun()
    with col2:
        st.caption("直接在下方预览里修改内容，下载按钮会导出你当前编辑后的 HTML。")
    st.components.v1.html(build_live_editor(html, BRAND["download_name"]), height=1080, scrolling=True)

# -*- coding: utf-8 -*-
"""
X 金融账号 · 每日选题雷达（零第三方依赖）

用法:
    python news_radar.py                 # 抓当天候选，输出 HTML 清单
    python news_radar.py --hours 48      # 放宽时间窗
    python news_radar.py --top 30        # 调整总候选条数（默认 30）
    python news_radar.py --per-group 5   # 每组各取几条优选（默认 5，共 A/B/C/D/E 五组）
    python news_radar.py --out my.html   # 指定输出文件
    python news_radar.py --notify        # 生成后把精选推到 WhatsApp(CallMeBot) / Telegram（读环境变量）
    python news_radar.py --no-body       # 跳过原文正文抓取（最快，Prompt 不带自动数据）
    python news_radar.py --no-fast       # 跳过实时快讯层
    python news_radar.py --no-raw        # 跳过原始源

做什么:
    1. 拉取三层源：译题雷达（buzzing.cc 分站，含中国话题）
       + 实时层（CNBC / MarketWatch 快讯 / Investing / SeekingAlpha / Google 商业头条与小时级检索）
       + 原始源（FT / Economist / Google 中国财经定向检索）
    2. 按「可解释性」打分：议题 / 数字 / 能力圈 / 来源 / 中国相关 +3 / 时效 / 噪声扣分；
       实时层时效更陡（2h/6h/12h: +6/+4/+2），但只给有议题或数字的条目满额加权
    3. 去重四道：跨源同事件合并（含中英文实体对齐）→ 近似标题去重 → 噪声扣分 → 政治硬排除
    4. 按 A 业绩 / B 融资 / C 突发宏观 / D 中国相关 / E 实时热点重磅 五组输出清单；
       E 组按「评分 + 热度(多源报道)×6 + 实时加成」排序，置顶
    5. 每条带「复制 Prompt」按钮，按新闻类型自动套用六套速评模板之一，
       并自动附上从原文抓取的含数字正文句，不用手工抄；末尾只提醒核实

注意: 本工具只做「筛选」，不做「生成」。生成出的东西必须过你自己的判断，
      直接把新闻摘要发出去，在 Original Content Rewards 下不计酬。
"""

import sys
import re
import json
import html
import argparse
import difflib
import os
import time
import webbrowser
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

ATOM = "{http://www.w3.org/2005/Atom}"

# 中文译题雷达（buzzing.cc 分站 Atom feed）
FEEDS = [
    ("国外财经新闻", "https://finance.buzzing.cc/rss.xml", 2),
    ("雅虎财经", "https://yahoo.buzzing.cc/rss.xml", 1),
    ("路透最新", "https://reutersnew.buzzing.cc/rss.xml", 2),
    ("路透精选", "https://reuters.buzzing.cc/rss.xml", 2),
    ("金融时报", "https://ft.buzzing.cc/rss.xml", 2),
    ("华尔街日报", "https://wsj.buzzing.cc/rss.xml", 2),
    ("经济学人", "https://economist.buzzing.cc/rss.xml", 2),
    ("Business Insider", "https://businessinsider.buzzing.cc/rss.xml", 1),
    ("彭博最新", "https://bloombergnew.buzzing.cc/rss.xml", 2),
    ("谷歌全球新闻", "https://googlenews.buzzing.cc/rss.xml", 0),
    ("中国话题", "https://china.buzzing.cc/rss.xml", 2),
]

# 原始源（RSS 2.0，用于交叉核对与英文双发）
RAW_FEEDS = [
    ("Google Business News", "https://news.google.com/rss/topics/CAAqJggKIiBDQkFTRWdvSUwyMHZNRGx6TVdZU0FtVnVHZ0pWVXlnQVAB?hl=en-US&gl=US&ceid=US:en"),
    ("FT International", "https://www.ft.com/rss/home/international"),
    ("Economist Finance", "https://www.economist.com/finance-and-economics/rss.xml"),
    ("Politico Economy", "https://rss.politico.com/economy.xml"),
    # 中国相关定向检索（英文权威口径 + 中文市场口径，避开官媒评论稿）
    ("G-ChinaMarkets", "https://news.google.com/rss/search?q=China+stocks+OR+yuan+OR+economy+when:2d&hl=en-US&gl=US&ceid=US:en"),
    ("G-ChinaPolicy", "https://news.google.com/rss/search?q=White+House+China+OR+Trump+China+tariffs+when:2d&hl=en-US&gl=US&ceid=US:en"),
    ("G-ChinaRating", "https://news.google.com/rss/search?q=China+stocks+rating+OR+upgrade+OR+outlook+when:3d&hl=en-US&gl=US&ceid=US:en"),
    ("G-Ashare", "https://news.google.com/rss/search?q=A%E8%82%A1+%E8%AF%84%E7%BA%A7+OR+%E5%A4%96%E8%B5%84+OR+%E4%B8%AD%E5%9B%BD%E8%82%A1%E5%B8%82+when:2d&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"),
]

# ===== 实时层：官方快讯 / 分钟级市场资讯（及时、热点、重磅）=====
# 与 FEEDS（中文译题雷达，有延迟）互补：这些源更新到分钟级，且是「多家同时报道」的判定基础
FAST_FEEDS = [
    ("CNBC 头条", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("CNBC 财经", "https://www.cnbc.com/id/10000664/device/rss/rss.html"),
    ("CNBC 经济", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
    ("MW 快讯", "https://feeds.content.dowjones.io/public/rss/mw_bulletins"),
    ("Investing 市场", "https://www.investing.com/rss/news_25.rss"),
    ("Investing 外汇", "https://www.investing.com/rss/news_1.rss"),
    ("Investing 宏观", "https://www.investing.com/rss/news_95.rss"),
    ("SA 实时快讯", "https://seekingalpha.com/market_currents.xml"),
    ("G 商业头条", "https://news.google.com/rss/headlines/section/topic/BUSINESS?hl=en-US&gl=US&ceid=US:en"),
    ("G 市场异动", "https://news.google.com/rss/search?q=stocks+OR+fed+OR+earnings+when:1d&hl=en-US&gl=US&ceid=US:en"),
    ("G 中文快讯", "https://news.google.com/rss/search?q=%E8%82%A1%E5%B8%82+OR+%E5%A4%AE%E5%82%A8+OR+%E5%88%A9%E7%8E%87+when:1d&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"),
]
FAST_SET = {n for n, _ in FAST_FEEDS}

# 硬排除：纯政治 / 地缘 / 非市场议题。本工具只做金融速评选题，不收录此类内容
POLITICS_SKIP = [
    "台湾", "台海", "涉台", "南海", "军演", "军事", "导弹", "主权", "人权",
    "选举", "谴责", "抗议", "断交", "引述不准确", "引发愤怒", "地缘政治",
    "taiwan", "south china sea", "military", "missile", "sovereignty",
    "election", "condemn", "geopolitical",
]

# 中国相关的行业数据类（不是公司业绩 / 单笔融资，用模板⑥更贴切）
T_CHINA_DATA = ["申请量", "暴跌", "骤降", "成交额", "外资流入", "北向资金", "持仓", "占比", "指数"]

# 来自这些源的条目一律视为「中国相关」（源即信号，比标题关键词更稳）
CHINA_FEEDS = {"中国话题", "G-ChinaMarkets", "G-ChinaPolicy", "G-ChinaRating", "G-Ashare"}

# 标题命中这些词也视为中国相关（强信号词，避免 trump / white house 这类泛词误判）
CHINA_KW = [
    "中国", "中方", "对华", "涉华", "中美", "美中", "中概股", "人民币", "离岸人民币",
    "A股", "沪指", "深指", "创业板", "恒生", "港股", "上证", "沪深", "北向", "南向",
    "国务院", "中国央行", "人民银行", "证监会", "发改委", "财政部",
    "稀土", "出口管制", "芯片禁令", "实体清单", "关税",
    "阿里", "腾讯", "京东", "拼多多", "比亚迪", "宁德时代", "华为", "小米", "字节跳动", "tiktok",
    "china", "chinese", "beijing", "yuan", "renminbi", "a-shares", "a shares",
    "hang seng", "adr", "morgan stanley", "goldman sachs",
]

TOPIC = [
    "财报", "业绩", "指引", "营收", "毛利", "利润率", "降息", "加息", "利率", "通胀",
    "CPI", "PPI", "PCE", "非农", "就业", "失业率", "GDP", "美联储", "FOMC", "点阵图",
    "国债", "收益率", "美元", "关税", "并购", "收购", "IPO", "回购", "分红", "现金流",
    "估值", "资本开支", "库存", "供应链", "出口", "零售", "消费", "电商", "反垄断",
    "监管", "SEC", "8-K", "10-Q", "上调", "下调", "超预期", "预期差", "破产", "违约",
    "earnings", "guidance", "revenue", "margin", "fed", "rate", "inflation", "cpi",
    "jobs", "payroll", "gdp", "treasury", "yield", "tariff", "merger", "acquisition",
    "ipo", "buyback", "capex", "valuation", "retail", "antitrust", "forecast", "outlook",
    "bankruptcy", "default", "interest rate",
    # 中国相关财经议题
    "中概股", "人民币", "A股", "港股", "北向", "外资", "评级", "展望", "刺激",
    "降准", "LPR", "宽松", "政策", "出口管制", "稀土", "关税", "贸易", "封禁", "禁令",
    "china", "yuan", "a-shares", "rating", "upgrade", "downgrade", "stimulus",
    "export controls", "trade war",
]

DATA = [
    "同比", "环比", "预期", "前值", "基点", "个百分点", "新高", "新低", "首次", "创纪录",
    "亿", "万亿美元", "亿美元", "%", "倍", "上调", "下调", "超预期", "不及预期", "反弹",
    "expected", "beats", "misses", "surge", "plunge", "jumps", "falls", "cuts", "raises",
    "billion", "million", "percent", "record", "forecast", "estimate", "upgrade",
    "downgrade", "vs.", "slowest", "fastest", "widest", "narrowest",
]

CIRCLE = [
    "电商", "零售", "平台", "消费", "京东", "阿里", "亚马逊", "拼多多", "供应链", "物流",
    "库存", "财报", "毛利", "定价", "订阅", "广告业务", "云业务",
    "retail", "e-commerce", "amazon", "consumer", "supply chain", "inventory", "margin",
]

GOOD_SOURCE = [
    "reuters", "路透", "financial times", "金融时报", "wsj", "华尔街日报", "bloomberg",
    "彭博", "economist", "经济学人", "ap news", "politico", "cnbc", "marketwatch",
    "yahoo finance", "雅虎财经", "investor's business daily", "ft.com",
    "the guardian", "al jazeera", "nikkei", "scmp", "south china morning post",
    "财联社", "21财经", "第一财经", "财新", "同花顺",
    # 实时层权威源
    "cnbc", "市场观察", "investing", "seeking alpha", "bbc", "nasdaq",
    "cnn business", "associated press", "ap news", "barron's", "barrons",
]

NOISE = [
    "离婚", "婚外情", "绯闻", "明星", "名人", "皇室", "公主", "婚礼", "八卦", "花边",
    "最值得买", "5只", "10只", "教你", "秘诀", "盘点", "榜单", "黄仁勋", "妻子",
    "divorce", "affair", "celebrity", "royal", "wedding", "gossip", "horoscope",
    "history says", "what happens next", "should you buy", "is it too late",
    "top 10", "best stocks", "why i stopped", "predicts",
    # 官媒评论稿 / 宣传口径（不是可点评的市场新闻）
    "经济面面观", "形势理性看", "信心从何而来", "自主知识体系", "社论", "评论员",
    "重要讲话", "深入学习", "权威解读", "奋进", "谱写新篇章",
    # 实时层常见垃圾：个人理财问答、荐股清单、行情流水账、马后炮
    "my son", "my wife", "my brother", "my husband", "i retired", "why can i",
    "should i", "how do we protect", "irs", "settlement", "splurging", "christmas",
    "here's how it could", "here's why it", "what history says", "history says",
    "analyst bets", "targets 2027", "sensex today", "52-wk high", "10 stocks",
    "stocks to buy", "live updates", "market live", "ipo 主页", "新股频道",
    "as it happened", "recap", "roundup", "周报", "日报", "早报", "午评", "收评",
    # 荐股擦边 / 直播流水账（不是可点评的市场新闻）
    "买入（", "赶在", "buy before", "（评级上调）", "观看", "直播：", "watch live",
    "webcast", "transcript",
]

# 按新闻类型分流（决定用哪一套速评模板）
T_EARN = [
    "财报", "业绩", "营收", "净利润", "利润", "盈利", "毛利", "毛利率", "经营利润",
    "指引", "每股收益", "EPS", "销售额",
    "回购", "分红", "派息", "拆股", "财报电话会",
    "earnings", "revenue", "guidance", "profit", "gross margin", "operating margin",
    "eps", "buyback", "dividend", "quarterly results",
]

T_FUND = [
    "融资", "领投", "参投", "投前", "投后", "天使轮", "种子轮", "天使", "独角兽",
    "估值", "IPO", "上市", "招股", "基石", "递表",
    "funding", "valuation", "raises $", "series a", "series b", "series c", "series d",
    "unicorn", "ipo", "listing",
]

T_BREAK = [
    "突发", "事故", "爆炸", "火灾", "地震", "台风", "飓风", "洪水", "袭击", "枪击",
    "战争", "冲突", "制裁", "禁令", "调查", "起诉", "诉讼", "罚款", "处罚", "逮捕",
    "被捕", "辞职", "离职", "免职", "召回", "罢工", "停摆", "暂停", "叫停", "黑客", "破产",
    "被盗", "窃取", "泄露", "崩盘", "闪崩", "熔断", "断电", "宕机", "欺诈", "造假",
    "审计", "反垄断",
    "hack", "breach", "leak", "lawsuit", "probe", "investigation", "fine", "sanction",
    "strike", "recall", "resign", "crash", "outage", "shutdown", "ban", "fraud",
    "antitrust", "ftc", "doj",
]

T_MACRO = [
    "CPI", "PPI", "PCE", "非农", "就业", "失业率", "GDP", "PMI", "美联储", "FOMC",
    "点阵图", "利率", "加息", "降息", "通胀", "通缩", "国债", "收益率", "关税",
    "央行", "欧央行", "日本央行", "英国央行", "零售销售", "工业产出", "社融", "财政", "预算",
    "inflation", "fed", "rate", "yield", "treasury", "tariff", "payroll", "jobs",
    "gdp", "pmi", "central bank", "ecb", "boj", "retail sales",
]

TYPE_LABEL = {
    "earnings": "公司业绩·估值", "funding": "未上市融资/IPO",
    "breaking": "突发", "macro": "宏观", "china": "中国·政策言论", "other": "其他",
}


def _has_kw(tl, kws):
    for k in kws:
        k = k.lower()
        if k.isascii():
            if re.search(r"(?<![a-z])" + re.escape(k) + r"(?![a-z])", tl):
                return True
        elif k in tl:
            return True
    return False


def classify(title):
    tl = title.lower()
    if _has_kw(tl, T_EARN):
        return "earnings"
    if _has_kw(tl, T_BREAK):
        return "breaking"
    if _has_kw(tl, T_FUND):
        return "funding"
    if _has_kw(tl, T_MACRO):
        return "macro"
    return "other"


def fetch(url, timeout=12):
    req = urllib.request.Request(url, headers={
        "User-Agent": "Mozilla/5.0 (compatible; NewsRadar/1.0)",
        "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml, */*",
    })
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def strip_tags(s):
    s = re.sub(r"<[^>]+>", " ", s or "")
    s = html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


# 正文里的导航 / 订阅 / 版权噪声，抓到也不该喂给 AI
BODY_NOISE = (
    "subscribe", "newsletter", "sign up", "log in", "cookie", "privacy policy",
    "terms of", "all rights reserved", "advertisement", "skip to", "accessibility",
    "oops, something went wrong", "stock advisor", "follow us", "share this",
)


def fetch_body_excerpt(url, timeout=8):
    """抓原文正文里『含数字的句子』，作为 Prompt 的可引用数据；失败返回空串。"""
    if not url or "news.google.com/rss/articles" in url:
        return ""
    try:
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36",
            "Accept-Language": "en-US,en;q=0.9,zh-CN;q=0.8",
        })
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(300000).decode("utf-8", "replace")
    except Exception:
        return ""
    out = []

    def add(t, prefix=""):
        t = strip_tags(t)
        if not (25 <= len(t) <= 420):
            return
        if not re.search(r"\d", t):
            return
        if any(n in t.lower() for n in BODY_NOISE):
            return
        line = ("- " + prefix + t).strip()
        if line not in out:
            out.append(line)

    # ① meta description / og:description：最稳，通常直接带关键数字
    for pat in (r'<meta[^>]+(?:property|name)="(?:og:)?description"[^>]+content="([^"]+)"',
                r'<meta[^>]+content="([^"]+)"[^>]+(?:property|name)="(?:og:)?description"'):
        for v in re.findall(pat, raw, re.I):
            add(v, "原文摘要：")
    # ② JSON-LD 的 description
    for v in re.findall(r'"description"\s*:\s*"((?:[^"\\]|\\.){25,420})"', raw):
        try:
            import json
            add(json.loads('"%s"' % v), "原文摘要：")
        except Exception:
            pass
    # ③ 正文里含数字的段落
    clean = re.sub(r"<(script|style|nav|footer|header|aside)[^>]*>.*?</\1>", " ", raw,
                   flags=re.S | re.I)
    for p in re.findall(r"<p[^>]*>(.*?)</p>", clean, re.S | re.I):
        add(p)
        if len(out) >= 5:
            break
    return "\n".join(out[:5])[:1100]


def parse_time(s):
    if not s:
        return None
    s = s.strip()
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        pass
    for fmt in ("%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z",
                "%a, %d %b %Y %H:%M %Z", "%a, %d %b %Y %H:%M %z",
                "%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M"):
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt
        except Exception:
            continue
    return None


def parse_feed(data, feed_name, source_weight):
    items = []
    try:
        root = ET.fromstring(data)
    except Exception:
        return items
    entries = root.findall(ATOM + "entry") or root.findall(".//item")
    for e in entries:
        def txt(*names):
            for n in names:
                for tag in (n, ATOM + n):
                    el = e.find(tag)
                    if el is not None and (el.text or "").strip():
                        return (el.text or "").strip()
            return ""
        title = strip_tags(txt("title"))
        if not title:
            continue
        published = parse_time(txt("published", "updated", "pubDate", "date"))
        link = ""
        le = e.find(ATOM + "link[@rel='alternate']")
        if le is not None:
            link = le.get("href", "")
        if not link:
            link = txt("link")
        for cand in e.findall(ATOM + "link"):
            if cand.get("rel") in (None, "alternate") and cand.get("href") and not link:
                link = cand.get("href")
        summary = strip_tags(txt("summary", "description", "content"))
        cat = ""
        ce = e.find(ATOM + "category")
        if ce is not None:
            cat = ce.get("term", "")
        eid = txt("id", "guid") or link or title
        items.append({
            "title": title,
            "summary": summary,
            "link": link,
            "time": published,
            "feed": feed_name,
            "source": cat or feed_name,
            "source_weight": source_weight,
            "id": eid,
        })
    return items


def norm_title(t):
    t = re.sub(r"\s*-\s*[^-]{2,30}$", "", t)
    return re.sub(r"[^\w\u4e00-\u9fff]", "", t.lower())


def dedupe_similar(sorted_items, limit=140, threshold=0.82):
    """高分候选里合并同一事件的不同写法（不同源 / 机器翻译差异）。"""
    pool = sorted_items[:limit]
    kept = []
    for it in pool:
        nt = norm_title(it["title"])
        dup = False
        for k in kept:
            if difflib.SequenceMatcher(None, nt, norm_title(k["title"])).ratio() > threshold:
                dup = True
                break
        if not dup:
            kept.append(it)
    return kept + sorted_items[limit:]


ENT_STOP = {
    "yahoo", "finance", "reuters", "bloomberg", "forbes", "business", "insider",
    "news", "exclusive", "ctech", "marketwatch", "investor", "daily", "stock",
    "market", "street", "journal", "financial", "times", "economist", "politico",
    "cnbc", "wsj", "what", "with", "that", "this", "from", "after", "about",
    "will", "says", "said", "amid", "over", "more", "than", "into", "year",
    "week", "quarter", "billion", "million", "percent", "shares", "fund",
    "新", "此前",
}

EVENT_ENT = [
    "估值", "融资", "收购", "并购", "财报", "业绩", "营收", "利润", "指引", "ipo",
    "裁员", "破产", "回购", "分红", "涨价", "降价", "诉讼", "罚款", "罢工",
    "valuation", "funding", "raises", "acquire", "acquisition", "earnings",
    "revenue", "profit", "guidance", "ipo", "layoffs", "bankruptcy", "buyback",
]


# 中文译题与英文原题的实体对齐（避免同一事件中英文版本各占一格）
ENT_CN_MAP = {
    "耐克": "nike", "苹果": "apple", "特斯拉": "tesla", "英伟达": "nvidia",
    "美光": "micron", "微软": "microsoft", "谷歌": "google", "亚马逊": "amazon",
    "星巴克": "starbucks", "甲骨文": "oracle", "超微": "amd", "英特尔": "intel",
    "中国": "china", "欧盟": "eu", "特朗普": "trump", "比亚迪": "byd",
    "阿里": "alibaba", "腾讯": "tencent", "京东": "jd", "字节跳动": "bytedance",
}


def _ent_tokens(title):
    toks = {w for w in re.findall(r"[a-z][a-z0-9]{2,}", title.lower()) if w not in ENT_STOP}
    for cn, en in ENT_CN_MAP.items():
        if cn in title:
            toks.add(en)
    return toks


def _event_words(title):
    t = title.lower()
    return {w for w in EVENT_ENT if w in t}


def assign_coverage(items, limit=200, threshold=0.62):
    """给每条候选标注『热度』：同一事件在多少个分站同时出现（代理指标，不是 X 实时热度）。"""
    reps = []
    for it in items[:limit]:
        nt = norm_title(it["title"])
        ents = _ent_tokens(it["title"])
        evs = _event_words(it["title"])
        target = None
        for r in reps:
            ratio = difflib.SequenceMatcher(None, nt, r["nt"]).ratio()
            shared = ents & r["ents"]
            if (ratio >= threshold or len(shared) >= 2
                    or (shared and evs & r["evs"]) or (shared and ratio >= 0.45)):
                target = r
                break
        if target is None:
            target = {"nt": nt, "ents": ents, "evs": evs, "feeds": set(), "items": []}
            reps.append(target)
        target["feeds"].add(it["feed"])
        target["items"].append(it)
    for ci, r in enumerate(reps):
        n = len(r["feeds"])
        for x in r["items"]:
            x["coverage"] = n
            x["cluster"] = ci
    for z, it in enumerate(items[limit:]):
        it["coverage"] = 1
        it["cluster"] = "z%d" % z


def score(it, now):
    blob = (it["title"] + " " + it["summary"] + " " + it["source"]).lower()
    hits = []
    t = [k for k in TOPIC if k.lower() in blob]
    d = [k for k in DATA if k.lower() in blob]
    c = [k for k in CIRCLE if k.lower() in blob]
    n = [k for k in NOISE if k.lower() in blob]
    # 中国相关判定：源即信号，或标题命中强信号词
    tl = it["title"].lower()
    china = (it["feed"] in CHINA_FEEDS) or _has_kw(tl, CHINA_KW)
    it["china"] = china
    s = min(len(t), 4) * 3 + min(len(d), 4) * 2 + min(len(c), 3)
    src = it["source"].lower() + " " + it["feed"].lower()
    if any(g in src for g in GOOD_SOURCE):
        s += 2
    if china:
        s += 3
    it["fast"] = it["feed"] in FAST_SET
    if it["time"]:
        age = (now - it["time"]).total_seconds() / 3600
        if it["fast"]:
            # 实时层时效更陡（分钟级源），但只给「有议题或数字」的条目满额加权，
            # 避免行情流水账 / 个人理财问答靠新鲜度刷屏挤掉深度选题
            strong = (len(t) + len(d)) >= 1
            if age <= 2:
                s += 6 if strong else 2
            elif age <= 6:
                s += 4 if strong else 1
            elif age <= 12:
                s += 2 if strong else 0
            elif age <= 24:
                s += 1
        else:
            if age <= 6:
                s += 3
            elif age <= 12:
                s += 2
            elif age <= 24:
                s += 1
        it["age"] = max(0, age)
    else:
        it["age"] = 99
    s -= len(n) * 4
    it["hits"] = (t + d)[:6]
    it["circle"] = bool(c)
    it["noise"] = n[:3]
    it["score"] = s
    it["type"] = classify(it["title"])
    # 中国相关的政策言论 / 评级 / 突发 / 行业数据，改用专属模板⑥；
    # 公司业绩、单笔融资类仍用原模板
    if china and (it["type"] not in ("earnings", "funding") or _has_kw(tl, T_CHINA_DATA)):
        it["type"] = "china"
    return s


PROMPT_HEAD = """你是 X 上中文金融资讯账号「快讯 + 点评」的写作助手。任务：把下面这条新闻材料改写成一条 150–200 字的原创速评帖。

【材料】
标题：{title}
来源：{source}  时间：{time}
原文：{link}
【原文数据（脚本自动抓取，可直接引用，不用手工抄）】
{body}
"""

PROMPT_BODY = {
    "earnings": """【类型 ①：公司业绩 / 估值】
【输出结构，严格四段，总 150–200 字】
1 发生了什么：60 字内，用自己的话，带 1–2 个关键数字和来源；不复制原文句子
2 为什么重要：1–2 句，说清影响谁、或改变了什么预期
3 我怎么看：1–2 句，明确立场（可信 / 存疑 / 过度反应 / 短期噪音）+ 1 个理由
4 接下来看：1 个可观察的点或日期（例：下季度指引、下次财报）""",

    "funding": """【类型 ②：未上市融资 / IPO】
【输出结构，严格四段，总 150–200 字】
1 融资事实：谁 · 多少钱 · 估值 · 轮次 · 谁投的（缺哪项就写「未披露」，不要编）
2 对比上一轮：估值涨/跌了多少；没有数据就写「无对比数据」
3 我怎么看：估值贵不贵 / 钱会花在哪 / 赛道是否过热 —— 给一个立场 + 1 个理由
4 接下来看：下一轮融资、上市、盈利转正……挑 1 个可观察的点""",

    "breaking": """【类型 ③：突发新闻 / 监管】
【输出结构，严格四段，总 150–200 字】
1 已知事实：60 字内一句说清发生了什么 + 来源与时间；只用官方或权威媒体说法
2 还没确定：1 句，写明哪些未证实、未公布（例：「官方尚未确认」「细节未披露」）
3 我的第一反应：1–2 句，写「如果属实，影响的是 ___」；不确定就直接说不确定
4 等什么：等哪一个信息、哪一天，才能判断""",

    "macro": """【类型 ④：宏观数据 / 政策】
【输出结构，严格四段，总 150–200 字】
1 数据事实：实际值 + 预期值/前值 + 来源（没有预期就写「无一致预期」）
2 为什么重要：改变了哪个预期（降息路径 / 增长 / 通胀）
3 我怎么看：1–2 句，明确立场 + 1 个理由
4 接下来看：下一个数据或会议，带日期""",

    "china": """【类型 ⑥：中国相关 / 政策言论 / 评级】
【输出结构，严格四段，总 150–200 字】
1 谁说了什么：60 字内，写清主体（机构 / 官方 / 媒体）、原话要点、时间、来源；只转述已公开表述，不改写、不引申、不加形容词
2 市场含义：1–2 句，只讲影响哪类资产 / 行业 / 预期（例：出口链、中概股、人民币、芯片、关税成本），不评论政策本身
3 我怎么看：1–2 句，限市场层面的立场（可信 / 存疑 / 已计价 / 短期噪音）+ 1 个可核实理由
4 接下来看：1 个可验证的点（官方后续表态、下一个数据、下次财报、机构正式报告）""",

    "other": """【类型 ⑤：其他（行业 / 公司动态）】
【输出结构，严格四段，总 150–200 字】
1 发生了什么：60 字内，用自己的话 + 来源
2 影响谁：1–2 句
3 我怎么看：1–2 句，明确立场 + 1 个理由
4 接下来看：1 个可观察的点或日期""",
}

PROMPT_FOOT = """
【硬性禁止】
- 不写买卖点位、目标价、加减仓建议，不出现「建议买入/卖出/抄作业」
- 不承诺收益，不用「稳赚/必涨/内幕」
- 不编造任何数字；材料里没有的数字不要自己补、不要推测
- 不复制快讯原文或他人图表句子，不做多来源汇编
- 不用「重磅/炸裂/刚刚/速看」等资讯号话术，不用 emoji

【发帖前核实（不用抄数字，只对照原文看一眼）】
最后单独一行列出：本帖用到的数字 + 各自出处，提醒我核对数值、口径（同比/环比、调整后/GAAP）与期间是否一致。"""

CHINA_GUARD = """
【中国相关类额外禁止（务必遵守）】
- 不评论政治立场，不做地缘政治、主权或制度层面的判断与评价
- 不使用情绪化、对立性措辞；不引申官方未公开表态的内容
- 不猜测动机，不用「意图」「施压」「让步」「认怂」等无法核实的判断词
- 只写市场与资产层面；有争议的表述一律标注「据 X 报道」，并回到原文核对
- 不写买卖点位、目标价、评级建议的复述式推荐"""


def prompt_for(it):
    body = PROMPT_BODY.get(it.get("type"), PROMPT_BODY["other"])
    foot = PROMPT_FOOT + (CHINA_GUARD if it.get("type") == "china" else "")
    return PROMPT_HEAD + body + foot


def build_data_block(it):
    """组装 Prompt 的数据区：feed 自带英文原题 + 抓到的原文摘要/正文数字句。"""
    lines = []
    sm = (it.get("summary") or "").strip()
    if sm and sm.lower() != it["title"].lower():
        lines.append("- 英文原题（源自带）：" + sm[:220])
    body = it.get("body_excerpt") or ""
    if body:
        lines.extend(body.splitlines()[:5])
    return "\n".join(lines) if lines else "（本次只取到标题；数字以标题为准，不要推测）"


def build_html(a, b, c, d, e, rest, stats, args):
    now = datetime.now(timezone.utc).astimezone()

    def card(it, label, act, cls):
        age = "未知" if it["age"] == 99 else ("%.1fh 前" % it["age"])
        hits = " ".join('<span class="chip">%s</span>' % html.escape(h) for h in it["hits"])
        circle = '<span class="chip circle">能力圈</span>' if it["circle"] else ""
        noise = ('<span class="chip noise">噪声:%s</span>' % html.escape(", ".join(it["noise"]))) if it["noise"] else ""
        heat = ('<span class="chip heat">热度 %d 源</span>' % it["coverage"]) if it.get("coverage", 1) > 1 else ""
        tchip = '<span class="chip type">%s</span>' % html.escape(TYPE_LABEL.get(it.get("type"), "其他"))
        cnchip = '<span class="chip china">中国相关</span>' if it.get("china") else ""
        fastchip = '<span class="chip fast">⚡ 实时</span>' if it.get("fast") else ""
        link = html.escape(it["link"], quote=True)
        title = html.escape(it["title"])
        src = html.escape(it["source"] or it["feed"])
        feed = html.escape(it["feed"])
        payload = prompt_for(it).format(
            title=it["title"], source=it["source"] or it["feed"],
            time=age, link=it["link"] or "（无原文链接，需自行核对）",
            body=build_data_block(it),
        )
        import json
        return f"""<div class="card">
  <div class="chead"><span class="rank">{label}</span><span class="score">{it['score']}</span>
    <span class="act {cls}">{act}</span></div>
  <div class="title"><a href="{link}" target="_blank" rel="noopener">{title}</a></div>
  <div class="meta">{src} · {feed} · {age}</div>
  <div class="chips">{fastchip}{cnchip}{tchip}{hits}{circle}{noise}{heat}</div>
  <div class="btns"><button onclick="cp(this)" data-p="{html.escape(json.dumps(payload, ensure_ascii=False), quote=True)}">复制 Prompt</button>
  <a class="lnk" href="{link}" target="_blank" rel="noopener">打开原文 ↗</a></div>
</div>"""

    rows_a = "".join(card(it, "A%d" % i, "业绩 / 估值", "act-go") for i, it in enumerate(a, 1))
    rows_b = "".join(card(it, "B%d" % i, "融资 / IPO", "act-fund") for i, it in enumerate(b, 1))
    rows_c = "".join(card(it, "C%d" % i, "突发 / 宏观", "act-hot") for i, it in enumerate(c, 1))
    rows_d = "".join(card(it, "D%d" % i, "中国相关", "act-china") for i, it in enumerate(d, 1))
    rows_e = "".join(card(it, "E%d" % i, "实时 · 重磅", "act-fast") for i, it in enumerate(e, 1))
    rows_r = "".join(card(it, "备%d" % i, "备选", "act-low") for i, it in enumerate(rest, 1))
    pg = args.per_group
    empty_e = '<p class="empty">今天没有实时热点候选，检查实时源是否抓取失败，或放宽 --hours。</p>'
    empty_a = '<p class="empty">今天没有公司业绩 / 估值类候选，可去其它组或备选里找。</p>'
    empty_b = '<p class="empty">今天没有融资 / IPO 类候选，可去其它组或备选里找。</p>'
    empty_c = '<p class="empty">时间窗内没有突发 / 宏观热点候选，检查网络或放宽 --hours。</p>'
    empty_d = '<p class="empty">今天没有中国相关候选，检查「中国话题」分站是否抓取失败，或放宽 --hours。</p>'

    return f"""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>每日选题候选清单 · {now.strftime('%Y-%m-%d')}</title>
<style>
*{{box-sizing:border-box}}body{{margin:0;background:#f7f8fa;color:#1c1f23;font:14px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Microsoft YaHei",sans-serif}}
.wrap{{max-width:860px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:20px;font-weight:600;margin:0 0 6px}}h2{{font-size:14px;font-weight:500;color:#5f6368;margin:22px 0 10px}}
.sub{{color:#6b7075;font-size:13px;margin-bottom:18px}}
.stats{{display:flex;gap:10px;flex-wrap:wrap;margin:14px 0 20px}}
.stat{{background:#fff;border:1px solid #e5e7eb;border-radius:10px;padding:10px 14px;min-width:104px}}
.stat b{{display:block;font-size:19px;font-weight:600}}.stat span{{font-size:12px;color:#6b7075}}
.note{{background:#eef4fb;border:1px solid #cfe0f5;border-radius:10px;padding:12px 14px;font-size:13px;color:#24486f;margin-bottom:20px}}
.card{{background:#fff;border:1px solid #e5e7eb;border-radius:12px;padding:14px 16px;margin-bottom:10px}}
.chead{{display:flex;align-items:center;gap:9px;margin-bottom:7px}}
.rank{{color:#9aa0a6;font-size:12px;width:20px}}.score{{background:#1c1f23;color:#fff;border-radius:6px;padding:1px 8px;font-size:12px;font-weight:600}}
.act{{font-size:12px;padding:2px 9px;border-radius:20px}}.act-go{{background:#e1f5ee;color:#0f6e56}}.act-fund{{background:#eeedfe;color:#534ab7}}.act-hot{{background:#e6f1fb;color:#185fa5}}.act-china{{background:#fbe9e7;color:#a32d2d}}.act-fast{{background:#fff0d6;color:#a15c00;font-weight:600}}.act-mid{{background:#faeeda;color:#854f0b}}.act-low{{background:#f1efe8;color:#5f5e5a}}
.empty{{color:#8a9096;font-size:13px;margin:0 0 10px}}
.title a{{color:#1c1f23;text-decoration:none;font-size:15px;font-weight:500}}.title a:hover{{text-decoration:underline}}
.meta{{color:#8a9096;font-size:12px;margin:5px 0 8px}}
.chips{{display:flex;gap:5px;flex-wrap:wrap;margin-bottom:10px}}
.chip{{font-size:11px;color:#4b5563;background:#f1f3f5;border-radius:5px;padding:2px 7px}}
.chip.circle{{background:#e6f1fb;color:#185fa5}}.chip.noise{{background:#fcebeb;color:#a32d2d}}.chip.heat{{background:#faeeda;color:#854f0b}}.chip.type{{background:#eeedfe;color:#3c3489}}.chip.china{{background:#fbe9e7;color:#a32d2d;font-weight:600}}.chip.fast{{background:#fff0d6;color:#a15c00;font-weight:600}}
.btns{{display:flex;align-items:center;gap:12px}}
button{{border:1px solid #d0d5da;background:#fff;color:#1c1f23;border-radius:7px;padding:5px 12px;font-size:12px;cursor:pointer}}
button:hover{{background:#f1f3f5}}.lnk{{font-size:12px;color:#185fa5;text-decoration:none}}
footer{{margin-top:26px;color:#8a9096;font-size:12px;border-top:1px solid #e5e7eb;padding-top:14px}}
</style></head><body><div class="wrap">
<h1>每日选题候选清单</h1>
<div class="sub">{now.strftime('%Y-%m-%d %H:%M')} 生成 · 时间窗 {args.hours}h · 取 Top {args.top} · 仅做筛选，不做生成</div>
<div class="stats">
<div class="stat"><b>{stats['fetched']}</b><span>抓取条目</span></div>
<div class="stat"><b>{stats['unique']}</b><span>去重后</span></div>
<div class="stat"><b>{stats['recent']}</b><span>时间窗内</span></div>
<div class="stat"><b>{stats['china']}</b><span>中国相关</span></div>
<div class="stat"><b>{stats['fast']}</b><span>实时源条目</span></div>
<div class="stat"><b>{stats['bodies']}</b><span>带原文数据</span></div>
<div class="stat"><b>{stats['feeds']}</b><span>数据源</span></div>
<div class="stat"><b>{stats['failed']}</b><span>失败源</span></div>
</div>
<div class="note"><strong>用法：</strong>五组各 {pg} 条。<strong>E 组（置顶）= 实时热点 / 重磅</strong>：来自官方快讯与分钟级市场源，按「新鲜度 + 多家同时报道」排序，是今天最值得抢发的一条；A 业绩 / 估值 · B 融资 / IPO · C 突发 / 宏观 · <strong>D 中国相关</strong>（彭博 / 路透 / 白宫对华言论、评级、A 股与港股、人民币、关税与出口管制）。每天仍只挑 1–2 条，<strong>点「复制 Prompt」会按该条的类型自动套用对应模板</strong>。「复制 Prompt」<strong>已自动带上脚本抓取的原文数据，不用手工抄数字</strong>；粘给 AI → 按四段改一遍 → 发前对照原文看一眼数字（数值 / 口径 / 期间）。清单里没有的，今天就不追。<br>
<strong>纪律：</strong>AI 生成的是草稿，不是成品。第 3 段「我怎么看」必须是你自己的判断；只把新闻摘要发出去，属于汇编/转述，在 Original Content Rewards 下不计酬、也不利于原创审核。<strong>D 组只写市场与资产层面的含义，不评论政治立场、不做地缘政治判断</strong>——模板⑥已内置该约束。</div>
<h2>E 组 · 实时热点 / 重磅（优选 {pg} 条 · 今日最值得抢发）</h2>
{rows_e or empty_e}
<h2>A 组 · 公司业绩 / 估值（优选 {pg} 条 · 模板①）</h2>
{rows_a or empty_a}
<h2>B 组 · 未上市融资 / IPO（优选 {pg} 条 · 模板②）</h2>
{rows_b or empty_b}
<h2>C 组 · 突发 / 宏观 / 其他（优选 {pg} 条 · 模板③④⑤）</h2>
{rows_c or empty_c}
<h2>D 组 · 中国相关（优选 {pg} 条 · 模板⑥）</h2>
{rows_d or empty_d}
<h2>备选（可跳过）</h2>
{rows_r or '<p class="empty">无备选。</p>'}
<footer>评分 = 议题命中 ×3 + 数字/预期差 ×2 + 能力圈 + 权威来源 +2 + 中国相关 +3 + 时效 − 噪声 ×4。<strong>实时层时效更陡（2h/6h/12h: +6/+4/+2），但只给有议题或数字的条目满额加权，避免流水账刷屏。</strong><br>
<strong>E 组</strong> = 候选限 24 小时内，按「评分 + 热度 ×4 + 实时加成 + 新鲜度加成(2h/6h/12h: +12/+8/+4)」排序；新鲜度占主导，避免「被多家转载的昨日旧闻」挤掉今天的真·即时新闻。热度 = 同一事件在多少个不同源同时出现（这是「重磅」的代理指标，不是 X 实时热度），仅多源时显示「热度 N 源」。E 组与 D 组先于其它组挑选，跨组按同一事件去重，同一条不会重复出现。<br>
分组按标题关键词自动归类：A = 公司业绩/估值 · B = 未上市融资/IPO · C = 突发/宏观/其他 · D = 中国相关。<br>
<strong>反垃圾四道：</strong>同一事件跨源合并（含中英文实体对齐）→ 近似标题去重 → 噪声词扣分（个人理财问答、荐股清单、行情流水账、官媒评论稿）→ 纯政治 / 地缘议题硬排除。<br>
已硬排除纯政治 / 地缘 / 非市场议题（涉台、主权、军事、选举等），只保留有市场含义的中国相关新闻。<br>
「原文数据」区 = feed 自带英文原题 + 脚本抓取的原文摘要 / 含数字正文句，自动写入 Prompt，不用手工抄；遇付费墙、反爬或 Google News 跳转时自动降级为「以标题与原题为准」，绝不推测补数。可用 --no-body 关闭抓取以提速。<br>
数据源：buzzing.cc 各分站 Atom feed（含「中国话题」）+ <strong>实时层（CNBC / MarketWatch 快讯 / Investing / SeekingAlpha / Google 商业头条与小时级检索）</strong> + Google News 中国财经定向检索 + 少量原始 RSS。本文件由 news_radar.py 生成。</footer>
</div>
<script>
function cp(b){{
  const t=b.getAttribute('data-p');
  navigator.clipboard.writeText(t).then(()=>{{const o=b.textContent;b.textContent='已复制 ✓';setTimeout(()=>b.textContent=o,1600)}})
  .catch(()=>{{const a=document.createElement('textarea');a.value=t;document.body.appendChild(a);a.select();document.execCommand('copy');a.remove();const o=b.textContent;b.textContent='已复制 ✓';setTimeout(()=>b.textContent=o,1600)}});
}}
</script></body></html>"""


def build_push_text(e, a, d, rest, args):
    """WhatsApp / Telegram 推送用的精简版：只放最值得先看的几条 + 清单链接。"""
    now = datetime.now()
    lines = ["【每日选题雷达】%s" % now.strftime("%m-%d %H:%M")]
    picks = []
    for label, arr, n in (("实时/重磅", e, 3), ("业绩/估值", a, 2), ("中国相关", d, 1)):
        arr = arr or []
        for it in arr[:n]:
            picks.append("· %s" % it["title"][:64])
    if picks:
        lines.append("")
        lines.extend(picks)
    url = os.environ.get("RADAR_URL", "").strip()
    if url:
        lines.append("")
        lines.append("完整清单（含复制 Prompt）：" + url)
    return "\n".join(lines)


def _notify_get(url, timeout=20):
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 news-radar"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def push_whatsapp(text):
    """CallMeBot 个人 WhatsApp 推送（非官方、免费）：需 CALLMEBOT_PHONE / CALLMEBOT_APIKEY。"""
    phone = os.environ.get("CALLMEBOT_PHONE", "").strip()
    apikey = os.environ.get("CALLMEBOT_APIKEY", "").strip()
    if not phone or not apikey:
        return False
    # 控制 URL 长度（GET 参数），超长逐段截断
    while True:
        qs = urllib.parse.urlencode({"phone": phone, "text": text, "apikey": apikey})
        if len(qs) <= 3800 or len(text) <= 80:
            break
        text = text[:-24].rstrip() + "…"
    resp = _notify_get("https://api.callmebot.com/whatsapp.php?" + qs)
    low = resp.lower()
    if "error" in low or "invalid" in low:
        print("  ! callmebot: " + resp.replace("\n", " ")[:160])
        return False
    print("  whatsapp sent: " + resp.replace("\n", " ")[:80])
    return True


def push_telegram(text):
    """可选：Telegram Bot 推送，需 TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID。"""
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        return False
    data = json.dumps({"chat_id": chat, "text": text, "disable_web_page_preview": True}).encode("utf-8")
    req = urllib.request.Request(
        "https://api.telegram.org/bot%s/sendMessage" % token,
        data=data, headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        resp = r.read().decode("utf-8", "ignore")
    if '"ok":true' in resp.replace(" ", ""):
        print("  telegram sent")
        return True
    print("  ! telegram: " + resp[:160])
    return False


def notify_all(text):
    sent = False
    for name, fn in (("whatsapp", push_whatsapp), ("telegram", push_telegram)):
        try:
            if fn(text):
                sent = True
        except Exception as ex:
            print("  ! notify %s failed: %s" % (name, str(ex)[:140]))
    if not sent:
        print("  notify skipped: 未配置 CALLMEBOT_PHONE/CALLMEBOT_APIKEY 或 TELEGRAM_*（仅本地预览消息）")
    return sent


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=36)
    ap.add_argument("--top", type=int, default=30)
    ap.add_argument("--per-group", type=int, default=5, help="每组各取几条优选（默认 5，共 A/B/C/D/E 五组）")
    ap.add_argument("--out", default="")
    ap.add_argument("--no-raw", action="store_true")
    ap.add_argument("--no-fast", action="store_true", help="跳过实时快讯层（只跑译题雷达 + 原始源）")
    ap.add_argument("--no-body", action="store_true", help="跳过原文正文抓取（最快，但 Prompt 里没有自动带上的数据）")
    ap.add_argument("--open", action="store_true", help="生成后用默认浏览器打开清单")
    ap.add_argument("--notify", action="store_true", help="生成后推送精选到 WhatsApp(CallMeBot) / Telegram")
    args = ap.parse_args()

    now = datetime.now(timezone.utc)
    all_items, failed = [], 0
    targets = (FEEDS
               + ([] if args.no_fast else [(n, u, 2) for n, u in FAST_FEEDS])
               + ([] if args.no_raw else [(n, u, 1) for n, u in RAW_FEEDS]))

    def pull(t):
        name, url, w = t
        last = ""
        for _ in range(2):
            try:
                return parse_feed(fetch(url), name, w), None
            except Exception as e:
                last = str(e)[:80]
                time.sleep(0.8)
        return [], (name, last)

    with ThreadPoolExecutor(max_workers=8) as ex:
        for got, err in ex.map(pull, targets):
            all_items += got
            if err:
                failed += 1
                print("  ! %s: %s" % err)

    seen, uniq = set(), []
    for it in all_items:
        k = it["id"] or norm_title(it["title"])
        if k in seen:
            continue
        seen.add(k)
        uniq.append(it)

    recent = [it for it in uniq if it["time"] and (now - it["time"]).total_seconds() <= args.hours * 3600]
    # 纯政治 / 地缘 / 非市场议题不进入选题池
    recent = [it for it in recent if not _has_kw(it["title"].lower(), POLITICS_SKIP)]
    for it in recent:
        score(it, now)
    recent.sort(key=lambda x: (-x["score"], x["age"]))
    assign_coverage(recent, limit=200, threshold=0.62)
    recent = dedupe_similar(recent)

    earn = [it for it in recent if it.get("type") == "earnings"]
    fund = [it for it in recent if it.get("type") == "funding"]
    hot = [it for it in recent if it.get("type") in ("breaking", "macro", "other")]
    cn = [it for it in recent if it.get("china")]
    for pool in (cn, hot):
        pool.sort(key=lambda x: (-(x["score"] + (x.get("coverage", 1) - 1) * 4), x["age"]))
    pg = args.per_group

    used_cl = set()

    def pick(pool, n):
        out, seen = [], set(used_cl)
        for it in pool:
            cl = it.get("cluster")
            if cl in seen:
                continue
            seen.add(cl)
            out.append(it)
            if len(out) >= n:
                break
        used_cl.update(x.get("cluster") for x in out)
        return out

    # E 组 = 实时热点 / 重磅：来自分钟级快讯源，或被 3 个以上不同源同时报道的事件
    # 排序 = 评分 + 热度(多源报道)×4 + 实时加成 + 新鲜度加成；
    # 新鲜度必须占主导，否则「被多家转载的昨日旧闻」会挤掉今天的真·即时新闻
    def e_rank(it):
        cov = it.get("coverage", 1)
        age = it.get("age", 99)
        if age <= 2:
            fresh = 12
        elif age <= 6:
            fresh = 8
        elif age <= 12:
            fresh = 4
        elif age <= 24:
            fresh = 0
        else:
            fresh = -8
        return -(it["score"] + (cov - 1) * 4 + (6 if it.get("fast") else 0) + fresh)

    e_pool = [it for it in recent
              if (it.get("fast") or it.get("coverage", 1) >= 3) and it["age"] <= 24]
    e_pool.sort(key=lambda x: (e_rank(x), x["age"]))
    # E 组先挑（最及时 / 最多源报道），再 D 组保证中国话题不被挤掉
    e = pick(e_pool, pg)
    d = pick(cn, pg)
    a, b, c = pick(earn, pg), pick(fund, pg), pick(hot, pg)
    groups = e + d + a + b + c
    used = set(id(x) for x in groups)
    chosen_cl = set(x.get("cluster") for x in groups)
    rest = [it for it in recent if id(it) not in used and it.get("cluster") not in chosen_cl]
    rest = rest[:max(0, args.top - len(groups))]

    # 自动抓原文正文里的数字句，写进每条 Prompt —— 用户不必手工抄数字
    body_ok = 0
    if not args.no_body:
        todo = [it for it in groups + rest if it.get("link")]
        with ThreadPoolExecutor(max_workers=8) as ex:
            excerpts = list(ex.map(lambda it: fetch_body_excerpt(it["link"]), todo))
        for it, ex in zip(todo, excerpts):
            it["body_excerpt"] = ex
            if ex:
                body_ok += 1

    stats = {"fetched": len(all_items), "unique": len(uniq),
             "recent": len(recent), "failed": failed, "china": len(cn),
             "fast": sum(1 for it in recent if it.get("fast")),
             "feeds": len(targets), "bodies": body_ok}
    out = args.out or ("每日选题候选清单_%s.html" % datetime.now().strftime("%Y-%m-%d"))
    with open(out, "w", encoding="utf-8", newline="\n") as f:
        f.write(build_html(a, b, c, d, e, rest, stats, args))
    print("%d fetched / %d unique / %d in window / %d fast / %d china / %d body / %d feeds / %d failed -> %s" %
          (stats["fetched"], stats["unique"], stats["recent"], stats["fast"],
           stats["china"], stats["bodies"], stats["feeds"], failed, out))
    for label, arr, tag in (("E 组 实时热点/重磅", e, "E"), ("A 组 公司业绩/估值", a, "A"),
                            ("B 组 未上市融资/IPO", b, "B"),
                            ("C 组 突发/宏观", c, "C"), ("D 组 中国相关", d, "D")):
        print("%s（%d 条）:" % (label, len(arr)))
        for it in arr:
            print("  [%s] %2d  [%s] %s" % (tag, it["score"], TYPE_LABEL.get(it.get("type"), "其他"), it["title"][:70]))

    if args.notify:
        push_text = build_push_text(e, a, d, rest, args)
        print("---- push text ----")
        print(push_text)
        print("-------------------")
        if not os.environ.get("NOTIFY_DRY"):
            notify_all(push_text)

    if args.open:
        webbrowser.open("file:///" + os.path.abspath(out).replace("\\", "/"))
        print("opened in browser")


if __name__ == "__main__":
    main()

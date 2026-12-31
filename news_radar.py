# -*- coding: utf-8 -*-
"""
X 金融账号 · 每日选题雷达（零第三方依赖）

用法:
    python news_radar.py                 # 抓当天候选，输出 HTML 清单
    python news_radar.py --hours 48      # 放宽时间窗
    python news_radar.py --top 30        # 调整总候选条数（默认 30）
    python news_radar.py --per-group 10  # 每组各取几条优选（默认 10，页面先显示 5 条，另 5 条在「更多」里）
    python news_radar.py --out my.html   # 指定输出文件
    python news_radar.py --notify        # 生成后把精选推到 WhatsApp(CallMeBot) / Telegram（读环境变量）
    python news_radar.py --no-body       # 跳过原文正文抓取（最快，Prompt 不带自动数据）
    python news_radar.py --no-fast       # 跳过实时快讯层
    python news_radar.py --no-raw        # 跳过原始源
    python news_radar.py --no-translate  # 不翻译英文标题（默认把英文标题译成中文，英文原题保留在下行）

做什么:
    1. 拉取三层源：译题雷达（buzzing.cc 分站，含中国话题）
       + 实时层（CNBC / MarketWatch 快讯 / Investing / Google 商业头条与小时级检索）
       + 原始源（FT / Economist / Google 中国财经定向检索）
    2. 按「可解释性」打分：议题 / 数字 / 能力圈 / 来源 / 中国相关 +3 / 时效 / 噪声扣分；
       实时层时效更陡（2h/6h/12h: +6/+4/+2），但只给有议题或数字的条目满额加权
    3. 去重四道：跨源同事件合并（含中英文实体对齐）→ 近似标题去重 → 噪声扣分 → 政治硬排除
    4. 按六组输出清单，组名 = 事件类型 = 速评模板，一一对应：
       E 实时热点/重磅（置顶，跨类型按类型自动套模板）· A 财报/业绩① ·
       B 融资/IPO/资本动作② · C 公司异动/评级/并购/监管③ ·
       D 中国话题⑥ · F 宏观/央行④ · 备选（含行业动态⑤）；
       低公信力站点先剔除，权威源加权并标注「权威源」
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
# ===== 中文译题雷达：只保留通讯社 / 顶级财经媒体分站（有译题延迟，但胜在重磅、可核实）=====
FEEDS = [
    ("国外财经新闻", "https://finance.buzzing.cc/rss.xml", 2),
    ("路透最新", "https://reutersnew.buzzing.cc/rss.xml", 2),
    ("路透精选", "https://reuters.buzzing.cc/rss.xml", 2),
    ("金融时报", "https://ft.buzzing.cc/rss.xml", 2),
    ("华尔街日报", "https://wsj.buzzing.cc/rss.xml", 2),
    ("彭博最新", "https://bloombergnew.buzzing.cc/rss.xml", 2),
    ("经济学人", "https://economist.buzzing.cc/rss.xml", 1),
    ("中国话题", "https://china.buzzing.cc/rss.xml", 2),
]

# 原始源：只保留权威原刊 + 中国定向检索（检索结果按「真实来源」白名单再过一遍）
RAW_FEEDS = [
    ("FT International", "https://www.ft.com/rss/home/international"),
    # 中国相关定向检索（英文权威口径 + 中文市场口径，条目仍按站点来源过滤）
    ("G-ChinaMarkets", "https://news.google.com/rss/search?q=China+stocks+OR+yuan+OR+economy+when:2d&hl=en-US&gl=US&ceid=US:en"),
    ("G-ChinaPolicy", "https://news.google.com/rss/search?q=White+House+China+OR+Trump+China+tariffs+when:2d&hl=en-US&gl=US&ceid=US:en"),
    ("G-ChinaRating", "https://news.google.com/rss/search?q=China+stocks+rating+OR+upgrade+OR+outlook+when:3d&hl=en-US&gl=US&ceid=US:en"),
    ("G-Ashare", "https://news.google.com/rss/search?q=A%E8%82%A1+%E8%AF%84%E7%BA%A7+OR+%E5%A4%96%E8%B5%84+OR+%E4%B8%AD%E5%9B%BD%E8%82%A1%E5%B8%82+when:2d&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"),
]

# ===== 实时层：官方快讯 / 分钟级市场资讯（及时、热点、重磅）=====
# 只保留有编辑部与署名口径的快讯源；观点农场（SeekingAlpha 等）已剔除
FAST_FEEDS = [
    ("CNBC 头条", "https://www.cnbc.com/id/100003114/device/rss/rss.html"),
    ("CNBC 财经", "https://www.cnbc.com/id/10000664/device/rss/rss.html"),
    ("CNBC 经济", "https://www.cnbc.com/id/20910258/device/rss/rss.html"),
    ("MW 快讯", "https://feeds.content.dowjones.io/public/rss/mw_bulletins"),
    ("Investing 市场", "https://www.investing.com/rss/news_25.rss"),
    ("Investing 外汇", "https://www.investing.com/rss/news_1.rss"),
    ("Investing 宏观", "https://www.investing.com/rss/news_95.rss"),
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
    "阿里", "腾讯", "京东", "拼多多", "比亚迪", "宁德时代", "华为", "小米", "字节跳动", "tiktok",
    "china", "chinese", "beijing", "yuan", "renminbi", "a-shares", "a shares",
    "hang seng",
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

# ===== 来源公信力分级（决定「重磅 / 真实 / 可信」）=====
# T1 = 通讯社与顶级财经媒体：有编辑部、有署名、可核实，市场公信力最高
SOURCE_T1 = [
    "reuters", "路透", "bloomberg", "彭博", "financial times", "ft.com", "金融时报",
    "wsj", "wall street journal", "华尔街日报", "cnbc", "marketwatch", "dow jones",
    "associated press", "ap news", "美联社", "nikkei", "日经", "economist", "经济学人",
    "south china morning post", "scmp", "bbc", "al jazeera", "politico", "the guardian",
    "cnn business", "财新", "财联社", "第一财经", "21财经", "证券时报", "上海证券报",
    "中国证券报", "证券日报", "每日经济新闻", "路透社",
]
# T2 = 可信但带观点 / 行情属性的财经媒体，只作补充
SOURCE_T2 = [
    "yahoo finance", "雅虎财经", "business insider", "investing", "barron", "nasdaq",
    "forbes", "fortune", "cnn", "同花顺", "界面新闻", "澎湃", "36氪", "钛媒体", "第一财经网",
]
# 低公信力 / 荐股观点农场 / 内容农场 / 官媒评论稿：直接剔除，不进候选池
SOURCE_BLOCK = [
    "motley fool", "thestreet", "investor's business daily", "benzinga", "tipranks",
    "simply wall st", "zacks", "seeking alpha", "stocktwits", "marketbeat", "gurufocus",
    "insider monkey", "247wallst", "the motley fool", "investing.com 分析",
    "global times", "chinadaily", "china daily", "dailysabah", "business recorder",
    "euronews", "oilprice.com", "biggo finance", "中华网", "证券之星", "上海有色金属网", "东方财富号", "和讯", "金融界",
    "百家号", "搜狐号", "网易号", "今日头条", "微信公众号", "雪球", "股吧", "淘股吧",
    "和讯网", "金融界网站",
]


def source_tier(it):
    """返回 1(T1权威) / 2(T2可信) / 0(未识别) / -1(黑名单剔除)。"""
    s = ((it.get("source") or "") + " " + (it.get("feed") or "")).lower()
    if any(b in s for b in SOURCE_BLOCK):
        return -1
    if any(t in s for t in SOURCE_T1):
        return 1
    if any(t in s for t in SOURCE_T2):
        return 2
    return 0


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
    # 非市场社会新闻 / 深度闲评（不是可点评的金融事件）
    "奥运", "索赔", "不当起诉", "运动员", "the price of", "秘密武器", "刷屏",
    "earnings calendar", "财报日历", "日历", "morning wrap", "wrap |", "捐赠",
]

# ===== 事件分类：按「这条新闻能写出什么」判定，而不是按标题里出现了什么词 =====
# 核心修正：IPO / 上市 常作时间状语（「创 IPO 以来最大跌幅」「上市后六连涨」），
# 那是已上市公司的股价异动，不是融资事件，绝不能进「一级市场 / 融资 IPO」组。
IPO_AS_TIME = [
    "ipo以来", "ipo後", "ipo后", "自ipo", "上市以来", "上市后", "上市首日", "自上市",
    "since its ipo", "since ipo", "post-ipo", "after its ipo", "since listing",
]

T_EARN = [
    "财报", "业绩", "营收", "净利润", "利润", "盈利", "毛利", "毛利率", "经营利润",
    "指引", "每股收益", "EPS", "销售额", "季度业绩", "年报", "季报",
    "earnings", "revenue", "guidance", "profit", "gross margin", "operating margin",
    "eps", "quarterly results", "topped estimates",
]

# 一级市场：只认「融资事件」本身，不认孤立的 估值 / IPO / 上市 字样
T_FUND = [
    "融资", "领投", "参投", "投前", "投后", "天使轮", "种子轮", "a轮", "b轮", "c轮", "d轮",
    "独角兽", "递表", "招股", "基石", "募资", "申请上市", "拟上市", "启动ipo", "申请ipo",
    "ipo定价", "提交ipo", "上市申请", "挂牌", "投后估值", "估值达", "估值超", "轮融资",
    "funding", "series a", "series b", "series c", "series d",
    "unicorn", "files for ipo", "ipo filing", "ipo plans", "plans ipo", "prices ipo",
    "valuation of", "pre-ipo", "funding round", "seed round",
    "raises $", "raised $", "配股", "增发", "再融资",
]

# 强 IPO / 融资事件词：优先于财报词（例「递表港交所：毛利率腰斩」应进 B 组而不是 A 组）
T_FUND_STRONG = [
    "递表", "招股", "募资", "申请上市", "拟上市", "启动ipo", "申请ipo", "ipo定价",
    "提交ipo", "上市申请", "基石", "轮融资", "领投", "参投", "投后估值",
    "files for ipo", "ipo filing", "ipo plans", "plans ipo", "prices ipo",
    "funding round", "series a", "series b", "series c",
]

# 公司异动 / 评级 / 并购 / 监管突发：X 上最容易出「重磅 + 可分析」的一类
T_CORPORATE = [
    "股价", "大涨", "暴跌", "反弹", "创新高", "创新低", "连涨", "连跌", "涨超", "跌超",
    "市值蒸发", "市值缩水", "涨幅", "跌幅", "跳水", "拉升", "回撤", "跌停", "涨停",
    "禁售期", "解禁", "锁定期", "禁售期到期",
    "评级", "上调至", "下调至", "目标价", "首次覆盖", "升评", "降评",
    "关税", "贸易规则", "出口管制", "制裁", "产业政策",
    "回购", "分红", "派息", "拆股", "财报电话会", "buyback", "dividend",
    "收购", "并购", "合并", "要约", "拆分", "分拆", "出售资产", "私有化",
    "调查", "起诉", "诉讼", "罚款", "处罚", "反垄断", "制裁", "禁令", "召回", "罢工",
    "辞职", "离职", "免职", "破产", "违约", "黑客", "数据泄露", "事故", "爆炸", "火灾",
    "崩盘", "闪崩", "熔断", "宕机", "欺诈", "造假", "审计", "丑闻",
    "shares", "stock", "stocks", "rally", "slump", "plunge", "surge", "tumble", "tumbles", "soars", "slides",
    "lockup", "lockups", "lock-up", "lockups expire",
    "record high", "record low", "selloff", "sell-off", "market cap", "biggest drop",
    "worst drop", "drop", "streak", "snaps", "decline", "slides", "drops", "falls",
    "upgrade", "downgrade", "price target", "rating",
    "merger", "acquisition", "acquire", "takeover", "spinoff", "divest",
    "lawsuit", "probe", "investigation", "antitrust", "ftc", "doj", "sec", "tariff",
    "trade rules", "export controls",
    "recall", "strike", "resign", "bankruptcy", "default", "fraud", "hack", "breach",
    "outage", "shutdown", "scandal",
]

T_MACRO = [
    "CPI", "PPI", "PCE", "非农", "就业", "失业率", "GDP", "PMI", "美联储", "FOMC",
    "点阵图", "利率", "加息", "降息", "通胀", "通缩", "国债", "收益率",
    "央行", "欧央行", "日本央行", "英国央行", "零售销售", "工业产出", "社融", "财政", "预算",
    "美元指数", "汇率", "LPR", "降准", "增长预期", "通胀预期", "利率预期", "经济预期",
    "展望", "经济增长预期", "薪资", "工资", "劳动力",
    "inflation", "fed", "rate", "yield", "treasury", "payroll", "jobs",
    "gdp", "pmi", "central bank", "ecb", "boj", "retail sales", "forecast", "outlook",
    "wages", "labor market",
]

TYPE_LABEL = {
    "earnings": "财报·业绩", "funding": "融资·IPO·资本动作",
    "corporate": "公司异动·并购监管", "macro": "宏观·央行",
    "china": "中国话题", "other": "行业动态",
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
    # 先剥掉「IPO以来 / 上市后」这类时间状语，避免已上市公司股价异动被误判为融资事件
    tl = title.lower()
    for k in IPO_AS_TIME:
        tl = tl.replace(k, " ")
    # 优先级：强 IPO/融资事件 > 硬数据财报 > 一级市场其它融资 > 宏观央行 > 公司异动/监管 > 行业动态
    if _has_kw(tl, T_FUND_STRONG):
        return "funding"
    if _has_kw(tl, T_EARN):
        return "earnings"
    if _has_kw(tl, T_FUND):
        return "funding"
    if _has_kw(tl, T_MACRO):
        return "macro"
    if _has_kw(tl, T_CORPORATE):
        return "corporate"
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
            raw = r.read(900000).decode("utf-8", "replace")
    except Exception:
        return ""
    out = []

    def add(t, prefix="", need_num=True):
        t = strip_tags(t)
        if not (25 <= len(t) <= 420):
            return
        if need_num and not re.search(r"\d", t):
            return
        if any(n in t.lower() for n in BODY_NOISE):
            return
        line = ("- " + prefix + t).strip()
        if line not in out:
            out.append(line)

    # ① meta description / og:description：最稳，通常直接带关键数字（没数字也算官方摘要，照收）
    for pat in (r'<meta[^>]+(?:property|name)="(?:og:)?description"[^>]+content="([^"]+)"',
                r'<meta[^>]+content="([^"]+)"[^>]+(?:property|name)="(?:og:)?description"'):
        for v in re.findall(pat, raw, re.I):
            add(v, "原文摘要：", need_num=False)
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
        # Google News / RSS 2.0 会把真实站点放在 <source>CNBC</source>，
        # 拿它当来源才能判断公信力、也才能在推文里正确引用来源
        src_name = ""
        se = e.find("source")
        if se is None:
            se = e.find(ATOM + "source")
        if se is not None:
            src_name = (se.text or "").strip()
            if not src_name:
                te = se.find("title")
                if te is None:
                    te = se.find(ATOM + "title")
                if te is not None:
                    src_name = (te.text or "").strip()
        eid = txt("id", "guid") or link or title
        items.append({
            "title": title,
            "summary": summary,
            "link": link,
            "time": published,
            "feed": feed_name,
            "source": src_name or cat or feed_name,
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
    # 中国相关判定：标题命中强实体词，或来自中国定向源且标题/原题里确有中国实体
    # （避免「关税 / 出口管制」这类泛市场词把无关新闻塞进中国话题组）
    tl = it["title"].lower()
    blob_c = (it["title"] + " " + (it.get("summary") or "")).lower()
    china = _has_kw(tl, CHINA_KW) or (it["feed"] in CHINA_FEEDS and _has_kw(blob_c, CHINA_KW))
    it["china"] = china
    s = min(len(t), 4) * 3 + min(len(d), 4) * 2 + min(len(c), 3)
    # 来源公信力：T1 通讯社/顶级财经媒体 +4，T2 可信补充 +1，未识别 -1，黑名单在候选池外剔除
    tier = source_tier(it)
    it["tier"] = tier
    if tier == 1:
        s += 4
    elif tier == 2:
        s += 1
    elif tier == 0:
        s -= 1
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


PROMPT_HEAD = """你是 X 上中文金融资讯账号的「嘴替」写作助手。任务：把下面这条新闻材料改写成一条 250–400 字的原创速评帖。

【风格人设（重要）】
- 像一个在金融圈混了几年、脑子清醒、嘴有点损但说话有分寸的老哥，在群里跟朋友聊刚看到的新闻：不端着、不念研报、不说 AI 腔。
- 第 1、2 段把事实交代清楚（短、准、带来源）；第 3 段「怎么看」是整帖的灵魂：要有态度、有画面感、像人说的话。
- 排版像群聊不像研报：四段骨架是默认不是铁律（可弹性、可省段），每段内部拆成 1–5 个短行、别每段一样长，数字单独成行；开头要有钩子、结尾要留能接话的口子；语气跟着这条新闻的事走（出了事 / 好事 / 数据 / 政策各不一样，见文末「应景」）；直接输出能粘贴发布的纯文本，不要 markdown 加粗，也不要打印带编号的段名。
- 可以吐槽、可以打比方、可以反问、可以自嘲（例：「这估值，我看了都替后面进场的人捏把汗」「说白了就是…」「换我是老板，我也这么干」），但**每句俏皮话后面都要有一个能核实的理由撑着**，不许为了好玩牺牲事实。
- 可以损事、损操作、损估值；**对公开人物、大公司老板可以轻度调侃、起外号**（「老黄」「这哥们」这类，但别无脑黑），不骂脏话、不拿别人的不幸或病痛开玩笑、不造谣。**公开报道里的人物关系、私人往事（包括私生活方面的公开报道）可以写**——只要材料或「补充背景」里写明，就按原样引用、点名信源（「据 XX 报道」），它是这条商业新闻为什么受关注的背景；不添油加醋、不评价私德、不拿它当给人定罪的证据。

发帖要求：及时、真实、可核实、分析正确。粉丝是因为看到「重磅消息 + 一句说得通的我的看法」才关注的，所以第 1 段必须写清来源（哪家媒体），数字必须来自材料，第 3 段必须有明确的看法和理由（直接说看法，不要报「可信 / 存疑」这类立场标签）；**正文不用写时间**——不写「X 小时前」，也不写日期，直接「路透社报道」就行，读起来更自然。

【材料】
标题：{title}
来源：{source}
原文：{link}
【原文数据（脚本自动抓取，可直接引用，不用手工抄）】
{body}

【材料怎么用（重要）】
- 上面「原文」那一行只是给你核对用的链接，**你读不到它的内容**：不许假装读过、不许写「报道提到…」「原文里说…」，不许凭链接或标题猜里面写了什么，也不许拿你记忆里的同类新闻来补内容。
- 事实优先级：下面的「原文正文（用户粘贴）」>「补充背景」>「原文数据（脚本抓取）」> 中文标题。有正文时以正文为准，标题只用来点题，不许和正文矛盾；补充背景里的公开事实可引用，但不许延伸。
- 没有正文、也没有补充背景时，只按材料里写明的事实写，不许扩写范围、不许补主体、数量、跌幅和机制解释（见「范围不许扩写」）。
"""

PROMPT_BODY = {
    "earnings": """【类型 ①：公司业绩 / 估值】
【输出结构，四段骨架 + 短行排版，总 250–400 字】
1 发生了什么：60 字内一句话——哪家公司、什么数字（营收 / 利润 / 指引）、跟预期比怎么样、来源；数字单独成行
2 影响谁：说清落在谁头上（同行 / 上游 / 该股估值 / 整个行业预期），对象要具体；可以用「对【谁】来说」也可直接陈述，别硬套句式；写不出具体对象 = 这段没想明白
3 怎么看：直接说看法，不报立场标签——给一句具体、能看懂的判断（例「利润是挤出来的，不是卖出来的」），1 条可核实理由 + 一句收尾（反问或「相当于…」算账，只用材料里的数字），但别写成固定三件套；语气按「应景」走，财报冷面拆数字、别抒情（语气例：「营收没怎么动全靠砍成本，这种好看撑不了几个季度」）
4 接下来看：只在材料里有明确可验证的后续节点时才写（下季指引 / 下次财报 / 某个数据，说得出名字或日期）+ 一句反问或「欢迎一起探讨」；没有明确节点就整段省略不写，绝不写「看后续有没有说法」「值得关注后续」这种空话""",

    "funding": """【类型 ②：融资 / IPO / 上市与资本动作】
【输出结构，四段骨架 + 短行排版，总 250–400 字】
1 融资事实：一句话说完——谁 · 多少钱 · 估值 / 轮次 · 谁投的（缺哪项写「未披露」，不要编）
2 这意味着什么：估值比上一轮贵还是便宜 / 钱要烧在哪 / 谁在跟投——有对比写对比，没有写「无对比数据」；不写没有对象的空话
3 怎么看：直接说看法，不报立场标签——给一句具体判断（贵不贵 / 挤不挤 / 这钱够不够烧），1 条可核实理由 + 一句收尾（反问或算账式折算），别写成固定三件套；语气按「应景」走，融资类可以带着吐槽算账（语气例：「上一轮还是 30 亿，转眼 110 亿，中间隔了不到一年——故事没变，价格先涨了三倍」）
4 接下来看：只在材料里有明确后续节点时才写（下一轮融资 / 上市进展 / 盈利转正，说得出具体事件）+ 一句反问或「欢迎一起探讨」；没有明确节点就整段省略不写，绝不写「看后续进展」这种空话""",

    "corporate": """【类型 ③：公司异动 / 评级 / 并购 / 监管】
【输出结构，四段骨架 + 短行排版，总 250–400 字】
1 发生了什么：60 字内——谁、什么事、关键数字（涨跌幅度 / 金额 / 评级变动）、来源；不复制原文句子，不把「未证实」写成「已确认」
2 影响谁：说清落在谁头上、改了哪类资产 / 板块 / 估值预期；可以用「对【谁】来说」也可直接陈述，别硬套；不揣测动机
3 怎么看：直接说看法，不报立场标签——给一句具体判断，1 条可核实理由 + 一句收尾（反问或算账式折算），别写成固定三件套；若是被查 / 被控 / 罚款 / 违规这类「出了事」的新闻，按「应景」走：带点真实的意外和追问，别写成合规报告（语气例：「这点罚款对巨头就是停车费，但肯开这张单说明后面还有续集——真该盯的是下一次整改要求」）
4 接下来看：只在材料里有明确可验证的后续节点时才写（下次财报 / 官方表态 / 监管结果 / 下一次数据，说得出名字或日期）+ 一句反问或「欢迎一起探讨」；没有明确节点就整段省略不写，绝不写「看后续有没有说法」这种空话""",

    "macro": """【类型 ④：宏观数据 / 政策】
【输出结构，四段骨架 + 短行排版，总 250–400 字】
1 数据事实：一句话——哪个数据、实际值、预期值 / 前值、来源（没有预期就写「无一致预期」）
2 影响谁：这个数字动的是哪条预期（降息路径 / 增长 / 通胀 / 汇率），说清落到谁头上；可以用「对【谁】来说」也可直接陈述，别硬套
3 怎么看：直接说看法，不报立场标签——给一句具体判断（这数字硬不硬 / 会不会改路径），1 条可核实理由 + 一句收尾（反问或算账式折算），别写成固定三件套；语气按「应景」走，数据类冷面拆数字、别抒情（语气例：「数字看着还行，但细项一拆全靠服务撑着，商品那头已经软了——别急着喊软着陆」）
4 接下来看：只在材料里明确提到了下一个数据或会议时才写（写名字，如「下次 FOMC」「下月 CPI」）+ 一句反问或「欢迎一起探讨」；没有明确节点就整段省略不写，绝不写「看后续数据」这种空话""",

    "china": """【类型 ⑥：中国话题（政策言论 / 评级 / 市场含义）】
【输出结构，四段骨架 + 短行排版，总 250–400 字】
1 谁说了什么：60 字内——主体（机构 / 官方 / 媒体）、事情 / 原话要点、来源；只转述已公开表述，不改写、不引申、不加形容词
2 影响落在哪儿：说清哪类行业 / 公司 / 资产 / 成本受影响（例：出口链、中概股、人民币、芯片、关税成本），可以用「对【谁】来说」也可直接陈述，别硬套；不评价政策立场、不做制度层面判断
3 怎么看：直接说看法，不报立场标签——给一句具体判断，1 条可核实理由 + 一句收尾（反问或算账式折算），别写成固定三件套；可以就商事事实、具体企业、商人或政策落地的商业后果聊点务实看法，允许吐槽、反问、打比方；但不捏造事实、不评论国家重点人物、不做主权 / 制度 / 地缘政治层面判断（语气例：「这话市场早就听过了，真金白银还没动——已计价的部分就别当成新利好」）
4 接下来看：只在材料里有明确可验证的后续节点时才写（官方后续表态 / 下一个数据 / 下次财报 / 机构正式报告，说得出名字或时间）+ 一句反问或「欢迎一起探讨」；没有明确节点就整段省略不写，绝不写「看后续有没有说法」这种空话""",

    "other": """【类型 ⑤：行业 / 公司动态（诉讼 / 调查 / 监管 / 合作 / 人事 / 其他）】
【输出结构，四段骨架是默认可弹性，短行排版，总 250–400 字】
1 发生了什么：60 字内一句话——谁 + 什么事 + 来源；数字扎眼就单独成行，别埋进长句
2 影响落在谁头上：点明具体行业 / 公司 / 资产 / 成本会怎样（可以用「对…来说」也可直接说，别硬套）
3 怎么看：直接说看法，不报立场标签——一句具体判断 + 1 条可核实理由 + 一句收尾（反问或算账），别写成固定三件套；是出了事（被查 / 被控 / 犯罪所得 / 没收 / 罚款 / 爆雷）的，按「应景」走：语气带真实的意外和追问，直接从最扎眼的事实或数字切入，别写成合规报告
4 接下来看：只在材料里有明确可观察的后续节点时才写 + 一句反问或「欢迎一起探讨」；没有明确节点就整段省略不写，绝不写「看后续」这种空话""",
}

PROMPT_TONE = """
【应景——先判断这条是什么事，再决定怎么说话（别一套模板打天下）】
- 落笔前先给这条新闻定个「事」：是出了事（被查 / 被控 / 犯罪所得 / 没收 / 罚款 / 爆雷 / 违规 / 诉讼）、是好事（签约 / 突破 / 放行 / 合作）、是数字（财报 / 宏观数据）、是政策落地、还是融资 / IPO。
- 出了事（被查 / 被控 / 犯罪 / 没收 / 罚款 / 爆雷 / 违规）：语气要带真实的意外和追问，别写成冷静的合规分析。可以直接从最扎眼的事实或数字切入——先把这条材料里的金额 / 数量 / 比例甩出来，再补一句人话（例：「X 台服务器、X 亿美元，这笔账算到了前客户头上」——换成这条新闻自己的数字，只写材料里有的），再点明这牵到谁、后面还要查什么；不要「对 A 来说…对 B 来说…」连排成排比，不要每段等长，不要「合规成本会落到每一批设备的来源审查上」这种咨询报告腔。
- 好事 / 放行 / 突破：语气可以爽快一点，先给结果和受益方，允许带点「终于」「这波」。
- 财报 / 数据：冷面拆数字，拿对比说话，别抒情。
- 政策 / 宏观 / 贸易：直白讲后果落在哪一环，少绕弯。
- 融资 / IPO：算账里带吐槽——贵不贵、挤不挤、钱烧在哪。
- 结构按事调整：四段骨架是默认不是铁律。出了事的新闻可以走「钩子 + 硬事实 + 数字 + 谁被牵出来 + 一句追问」，第 2 段不必硬套「对【谁】来说」句式；允许某段只写一行、某段写成两句短话，别每段都凑成一样长的「结论 + 理由 + 反问」三件套。
- 反模板味自检（每次写完过一遍）：①「对…来说」全文最多两句，别在同一段里连排成排比（同一段出现两次也算违规）——能直接说「Nvidia 的渠道审查会更紧」就别套句式；②别做「金额 ÷ 数量 = 单价」的自算折算——材料自己给了单价 / 均价就直接用，材料没给的，「平均一台…」「摊下来每台…」这类除法句删掉，更不许为凑算账另起一段；③段与段之间要有起伏，一句短话可以独立成行，但别写「这笔账，后面还得有人接着算」这种没信息的空总结句；④钩子要配得上事件情绪——出了事的用「这数字…」「说真的…」「这笔账…」这类真实反应（必须落在事实上），别硬套「大家有没有发现」「说白了」；⑤结尾别只挂一句光秃秃的「欢迎一起探讨。」——主力是用一句带问号的真反问收尾（反问要让人有话说，不是「欢迎讨论」的变体），偶尔也可以一句短评价收尾、换着来，别篇篇同一款；没有反问就不写「欢迎一起探讨」。
- 应景只改语气、结构和节奏，事实与红线一条不放宽：不编数字、不添细节、不碰人物红线、不写立场标签，照旧。
"""

PROMPT_CLARITY = """
【说清楚（最高优先级——读者三秒内要能看懂你在说什么）】
- 每段都要有能站住的意思，别铺垫、别绕：第一句尽量把结论或最扎眼的事实摆出来（第 1 段的钩子除外）。
- 每段必须有一个具体名词：哪家公司 / 哪个行业 / 哪类资产 / 哪项成本 / 哪个政策名。一段里找不出一个具体对象 = 没写清楚，重写。
- 第 2 段必须说清影响落在谁头上（具体行业 / 公司 / 资产 / 成本）。可以用「对【谁】来说，【什么会怎样】」把话说白，但不是每句都要套这个句式；出了事（被查 / 被控 / 违规）的新闻、以及「应景」段落里不强制，点到具体对象、说清会怎样就够了。
- 不许写空话：「影响的是预期」「对市场有影响」「值得关注」「要看后续」——没有对象的句子一律删；「这笔账，后面还得有人接着算」「后面就看怎么走」这种没信息的总结句也删，删完字数不够就把看法写具体，别拿废话凑。
- 不许写元话语：不写「标题就这些」「标题写的是」「标题只给了这两个节点」「标题没展开」「正文没展开」「材料有限」「信息量不够」「先说结论」「只看标题的人」「我的看法是存疑 / 不确定」「这条信息不足」。**正文里连「标题」两个字都不许出现**——读者知道自己在看新闻标题，不用你替他复述；你是在发帖，不是在汇报材料缺什么。材料少就把结论说窄、说具体，别拿「不知道」当观点。
- 「我怎么看」**直接说看法，不要报立场**：第一句就是一句具体、能看懂的判断（例「承诺的钱不是到账的钱」「法案要签，报复的话也先放出来了」），后面才是理由；**不写「可信 / 已计价 / 过度反应 / 短期噪音 / 存疑」这类立场标签，也不写「这事可信」「我的立场是…」「我给短期噪音」**——读者要的是看法本身，不是给看法贴个分类。不许写「存疑 / 不确定 / 不好说 / 有待观察」这种和稀泥的话；真拿不准就别硬下判断，改说材料里能核实的实在影响、会落到谁头上的具体后果、一条站得住的道理。宁可少一句判断，也不拿标签凑数。
- 对象尺度要匹配：第 2、3 段里的具体对象，要和这条新闻的层级对得上。国家 / 政策 / 法案 / 贸易 / 央行层面的事件，就写行业、公司、资产、成本、订单、交付、汇率这类同尺度对象，**别把影响落到「采购负责人」「外贸业务员」「仓库主管」这种执行层小角色，也别用「换你是采购负责人…」「别等签字那天才翻供应商名单」这种小视角反问**；企业层面的事（财报 / 融资 / 公司异动）才写公司、供应商、采购、老板这类对象。尺度错配比不写对象更出戏。
- 「接下来看」只写**明确、可验证的后续节点**：材料里写明的日期、会议、数据发布、财报、官方表态、审批 / 投票节点，要说得出名字或时间。材料里没有明确节点，就**整段省略不写**（宁可只写三段），绝不写「看后续有没有说法」「后续报道会不会写清楚」「值得持续关注」这类没着落的话。
- 第 2 段和第 3 段不许说同一句话；一段只讲一个意思，一句不超过 30 字。
"""

PROMPT_SCOPE = """
【范围不许扩写（材料只给一句时最容易写歪，务必遵守）】
- 材料里的主体是什么就写什么，**别把局部说成整体**：说「香港科技股」不等于「所有港股 / 整个板块 / 全市场」，不许写「集体」「普遍」「全面」「普跌」「板块整体」这类把范围放大的词；反过来，材料（含补充背景）没给具体公司名、数量、跌幅，就不许自己点名、不许写「三只 / 数只」、不许补百分比或涨跌幅度。
- 如果「原文正文（用户粘贴）」或「补充背景」里给了具体公司名、数量、跌幅，就以它们为准写具体对象，标题里泛化的集合名词不要再拿来定范围；但也不许从这几家再扩成整个板块。
- 集合名词（港股 / 科技股 / 中概股 / 市场 / 行业 / 板块）只按字面用一次当主体，不许拿它做板块级推演，也不许把影响扩到材料没提过的同板块公司。
- 机制常识不是材料：像解禁 / 禁售期到期「意味着早期股东和员工能卖了」「浮盈变成可卖的股票」「一年前 IPO 定价撑住的估值」这类解释，材料没写就别当事实陈述；看法段可以讲道理，但要落在判断上，别伪装成报道里的内容。
- 事实段只写这一句字面能核实的信息（谁 / 什么事 / 哪家媒体报的）；看法和反问可以展开，但落点必须还在这一句给的主体上，别中途换成更大的对象。材料只有一句时，宁可把帖子写窄、写具体，也不要靠常识把范围撑大。
"""

PROMPT_USER_BG = """
<<USER_BG_START>>
【补充背景（用户自己补的、已核对；和原文数据同等效力，可引用其中公开事实——包括公开报道的人物关系、私人往事，但不许延伸、不许再加这段以外的背景）】
<<USER_BG>>
<<USER_BG_END>>
"""

PROMPT_FOOT = """
【去 AI 味（第 3 段尤其要做到）】
- 套话禁用：综上所述、总的来说、值得关注、不容忽视、引发热议、无疑、或将、彰显、凸显、赋能、双刃剑、耐人寻味、值得玩味、堪称、可见一斑、深度融合、生态闭环、格局重塑
- 句子要短，允许口语：「说白了」「换我是…」「这波」「有点离谱」「话说回来」「别急着…」「讲真」
- 形容词少一点，动词和数字多一点；别写「这很重要」，要写清「重要在哪」
- 可以损事、损估值、损操作、轻度调侃公开人物和大公司老板（起外号可以，别骂脏话）；不拿别人的不幸或病痛开玩笑、不造谣（公开报道过的人物关系 / 私生活背景可以引用，按材料与补充背景原样写、注明信源，不评价私德）

【硬性禁止】
- 不写买卖点位、目标价、加减仓建议，不出现「建议买入/卖出/抄作业」
- 不承诺收益，不用「稳赚/必涨/内幕」
- 不编造任何数字；材料里没有的数字不要自己补、不要推测
- 不复制快讯原文或他人图表句子，不做多来源汇编
- 不用「重磅/炸裂/刚刚/速看」等资讯号话术，不用 emoji
- 不写「据悉 / 网传 / 消息人士」等无法核实的来源；来源只写材料里给的这一家
- 人物关系 / 私生活类内容：**只许引用材料或「补充背景」里已写明、并注明出处（「据 XX 报道」）的公开报道事实**——它是商业事件的背景，可以写；不许自己脑补关系细节、不许把传闻写成实锤、不评价私德、不嘲讽当事人、不拿它当给人定罪的证据
- 数字、时间、机构名称必须与材料一致；材料里没有的一律不补、不推测
- **只写材料里有的（最重要，违反即废稿）**：材料只给了一句新闻时，只写这一句能核实的事实（谁 / 什么事 / 哪家媒体报的）；行业背景、历史事件与日期、产能占比、股价涨跌幅、公司名（如 MP Materials、USAR）等材料里没有的，一律不补、不凭记忆回忆——宁可少写一句，也不补一个细节
- **正文不出现英文原题、不出现英文句子**（中文媒体名 / 机构缩写 / 数字除外），也不说「标题里写着」——直接用自己的话把这条事实说出来就行
- 正文不提时间：不写「X 小时前 / X 分钟前」，也不写报道日期——只说「路透社报道」；钩子、看法、可观察点都别靠时间凑
- 材料里没有的百分比、涨跌幅、日期、公司名，一个都不许出现；第 3 段的「算账」只能用材料里已有的数字，材料里没有就改用纯反问
- **尽量别做除法折算**：材料自己给了单价 / 均价 / 每台多少，可以直接用；材料没给的，别自己拿金额 ÷ 数量算「平均一台 XX」「摊下来每台 XX」——更不许为凑算账另起一段
- **不写没信息的空尾句**：「这笔账，后面还得有人接着算」「后面就看怎么走了」「时间会给出答案」这类删掉；「欢迎一起探讨」不许单独一行悬空，必须跟在一句带问号的反问后面，没写反问就别写它

【发帖前核实（不用抄数字，只对照原文看一眼）】
最后单独一行列出：本帖用到的数字 + 各自出处（出处写「路透社报道」「公司财报」这类，**不写「标题」两个字**），提醒我核对数值、口径（同比/环比、调整后/GAAP）与期间是否一致。"""

CHINA_GUARD = """
【中国相关类边界：可以讨论，但守住事实与人物红线（务必遵守）】
- 可以参与政策 / 商事话题讨论：就材料里公开可核实的事实，聊具体企业、商人、行业里的小人物以及政策落地的商业后果，允许吐槽、反问、打比方、说点不客气但站得住的话
- 不捏造事实：不补写材料里没有的细节、数字、时间、机构名；不把「未证实」写成「已确认」；不写「据悉 / 网传 / 消息人士」；俏皮话后面必须有可核实理由撑着
- 不评论国家重点人物：不评价、不揣测、不调侃、不做人身评论；材料里出现的名字只作为事实主体原样转述，不延伸
- 不做地缘政治、主权、制度层面的判断与评价，不碰涉台、主权、军事、选举等争议议题
- 不猜测动机，不用「意图」「施压」「让步」「认怂」等无法核实的判断词，也不写「说明两边都愿意…」这类替一方解读意愿的句子（只讲发生了什么，不解释对方心里怎么想）；不用情绪化、对立性、戏剧化措辞（如「摊牌」「硬刚」「开撕」「跪了」），不人身攻击、不开盒；不引申官方未公开表态的内容
- 有争议的表述一律标注「据 X 报道」，并回到原文核对"""

PROMPT_LAYOUT = """
【排版与钩子（六套模板共用，来自中文金融高流量帖实测，务必遵守）】
- 四段骨架是默认不是铁律（「接下来看」没有明确后续节点时可整段省略，只剩三段；出了事的新闻可按「应景」调整段序），每段拆成 1–5 个短行、别每段凑成一样长，一行一个意思；全帖约 10–16 行、每行 20–30 字，段与段之间空一行（总字数仍守 250–400 字，别写超）
- 直接输出可粘贴发布的纯文本：四段之间空行就行；**不要打印带编号的段名**（别写「1. 谁说了什么」「2 市场含义」「**1. 谁说了什么**」），也不要 markdown 的 ** 加粗、# 标题、- 列表符号。不过**无编号的口语引导词可以保留**——第 3 段开头优先写「怎么看：」（去掉「我」，像把问题递给读者，X 友更容易接话），「我怎么看：」也可以；第 4 段写「接下来看：」；别写「第三部分」「综上所述」这类书面路标
- 数字单独成行，或串成对比、折成一句人话；别把三四个数字塞进同一句长句里
- 第 1 段开头先来一句钩子再交代事实：「大家有没有发现…」「说白了…」「感觉市场对这块讨论并不多：」挑一个；但钩子要配得上事件情绪——**出了事（被查 / 被控 / 犯罪所得 / 没收 / 罚款 / 爆雷）的新闻可以直接甩最扎眼的事实或数字开头**，别硬套上面三句；钩子必须是材料里对得上的事实或一个真问题，不要凭空替市场下判断（材料没有行情数据，就别写「市场定价比新闻热闹」「早就被交易过了」）
- 第 3 段直接给一句具体看法，不报立场标签（不许「可信 / 存疑」这类词）；拿不准就不硬下判断，改说实在的影响；结尾主力用一句**带问号的**可接话反问（也可用「相当于…」的算账式折算，但材料没给单价就别自己算、不另起一段），偶尔换一句短评价收尾、别篇篇同一个零件；折算只能用材料里已有的数字，材料里没有就换成纯反问，绝不为凑算账去编数字，也不要拿记忆里的历史行情当论据；段名只负责开口，真正把 X 友拉进来的是结尾那句反问，别只改段名不写反问
- 第 4 段只写明确、可验证的后续节点（日期 / 会议 / 数据 / 财报，说得出名字或时间），后面跟一句反问或「欢迎一起探讨」把讨论引出来；**没有明确节点就整段别写**（宁可不写，也不拿「看后续」凑数）——省略时全帖就用第 3 段结尾那句带问号的反问（或短评价）收尾，不要孤零零挂一行「欢迎一起探讨。」；X 原创收益看认证首页曝光与互动，评论权重高于点赞，能接话的结尾比写得漂亮更值钱
- 短行排版与「应景」的弹性不改变事实与红线要求；上面四段的具体要求与本段同时生效，有冲突时以事实与红线为准"""

# 模板⑦：每周 1 条合集 / 工具长帖（不对应清单里的任何组，独立品类）
WEEKLY_LONG_PROMPT = """你是 X 上中文金融资讯账号的「嘴替」写作助手。任务：写一条 800 字以上的每周长帖，不是单条新闻速评。

【两个选题，挑一个】
A「本周我最看错 / 看对的 3 条」：从本周清单里挑 3 条，编号分点，每条写「当时我怎么判断 → 后来怎么走 → 现在承认什么」；看错了就公开认错，别装对
B「我这套信息雷达怎么搭的」：讲清每天怎么找新闻、怎么筛源、怎么去重、怎么核对数字，写成别人能照着做的工具帖

【排版与语气】
- 800–2500 字，短行排版：每行 25–35 字、全帖 25 行以上，段间空一行；编号分点用 1 / 2 / 3，别写成一整块；输出纯文本，不要 markdown 加粗或标题符号
- 开头一句钩子或预告式第一人称（「我刚把本周的清单翻了一遍…」）；结尾一句反问或「欢迎一起探讨」把评论引出来
- 像在金融圈混了几年的老哥在群里复盘：说人话、可以自嘲、可以吐槽，别念研报、别写 AI 腔

【硬性禁止（与每日速评同一条底线）】
- 不编造任何数字、时间、机构名；只写本周清单与原文里出现过的事实，记不清就写「这条我没记准，跳过」
- 不写买卖点位、目标价、加减仓建议，不承诺收益，不用「稳赚/必涨/内幕」
- 不写「据悉 / 网传 / 消息人士」，不复制快讯原文或他人图表句子，不做多来源汇编
- 不用「重磅/炸裂/刚刚/速看」等资讯号话术，不用 emoji；套话禁用：综上所述、值得关注、不容忽视、或将、彰显、赋能、双刃剑、生态闭环、格局重塑
- 不捏造事实、不评论国家重点人物、不做主权 / 制度 / 地缘政治层面判断、不搞人身攻击

【发帖前核实】最后单独一行列出：本帖用到的数字 + 各自出处，提醒我核对数值、口径与期间。"""


# ===== 英文标题 → 中文标题（多来源接力：Google 三入口 → MyMemory） =====
# 三个来源互为备份：GitHub 云端机房 IP 容易被某一家的免费端点拒掉（表现为静默返回英文），
# 所以逐个尝试，任一成功即用；全部失败才回退英文原题。
CJK_RE = re.compile(r"[\u4e00-\u9fff]")
LATIN_RE = re.compile(r"[A-Za-z]")
TRANS_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")
TRANS_STAT = {"google": 0, "google_host": 0, "google2": 0, "mymemory": 0, "fail": 0}
TRANS_ERR = {}


def is_english_title(t):
    """无中文字符、且拉丁字母足够多 → 视为英文标题。"""
    if not t:
        return False
    return len(CJK_RE.findall(t)) == 0 and len(LATIN_RE.findall(t)) >= 6


def clean_zh(s):
    """清掉机翻带出来的来源尾巴：'提供者 Investing.com - 英为财情 ...' 之类。"""
    s = re.sub(r"\s*提供者\s+[A-Za-z0-9.\-]+.*$", "", s).strip()
    s = re.sub(r"\s*[-–—|]\s*(Investing\.com|英为财情|Yahoo Finance|雅虎财经|CNBC|Reuters|路透|Bloomberg|彭博|WSJ|华尔街日报|Financial Times|金融时报|Seeking Alpha|MarketWatch)\s*$",
               "", s, flags=re.I).strip()
    return s


def _tr_google(q):
    url = ("https://translate.googleapis.com/translate_a/single?client=gtx&sl=auto&tl=zh-CN&dt=t&q="
           + urllib.parse.quote(q))
    req = urllib.request.Request(url, headers={"User-Agent": TRANS_UA})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    return "".join(seg[0] for seg in (d[0] or []) if seg and seg[0])


def _tr_google_host(q):
    """同一个接口换 translate.google.com 主机（与 googleapis 走不同入口，机房 IP 被其中一边拒时另一边常可用）。"""
    url = ("https://translate.google.com/translate_a/single?client=gtx&sl=auto&tl=zh-CN&dt=t&q="
           + urllib.parse.quote(q))
    req = urllib.request.Request(url, headers={"User-Agent": TRANS_UA})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    return "".join(seg[0] for seg in (d[0] or []) if seg and seg[0])


def _tr_clients5(q):
    url = ("https://clients5.google.com/translate_a/t?client=dict-chrome-ex&sl=auto&tl=zh-CN&q="
           + urllib.parse.quote(q))
    req = urllib.request.Request(url, headers={"User-Agent": TRANS_UA})
    with urllib.request.urlopen(req, timeout=10) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    if d and isinstance(d[0], list):
        # 格式形如 [["译文", "en", ...]]，只取第一段译文（后面的元素是源语言代码）
        for x in d[0]:
            if isinstance(x, str) and x.strip():
                return x
        return ""
    if d and isinstance(d[0], str):
        return d[0]
    return ""


def _tr_mymemory(q):
    url = ("https://api.mymemory.translated.net/get?q=" + urllib.parse.quote(q) + "&langpair=en|zh-CN")
    req = urllib.request.Request(url, headers={"User-Agent": TRANS_UA})
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode("utf-8", "ignore"))
    if str(d.get("responseStatus")) != "200":
        return ""
    t = html.unescape(((d.get("responseData") or {}).get("translatedText") or "")).strip()
    if "MYMEMORY WARNING" in t.upper() or "QUERY LENGTH LIMIT" in t.upper():
        return ""
    return t


TRANS_GOOGLE = (("google", _tr_google), ("google_host", _tr_google_host), ("google2", _tr_clients5))
TRANS_ALL = TRANS_GOOGLE + (("mymemory", _tr_mymemory),)


def translate_zh(text, providers=None):
    """英文标题译成中文：多个来源逐个试，任一成功即返回；全失败返回空串（回退英文原题）。"""
    q = re.sub(r"\s+", " ", (text or "")).strip()[:420]
    if not q:
        return ""
    for name, fn in (providers or TRANS_ALL):
        try:
            zh = clean_zh((fn(q) or "").strip())
            if zh and CJK_RE.search(zh) and len(zh) >= 2:
                TRANS_STAT[name] = TRANS_STAT.get(name, 0) + 1
                return zh
        except Exception as e:
            TRANS_ERR[name] = ("%s: %s" % (type(e).__name__, e))[:80]
            continue
    TRANS_STAT["fail"] += 1
    return ""


def translate_items(items):
    """给入选卡片补 title_zh（只翻英文标题）。返回成功条数。"""
    todo, seen = [], set()
    for it in items:
        if id(it) in seen:
            continue
        seen.add(id(it))
        if is_english_title(it.get("title", "")) and not it.get("title_zh"):
            todo.append(it)
    if not todo:
        return 0

    # 第一轮：只走 Google 系三个入口（并发 3；条数少，并发过高更容易被限流）
    def one(it):
        it["title_zh"] = translate_zh(it["title"], TRANS_GOOGLE)
        return 1 if it["title_zh"] else 0

    with ThreadPoolExecutor(max_workers=3) as ex:
        ok = sum(ex.map(one, todo))
    # 第二轮：Google 全挂的，顺序逐个补（间隔 1 秒），此时才动用 MyMemory，避免并发触发它的 429
    left = [it for it in todo if not it.get("title_zh")]
    if left:
        time.sleep(1.0)
        for it in left:
            it["title_zh"] = translate_zh(it["title"], TRANS_ALL)
            if it["title_zh"]:
                ok += 1
            time.sleep(0.8)
    print("[translate] 待翻 %d 条 / 成功 %d 条（google=%d google_host=%d google2=%d mymemory=%d）/ 失败 %d 条" %
          (len(todo), ok, TRANS_STAT["google"], TRANS_STAT["google_host"],
           TRANS_STAT["google2"], TRANS_STAT["mymemory"], len(todo) - ok))
    if ok < len(todo) and TRANS_ERR:
        print("[translate] 各来源最近一次报错: " + " | ".join("%s=%s" % (k, v) for k, v in TRANS_ERR.items()))
    return ok


def prompt_for(it):
    body = PROMPT_BODY.get(it.get("type"), PROMPT_BODY["other"])
    foot = PROMPT_FOOT + PROMPT_LAYOUT + (CHINA_GUARD if it.get("type") == "china" else "")
    return PROMPT_HEAD + PROMPT_USER_BG + body + PROMPT_TONE + PROMPT_CLARITY + PROMPT_SCOPE + foot


def _rss_summary(sm, tl):
    """RSS 自带的 description/summary：过滤掉 Google News 那种「标题 + 来源名」的壳。"""
    sm = (sm or "").strip()
    if not sm:
        return ""
    base = (tl or "").strip()
    if base:
        # Google News 的 description 是「标题 + 来源」，与标题高度相似 → 不算摘要
        if difflib.SequenceMatcher(None, sm.lower(), base.lower()).ratio() > 0.80:
            return ""
        if sm.lower().startswith(base.lower()):
            rest = sm[len(base):].strip(" -–—|·")
            if len(rest) < 30:
                return ""
            sm = rest
    if len(sm) < 60:
        return ""
    # 很多源（Bloomberg / FT）的 description 其实就是英文原标题：不带句号（或带问号）→ 不要，只收陈述句摘要
    if sm[-1] not in ".。":
        return ""
    return sm[:420]


def build_data_block(it):
    """组装 Prompt 的数据区：中文标题 + RSS 摘要 + 抓到的原文数字句（不再给英文原题）。"""
    lines = []
    tl = (it.get("title") or "").strip()
    zh = (it.get("title_zh") or "").strip()
    if zh:
        lines.append("- 中文标题（机器翻译，仅供参考）：" + zh)
    elif tl:
        lines.append("- 标题（源标题，供核对；正文用中文转述，不照抄英文）：" + tl[:220])
    rss = _rss_summary(it.get("summary"), tl)
    body = it.get("body_excerpt") or ""
    if rss and body and rss[:40].lower() in body.lower():
        rss = ""
    if rss:
        lines.append("- 原文摘要（RSS 自带，可直接引用）：" + rss)
    if body:
        lines.extend(body.splitlines()[:5])
    elif not rss:
        lines.append("- 说明：本次只抓到上面这一句，没有正文/摘要；事实只能照这句字面写，不许扩写范围、不许补主体、数量、跌幅和机制解释")
    return "\n".join(lines) if lines else "（本次只取到标题；数字以标题为准，不要推测）"


def build_html(e, a, b, c, d, f, rest, stats, args):
    import json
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
        tierchip = '<span class="chip tier">权威源</span>' if it.get("tier") == 1 else ""
        link = html.escape(it["link"], quote=True)
        zh_title = (it.get("title_zh") or "").strip()
        shown_title = clean_zh(zh_title or it["title"]) or (zh_title or it["title"])
        title = html.escape(shown_title)
        en_line = ('\n  <div class="title-en">%s</div>' % html.escape(it["title"])) if zh_title else ""
        src = html.escape(it["source"] or it["feed"])
        feed = html.escape(it["feed"])
        payload = prompt_for(it).format(
            title=shown_title, source=it["source"] or it["feed"],
            link=it["link"] or "（无原文链接，需自行核对）",
            body=build_data_block(it),
        )
        import json
        return f"""<div class="card" data-k="{html.escape(it['link'] or '', quote=True)}">
  <div class="chead"><span class="rank">{label}</span><span class="score">{it['score']}</span>
    <span class="act {cls}">{act}</span></div>
  <div class="title"><a href="{link}" target="_blank" rel="noopener">{title}</a></div>{en_line}
  <div class="meta">{src} · {feed} · {age}</div>
  <div class="chips">{fastchip}{tierchip}{cnchip}{tchip}{hits}{circle}{noise}{heat}</div>
  <div class="btns"><button onclick="cp(this)" data-p="{html.escape(json.dumps(payload, ensure_ascii=False), quote=True)}">复制 Prompt</button>
  <a class="lnk" href="{link}" target="_blank" rel="noopener">打开原文 ↗</a></div>
  <details class="bgbox"><summary>＋ 粘贴原文正文（抓不到正文时最有用，以它为准）</summary>
    <textarea class="txt" rows="4" placeholder="点「打开原文 ↗」，把正文里关键段落 / 含数字的段落复制贴这里（不用全文）。复制 Prompt 时会标成「原文正文（用户粘贴）」拼进材料区，模型以它为准、标题只用来点题；贴之前自己核对一遍，别把导航、广告、推荐阅读一起贴进来。"></textarea>
  </details>
  <details class="bgbox"><summary>＋ 补充背景（可选，不填照常用材料）</summary>
    <textarea class="bg" rows="2" placeholder="把你知道、且已核实的背景写这（例：涉事公司和谁是什么关系、之前发生过什么；公开报道过的事实、人物关系都能写，最好注明是哪家媒体报的）。它会拼进 Prompt 的材料区，只可引用、不许延伸——写完先自己确认事实。"></textarea>
  </details>
</div>"""

    def split_rows(items, prefix, act, cls, show=5):
        """每组保留 show*2 条：前 show 条直接显示，其余收进「更多」折叠按钮。"""
        cards = [card(it, "%s%d" % (prefix, i), act, cls) for i, it in enumerate(items, 1)]
        head = "".join(cards[:show])
        tail = cards[show:]
        if not tail:
            return head
        return head + ('<details class="morebox"><summary>＋ 更多 %d 条（本组第 %d–%d 条，点开看）</summary>'
                       '<div class="morecards">%s</div></details>'
                       % (len(tail), show + 1, len(cards), "".join(tail)))

    rows_a = split_rows(a, "A", "财报 / 业绩", "act-go")
    rows_b = split_rows(b, "B", "融资 / IPO / 资本动作", "act-fund")
    rows_c = split_rows(c, "C", "公司异动 / 监管", "act-hot")
    rows_d = split_rows(d, "D", "中国话题", "act-china")
    rows_e = split_rows(e, "E", "实时 · 重磅", "act-fast")
    rows_f = split_rows(f, "F", "宏观 / 央行", "act-hot")
    rows_r = split_rows(rest, "备", "备选", "act-low")
    pg = args.per_group
    empty_e = '<p class="empty">今天没有实时热点候选，检查实时源是否抓取失败，或放宽 --hours。</p>'
    empty_a = '<p class="empty">今天没有财报 / 业绩指引类候选，可去其它组或备选里找。</p>'
    empty_b = '<p class="empty">今天没有融资 / IPO / 上市事件类候选（这一组只收融资事件，不收已上市公司的股价异动）。</p>'
    empty_c = '<p class="empty">今天没有公司异动 / 评级 / 并购 / 监管类候选。</p>'
    empty_d = '<p class="empty">今天没有中国话题候选，检查「中国话题」分站是否抓取失败，或放宽 --hours。</p>'
    empty_f = '<p class="empty">今天没有宏观数据 / 央行政策类候选。</p>'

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
.title-en{{color:#8a9096;font-size:12px;margin:3px 0 0;line-height:1.45;word-break:break-word}}
.meta{{color:#8a9096;font-size:12px;margin:5px 0 8px}}
.chips{{display:flex;gap:5px;flex-wrap:wrap;margin-bottom:10px}}
.chip{{font-size:11px;color:#4b5563;background:#f1f3f5;border-radius:5px;padding:2px 7px}}
.chip.circle{{background:#e6f1fb;color:#185fa5}}.chip.noise{{background:#fcebeb;color:#a32d2d}}.chip.heat{{background:#faeeda;color:#854f0b}}.chip.type{{background:#eeedfe;color:#3c3489}}.chip.china{{background:#fbe9e7;color:#a32d2d;font-weight:600}}.chip.fast{{background:#fff0d6;color:#a15c00;font-weight:600}}.chip.tier{{background:#e1f5ee;color:#0f6e56;font-weight:600}}
.btns{{display:flex;align-items:center;gap:12px}}
.bgbox{{margin-top:9px;font-size:12px;color:#6b7075}}
.bgbox summary{{cursor:pointer;color:#185fa5;outline:none}}
.bgbox textarea{{width:100%;margin-top:6px;border:1px solid #d0d5da;border-radius:8px;padding:8px 10px;font:13px/1.5 inherit;color:#1c1f23;resize:vertical}}
button{{border:1px solid #d0d5da;background:#fff;color:#1c1f23;border-radius:7px;padding:5px 12px;font-size:12px;cursor:pointer}}
button:hover{{background:#f1f3f5}}.lnk{{font-size:12px;color:#185fa5;text-decoration:none}}
footer{{margin-top:26px;color:#8a9096;font-size:12px;border-top:1px solid #e5e7eb;padding-top:14px}}
.online{{display:flex;gap:8px;align-items:flex-start;margin:10px 0 0;padding:8px 10px;background:#fff8e6;border:1px solid #f0d9a0;border-radius:8px;font-size:12.5px;color:#6b5a2e;cursor:pointer}}
.online input{{margin-top:3px}}
.morebox{{margin:10px 0 4px}}
.morebox>summary{{display:inline-block;cursor:pointer;list-style:none;padding:7px 14px;border:1px dashed #b9c4d0;border-radius:8px;background:#fff;color:#185fa5;font-size:13px;font-weight:600}}
.morebox>summary::-webkit-details-marker{{display:none}}
.morebox[open]>summary{{border-style:solid;background:#eef5fc}}
.morecards{{margin-top:10px}}
</style></head><body><div class="wrap">
<h1>每日选题候选清单</h1>
<div class="sub">{now.strftime('%Y-%m-%d %H:%M')} 生成 · 时间窗 {args.hours}h · 取 Top {args.top} · 仅做筛选，不做生成</div>
<label class="online"><input type="checkbox" id="onlineChk"> <span><b>联网模式</b>（DeepSeek 开了「智能搜索」时勾上）——复制的 Prompt 会把材料规则改成「只允许打开原文链接这一篇、只引用里面写着的事实，不许把搜到的其它网站 / 其它事件 / 旧闻 / 股价写进来；打不开就按材料区写」。<b>默认不勾（智能搜索保持关闭）</b>；只在抓不到正文的卡片上试。</span></label>
<div class="stats">
<div class="stat"><b>{stats['fetched']}</b><span>抓取条目</span></div>
<div class="stat"><b>{stats['unique']}</b><span>去重后</span></div>
<div class="stat"><b>{stats['recent']}</b><span>时间窗内</span></div>
<div class="stat"><b>{stats['china']}</b><span>中国话题</span></div>
<div class="stat"><b>{stats['tier1']}</b><span>权威源条目</span></div>
<div class="stat"><b>{stats['fast']}</b><span>实时源条目</span></div>
<div class="stat"><b>{stats['bodies']}</b><span>带原文数据</span></div>
<div class="stat"><b>{stats['zh']}</b><span>译成中文</span></div>
<div class="stat"><b>{stats['feeds']}</b><span>数据源</span></div>
<div class="stat"><b>{stats['failed']}</b><span>失败源</span></div>
</div>
<div class="note"><strong>用法：</strong>六组各 {pg} 条（每组先显示 5 条，另外 5 条点组内「＋ 更多」按钮展开；备选区同样），<strong>组名、类型标签、模板一一对应</strong>（不再出现「已上市公司股价异动被放进融资组」这种错位）。<strong>E 组（置顶）= 实时热点 / 重磅</strong>：来自官方快讯与分钟级市场源，按「新鲜度 + 多家同时报道」排序，是今天最值得抢发的一条；其余五组按事件类型分：A 财报 / 业绩与指引（模板①）· B 融资 / IPO / 上市与资本动作（模板②，<strong>只收融资事件，不收已上市公司的股价异动</strong>）· C 公司异动 / 评级 / 并购 / 监管（模板③）· D 中国话题（模板⑥）· F 宏观数据 / 央行政策（模板④）。每天仍只挑 1–2 条，<strong>点「复制 Prompt」会按该条的类型自动套用对应模板</strong>（主帖 250–400 字、四段内部拆短行、开头一句钩子、结尾留能接话的反问）。<br>
<strong>来源已分级：</strong>绿色「权威源」= 通讯社与顶级财经媒体（路透 / 彭博 / FT / WSJ / CNBC / MarketWatch 等），评分加权并优先进入 E 组；观点农场、荐股站、内容农场直接剔除，不进候选池。<strong>发 X 的四条硬要求：及时、真实、可核实、分析正确</strong>——Prompt 已强制第 1 段写清来源（哪家媒体；<b>正文不提时间</b>，不写「X 小时前」也不写日期，避免生硬）、数字只用材料里的、正文不出现英文原题 / 英文句子，第 3 段直接说看法 + 可核实理由，末尾自动提醒核对数值与口径。<br>
<strong>纪律：</strong>AI 生成的是草稿，不是成品。第 3 段「怎么看」必须是你自己的判断——<strong>说人话、有态度、可以损可以打比方，别写成研报，也别写 AI 腔</strong>（「综上所述 / 值得关注 / 彰显 / 双刃剑」这类套话模板里已禁用）；只把新闻摘要发出去，属于汇编/转述，在 Original Content Rewards 下不计酬、也不利于原创审核。<strong>D 组可以参与政策 / 商事话题讨论（具体企业、商人、行业小人物都能聊），但不捏造事实、不评论国家重点人物、不做主权 / 制度 / 地缘政治判断</strong>——模板⑥已内置该边界。<strong>结尾留一个能接话的口子</strong>：X 原创收益看认证首页曝光与互动，评论权重高于点赞，第 4 段已改成钩子式（明确后续节点 + 反问 / 欢迎一起探讨）；<b>没有明确节点就整段不写，宁可只写三段</b>；第 3 段直接说看法、不报立场标签，也不写「存疑」和稀泥。<strong>语气按事走（应景）</strong>：被查 / 被控 / 没收 / 爆雷这类「出了事」的新闻，要带真实的意外和追问、直接从最扎眼的事实或数字切入，别写成冷静的合规报告；四段骨架和短行数都可随事调整，别每篇一个模子。<br>
<strong>标题：</strong>英文标题已自动译成中文（卡片下方灰色小字为英文原题，方便你核对）；机器翻译仅供参考，数字、人名、机构名一律以原文为准——<b>Prompt 里不再附英文原题</b>，正文也别写英文。</div>
<h2>E 组 · 实时热点 / 重磅（优选 {pg} 条 · 先显示 5 条，另 5 条点「更多」 · 今日最值得抢发 · 按类型自动套模板）</h2>
{rows_e or empty_e}
<h2>A 组 · 财报 / 业绩与指引（优选 {pg} 条 · 先显示 5 条，另 5 条点「更多」 · 模板①）</h2>
{rows_a or empty_a}
<h2>B 组 · 融资 / IPO / 上市与资本动作（优选 {pg} 条 · 先显示 5 条，另 5 条点「更多」 · 模板②）</h2>
{rows_b or empty_b}
<h2>C 组 · 公司异动 / 评级 / 并购 / 监管（优选 {pg} 条 · 先显示 5 条，另 5 条点「更多」 · 模板③）</h2>
{rows_c or empty_c}
<h2>D 组 · 中国话题（优选 {pg} 条 · 先显示 5 条，另 5 条点「更多」 · 模板⑥）</h2>
{rows_d or empty_d}
<h2>F 组 · 宏观数据 / 央行政策（优选 {pg} 条 · 先显示 5 条，另 5 条点「更多」 · 模板④）</h2>
{rows_f or empty_f}
<h2>备选（可跳过）</h2>
{rows_r or '<p class="empty">无备选。</p>'}
<h2>每周 1 条 · 合集 / 工具长帖（模板⑦，不对应清单组）</h2>
<div class="note">实测里合集帖、工具长帖是互动最高的一类；<strong>每周固定加 1 条 800+ 字长帖</strong>，二选一：「本周我最看错 / 看对的 3 条（编号合集）」或「我这套信息雷达怎么搭的」。同样短行排版、开头钩子、结尾反问，红线与每日速评完全一致。<br><button onclick="cp(this)" data-p="{html.escape(json.dumps(WEEKLY_LONG_PROMPT, ensure_ascii=False), quote=True)}">复制长帖 Prompt</button></div>
<footer>评分 = 议题命中 ×3 + 数字/预期差 ×2 + 能力圈 + 中国相关 +3 + 时效 − 噪声 ×4 + <strong>来源公信力（权威源 +4 / 可信补充 +1 / 未识别 −1）</strong>。<strong>实时层时效更陡（2h/6h/12h: +6/+4/+2），但只给有议题或数字的条目满额加权，避免流水账刷屏。</strong><br>
<strong>E 组</strong> = 候选限 24 小时内，按「评分 + 热度 ×4 + 实时加成 + 新鲜度加成(2h/6h/12h: +12/+8/+4)」排序；新鲜度占主导，避免「被多家转载的昨日旧闻」挤掉今天的真·即时新闻。热度 = 同一事件在多少个不同源同时出现（这是「重磅」的代理指标，不是 X 实时热度），仅多源时显示「热度 N 源」。E 组与 D 组先于其它组挑选，跨组按同一事件去重，同一条不会重复出现。<br>
<strong>分组 = 事件类型 = 模板，一一对应：</strong>A 财报/业绩① · B 融资/IPO/资本动作② · C 公司异动/评级/并购/监管③ · D 中国话题⑥ · F 宏观/央行④ · 备选（含行业动态⑤）。分类前会先剥掉「IPO以来 / 上市后 / since IPO」这类时间状语，避免已上市公司的股价异动被误判成融资事件；B 组只认融资、轮次、递表、招股、募资、IPO 定价等事件词，孤立的「估值 / IPO / 上市」字样不再触发。<br>
<strong>反垃圾五道：</strong>低公信力站点直接剔除 → 同一事件跨源合并（含中英文实体对齐）→ 近似标题去重 → 噪声词扣分（个人理财问答、荐股清单、行情流水账、官媒评论稿）→ 纯政治 / 地缘议题硬排除。已硬排除涉台、主权、军事、选举等，只保留有市场含义的新闻；<strong>这是选题池的源过滤，不影响你在卡片里就政策 / 商事事实发表务实看法</strong>（边界见模板⑥）。<br>
「原文数据」区 = <b>中文标题</b> + 脚本抓取的原文摘要 / 含数字正文句，自动写入 Prompt，不用手工抄（<b>不写时间</b>；英文原题只留在卡片下方方便你核对，不进 Prompt、不进正文）；遇付费墙、反爬或 Google News 跳转时自动降级为「以标题为准」，绝不推测补数。可用 --no-body 关闭抓取以提速。<br>
<b>关于「读原文正文」：</b>Prompt 里的「原文」那行只是链接文本，<b>AI 本身不会打开网页</b>（DeepSeek 智能搜索保持关闭，开着会编材料外的数字）；脚本会尽力抓正文，但 Google News RSS 的跳转链接和 Bloomberg 等付费墙 / 403 站点读不到内容，这时材料区只有一行译题。所以新增「<b>＋ 粘贴原文正文</b>」折叠框：点「打开原文 ↗」→ 复制正文里关键段落 / 数字句贴进去 → 复制 Prompt 时会标成「原文正文（用户粘贴）」，<b>模型以它为准、标题只用来点题</b>，并自动删掉「本次只抓到这一句」的说明行。Prompt 里已写明「你读不到那个链接，不许假装读过、不许凭标题猜内容」。<br>
<b>想开智能搜索？用页面顶部「联网模式」勾选框（2026-12-30 加）：</b>默认不勾（智能搜索保持关闭）。勾上后复制的 Prompt 会把材料规则换成<b>联网版</b>——「只允许打开原文链接这一篇、只引用里面明确写着的事实；不许再搜其它关键词、不许把搜索结果里其它网站 / 其它事件 / 旧闻 / 股价写进来；打不开或没搜到就按材料区写」。注意这是 Prompt 层的软约束：DeepSeek 的智能搜索是搜索引擎行为，会自己找关键词，不能保证只看这一个链接——<b>只在抓不到正文的卡片上试，发前自己核对一遍输出有没有串进别的事件/数字</b>。<br>
<b>背景不够用「补充背景」：</b>每张卡片下有「＋ 补充背景（可选）」折叠框——把你自己知道、且<strong>已核实</strong>的背景写进去（例：涉事公司和谁是什么关系、之前发生过什么；<strong>公开报道过的人物关系、私人往事也可以写</strong>，注明是哪家媒体报的即可，别写没出处的小道消息）。内容只存在你本机浏览器里（localStorage，按每条原文链接记），<strong>复制 Prompt 时自动拼进材料区</strong>，标成「补充背景（用户补的、已核对）」，模型可引用、不许延伸；不填就跟原来一样只用材料。<b>只有标题、抓不到正文时尤其要用</b>：点「打开原文 ↗」看一眼，把关键的公司名 / 数量 / 跌幅贴进「原文正文」或填进这里，否则 AI 只能照译题字面写，容易把「三只股票」写成「整个板块」；Prompt 里已加「范围不许扩写」规则兜底。两个框都填时<b>正文优先、背景补充</b>，按钮会显示「已复制 ✓ 含正文+背景」。<br>
数据源：通讯社 / 顶级财经媒体译题分站（Reuters / Bloomberg / FT / WSJ / Economist / 中国话题）+ 权威原刊 FT International + 中国财经定向检索（按真实站点来源过滤）+ 实时层（CNBC / MarketWatch 快讯 / Investing / Google 商业头条与小时级检索）。Google News / RSS 的 &lt;source&gt; 会被解析成真实站点名，用于分级与推文里引用来源。本文件由 news_radar.py 生成。</footer>
</div>
<script>
function cp(b){{
  let t=b.getAttribute('data-p')||'';
  try{{t=JSON.parse(t);}}catch(e){{}}
  const card=b.closest('.card');
  const ta=card?card.querySelector('textarea.bg'):null;
  const tx=card?card.querySelector('textarea.txt'):null;
  const bg=ta?ta.value.trim():'';
  const txt=tx?tx.value.trim():'';
  const tagBg='【补充背景（用户自己补的、已核对；和原文数据同等效力，可引用其中公开事实——包括公开报道的人物关系、私人往事，但不许延伸、不许再加这段以外的背景）】';
  const tagTxt='【原文正文（用户从原文粘贴、已核对；以它为准，标题只用来点题，不许拿标题去推翻它；只可引用其中事实，不许延伸）】';
  const re=/\\n?<<USER_BG_START>>[\\s\\S]*?<<USER_BG_END>>\\n?/;
  const blocks=[];
  if(txt)blocks.push(tagTxt+'\\n'+txt);
  if(bg)blocks.push(tagBg+'\\n'+bg);
  if(blocks.length){{
    t=t.replace(/- 说明：本次只抓到上面这一句[^\\n]*\\n?/,'');
    const ins='\\n'+blocks.join('\\n\\n')+'\\n';
    if(re.test(t)){{t=t.replace(re,()=>ins);}}
    else{{t=t.replace(/【材料】\\n?/,m=>m+ins);}}
  }}else{{t=t.replace(re,'\\n');}}
  const chk=document.getElementById('onlineChk');
  if(chk&&chk.checked){{
    const ONLINE='- 上面「原文」那一行是原文链接，**只允许打开并引用这一个链接里的内容**：只把里面明确写着的事实写进帖子；不许再搜其它关键词、不许把搜索结果里其它网站 / 其它事件 / 旧闻 / 历史数据 / 股价写进来（哪怕看起来相关）；链接打不开或没搜到，就只按下面材料区写，不许凭搜索摘要猜。';
    t=t.replace(/- 上面「原文」那一行[^\\n]*\\n/,()=>ONLINE+'\\n');
  }}
  const done=(txt&&bg?'已复制 ✓ 含正文+背景':txt?'已复制 ✓ 含原文正文':bg?'已复制 ✓ 含补充背景':'已复制 ✓')+(chk&&chk.checked?' · 联网模式':'');
  const flash=()=>{{const o=b.textContent;b.textContent=done;setTimeout(()=>b.textContent=o,1800)}};
  const fallback=()=>{{const a=document.createElement('textarea');a.value=t;document.body.appendChild(a);a.select();document.execCommand('copy');a.remove();flash();}};
  if(navigator.clipboard&&navigator.clipboard.writeText){{navigator.clipboard.writeText(t).then(flash,fallback);}}else{{fallback();}}
}}
document.querySelectorAll('textarea.bg,textarea.txt').forEach(t=>{{
  const card=t.closest('.card');
  const k=(t.classList.contains('txt')?'txt:':'bg:')+(card?card.getAttribute('data-k')||'':'');
  try{{const v=localStorage.getItem(k);if(v)t.value=v;}}catch(e){{}}
  t.addEventListener('input',()=>{{try{{localStorage.setItem(k,t.value);}}catch(e){{}}}});
}});
const ochk=document.getElementById('onlineChk');
if(ochk){{
  try{{if(localStorage.getItem('online')==='1')ochk.checked=true;}}catch(e){{}}
  ochk.addEventListener('change',()=>{{try{{localStorage.setItem('online',ochk.checked?'1':'0');}}catch(e){{}}}});
}}
</script></body></html>"""


def build_push_text(e, a, c, d, args):
    """WhatsApp / Telegram 推送用的精简版：只放最值得先看的几条 + 清单链接。"""
    now = datetime.now()
    lines = ["【每日选题雷达】%s" % now.strftime("%m-%d %H:%M")]
    picks = []
    for label, arr, n in (("实时/重磅", e, 3), ("财报/业绩", a, 1),
                          ("公司异动/监管", c, 1), ("中国话题", d, 1)):
        arr = arr or []
        for it in arr[:n]:
            _t = it.get("title_zh") or it["title"]
            _t = clean_zh(_t) or _t
            picks.append("· %s" % _t[:80].rstrip(" -"))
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
    ap.add_argument("--top", type=int, default=70, help="总候选条数（默认 70 = 六组各 10 条 + 备选 10 条）")
    ap.add_argument("--per-group", type=int, default=10, help="每组各取几条优选（默认 10，共 E/A/B/C/D/F 六组；页面先显示 5 条，另 5 条放「更多」）")
    ap.add_argument("--out", default="")
    ap.add_argument("--no-raw", action="store_true")
    ap.add_argument("--no-fast", action="store_true", help="跳过实时快讯层（只跑译题雷达 + 原始源）")
    ap.add_argument("--no-body", action="store_true", help="跳过原文正文抓取（最快，但 Prompt 里没有自动带上的数据）")
    ap.add_argument("--open", action="store_true", help="生成后用默认浏览器打开清单")
    ap.add_argument("--notify", action="store_true", help="生成后推送精选到 WhatsApp(CallMeBot) / Telegram")
    ap.add_argument("--no-translate", action="store_true", help="不翻译英文标题（默认把英文标题译成中文，英文原题保留下行）")
    ap.add_argument("--push-file", default="", help="只把推送文案写入文件、不发送（供部署成功后再发送）")
    ap.add_argument("--send-push", default="", help="读取 --push-file 生成的文案并发送")
    args = ap.parse_args()

    # --send-push：独立发送模式，用于 GitHub Actions 里「部署成功之后」才推
    if args.send_push:
        with open(args.send_push, encoding="utf-8") as f:
            _text = f.read()
        print("---- push text (from %s) ----" % args.send_push)
        print(_text)
        if not os.environ.get("NOTIFY_DRY"):
            notify_all(_text)
        return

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
    # 低公信力站点（观点农场 / 荐股站 / 内容农场）直接剔除，不进候选池
    recent = [it for it in recent if source_tier(it) >= 0]
    for it in recent:
        score(it, now)
    recent.sort(key=lambda x: (-x["score"], x["age"]))
    assign_coverage(recent, limit=200, threshold=0.62)
    recent = dedupe_similar(recent)

    pools = {
        "a": [it for it in recent if it.get("type") == "earnings"],
        "b": [it for it in recent if it.get("type") == "funding"],
        "c": [it for it in recent if it.get("type") == "corporate"],
        "d": [it for it in recent if it.get("type") == "china"],
        "f": [it for it in recent if it.get("type") == "macro"],
    }
    for pool in (pools["d"], pools["c"], pools["f"]):
        pool.sort(key=lambda x: (-(x["score"] + (x.get("coverage", 1) - 1) * 4), x["age"]))
    pg = args.per_group

    used_cl = set()
    used_nt = []   # 全局近似标题去重：同一事件的中英文/不同写法只占一格

    def pick(pool, n):
        out, seen = [], set(used_cl)
        for it in pool:
            cl = it.get("cluster")
            if cl in seen:
                continue
            nt = norm_title(it["title"])
            if any(difflib.SequenceMatcher(None, nt, x).ratio() > 0.70 for x in used_nt):
                continue
            seen.add(cl)
            used_nt.append(nt)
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
        return -(it["score"] + (cov - 1) * 4 + (6 if it.get("fast") else 0)
                 + (4 if it.get("tier") == 1 else 0) + fresh)

    e_pool = [it for it in recent
              if (it.get("fast") or it.get("coverage", 1) >= 3)
              and it["age"] <= 24 and it.get("hits")]
    e_pool.sort(key=lambda x: (e_rank(x), x["age"]))
    # 六组各取 pg 条：E 组先挑（最及时 / 最多源报道），D 组第二（保证中国话题不被挤掉）
    e = pick(e_pool, pg)
    d = pick(pools["d"], pg)
    a, b, c, f = (pick(pools[k], pg) for k in ("a", "b", "c", "f"))
    groups = e + d + a + b + c + f
    used = set(id(x) for x in groups)
    chosen_cl = set(x.get("cluster") for x in groups)
    rest = [it for it in recent if id(it) not in used and it.get("cluster") not in chosen_cl]
    # 备选区也做一次全局近似去重，避免同一事件的两个译名各占一格
    seen_r, dedup_rest = list(used_nt), []
    for it in rest:
        nt = norm_title(it["title"])
        if any(difflib.SequenceMatcher(None, nt, x).ratio() > 0.70 for x in seen_r):
            continue
        seen_r.append(nt)
        dedup_rest.append(it)
    rest = dedup_rest[:max(0, min(10, args.top - len(groups)))]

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

    # 英文标题翻成中文（只翻入选卡片 + 备选，几十条；失败自动回退英文，绝不阻塞）
    zh_ok = 0
    if not args.no_translate:
        zh_ok = translate_items(groups + rest)

    stats = {"fetched": len(all_items), "unique": len(uniq),
             "recent": len(recent), "failed": failed,
             "china": sum(1 for it in recent if it.get("china")),
             "tier1": sum(1 for it in recent if it.get("tier") == 1),
             "fast": sum(1 for it in recent if it.get("fast")),
             "feeds": len(targets), "bodies": body_ok, "zh": zh_ok}
    out = args.out or ("每日选题候选清单_%s.html" % datetime.now().strftime("%Y-%m-%d"))
    with open(out, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(build_html(e, a, b, c, d, f, rest, stats, args))
    print("%d fetched / %d unique / %d in window / %d tier1 / %d fast / %d china / %d body / %d feeds / %d failed / %d zh -> %s" %
          (stats["fetched"], stats["unique"], stats["recent"], stats["tier1"],
           stats["fast"], stats["china"], stats["bodies"], stats["feeds"], failed, zh_ok, out))
    for label, arr, tag in (("E 组 实时热点/重磅", e, "E"), ("A 组 财报/业绩", a, "A"),
                            ("B 组 融资/IPO/资本动作", b, "B"),
                            ("C 组 公司异动/评级/并购/监管", c, "C"),
                            ("D 组 中国话题", d, "D"),
                            ("F 组 宏观/央行", f, "F")):
        print("%s（%d 条）:" % (label, len(arr)))
        for it in arr:
            print("  [%s] %2d  [%s] %s" % (tag, it["score"], TYPE_LABEL.get(it.get("type"), "其他"), it["title"][:70]))

    if args.notify or args.push_file:
        push_text = build_push_text(e, a, c, d, args)
        print("---- push text ----")
        print(push_text)
        print("-------------------")
        if args.push_file:
            with open(args.push_file, "w", encoding="utf-8", newline="\n") as f:
                f.write(push_text)
            print("push text saved -> %s" % args.push_file)
        if args.notify and not os.environ.get("NOTIFY_DRY"):
            notify_all(push_text)

    if args.open:
        webbrowser.open("file:///" + os.path.abspath(out).replace("\\", "/"))
        print("opened in browser")


if __name__ == "__main__":
    main()

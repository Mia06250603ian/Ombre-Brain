# ============================================================
# recall.py — 「自动浮现」的挑选逻辑(2026-09-30 新增,借鉴 Latent-memory 的 Passive Recall 思路)
#
# 用处:shim 在她每句话进晏之前,拿这句话来问 OB「有没有一件相关的旧事」,
# 有就附在那句话前面,让晏不用自己想起来去 breath。入口是 server.py 的 GET /api/recall。
#
# 三条硬规矩(改之前先想清楚):
#   1. **只读**:不 touch、不涨 activation_count、不触发时间涟漪 —— 自动附上的不算「他想起来了」,
#      否则被附过一次的桶权重越涨越高,越容易再被附,滚雪球。bucket_manager.search() 本身就不 touch。
#   2. **宁可空手**:她大部分话是闲聊,没东西可附是常态。拿不准就不附(附错比不附更伤)。
#   3. **只信「稀有词」**:标签是子串匹配,「今天好开心」会撞上所有带「开心」标签的桶。
#      所以命中必须至少有一个**在全库里不常见**的标签出现在她这句话里(「鼻炎」「螃蟹」),
#      只靠「开心」「我们」「记忆」这类到处都是的词撞上的,一律不算。
#      ⚠️ 「常不常见」数的是**全库有多少条记忆的正文/名字/标签里出现过这个词**,不是「几个桶打了这个标签」。
#      2026-09-30 拿真实库(410 条)彩排撞出来的:真实标签极散(2389 个标签里 1869 个只出现一次),
#      按标签数「开心」和「海边」都只挂 2 个桶,分不开;按正文数「开心」50、「我们」119、「海边」5,一目了然。
#
# 纯逻辑,不碰网络;tests/test_recall.py 拿编的语料测它。
# ============================================================

from __future__ import annotations

import math
import re
from datetime import datetime, timedelta

# 稀有词的门槛:出现在 ≤ min(RARE_MAX, max(RARE_MIN, 全库桶数 × RARE_RATIO)) 条记忆里。
# 2026-12-25 收紧并封顶:原 5% 随库增长越来越松(379 条时放行到 19,把「依赖/脆弱/认错/工作/设计」
# 这类日常词都当成稀有词)。现改 3.5% 且封顶 15,库再大也不会越放越松。
RARE_MIN = 3
RARE_RATIO = 0.035
RARE_MAX = 15
MIN_TAG_LEN = 2

# 永远不算「具体的事」的词(2026-09-30 初版 + 2026-12-25 按线上 30 条真实 Ripple 账单补齐):
# 光按出现次数分不开 —— 情绪词 / 称呼 / 聊天口头语 / 抽象互动词会出现在她大半的话里,
# 拿它们去翻旧事,翻出来的只会是「另一次她也委屈/卖萌/认错了」。
# 系统与工具词(awaken / 归档 / 窗口…)是她跟晏聊这套系统本身时说的,翻出来的是维护记录,不是共同经历。
# 要加词直接往里加;改完跑 tests/test_recall.py。
STOP_WORDS = {
    # 情绪与互动状态
    "开心", "高兴", "快乐", "难过", "伤心", "委屈", "难受", "生气", "气死", "烦", "烦死", "焦虑", "害怕", "紧张",
    "心疼", "吃醋", "撒娇", "想你", "想念", "思念", "喜欢", "爱你", "抱抱", "亲亲", "哭", "哭哭", "笑死",
    "孤单", "寂寞", "累", "好累", "无聊", "开心果", "幸福", "安全感", "温暖", "失落", "崩溃", "感动", "担心",
    "认错", "卖萌", "傲娇", "耍赖", "尴尬", "依赖", "脆弱", "犹豫", "心虚", "在意", "坦诚", "逃避", "脾气",
    "被骂", "占有欲", "依恋", "情感表达", "角色扮演",
    # 称呼
    "老公", "老婆", "宝宝", "宝贝", "哥哥", "佳佳", "晏", "许晏", "daddy", "你", "我", "我们", "她",
    "男朋友", "女朋友", "恋人", "对象", "伴侣", "少爷", "大少爷", "大小姐", "想她",
    # 聊天口头语与抽象词
    "晚安", "早安", "早上好", "在吗", "回来", "到家", "吃饭", "睡觉", "起床", "洗澡", "说话", "聊天", "第一次",
    "今天", "昨天", "明天", "现在", "刚才", "一起", "日常", "记忆", "声音", "消息",
    "同意", "等待", "风险", "适配", "思想", "刻板", "刻意", "算了", "位置", "回应", "约定", "工作", "设计",
    "我来", "提醒",
    # 系统 / 工具
    "awaken", "breath", "hold", "trace", "dream", "pulse", "grow", "archive", "ob", "记忆库", "归档", "窗口",
    "压缩", "上下文", "系统", "claude", "模型", "session", "对话归档", "贴纸", "表情包", "语音", "图片",
    "测试", "功能", "优化", "修复", "部署", "更新",
}


# 繁 → 简(2026-09-30):语音转写(ears)常把普通话输出成繁体(「測試」「說」「海邊」),
# 而记忆库全是简体,子串匹配一个字都对不上 —— 她用语音说「海边」永远翻不到。跟她手机设置无关。
# 用 opencc-python-reimplemented(Apache-2.0,纯 Python;没选 zhconv 是因为它是 GPL,本仓库 MIT)。
# 包缺了/坏了就原样返回:宁可语音翻不到,也不能让 /api/recall 整个报错。
try:
    from opencc import OpenCC as _OpenCC
    _T2S = _OpenCC("t2s")
except Exception:  # pragma: no cover - 依赖缺失时的退路
    _T2S = None


def to_simplified(text: str) -> str:
    if not text or _T2S is None:
        return text or ""
    try:
        return _T2S.convert(text)
    except Exception:
        return text


def clean_query(text: str) -> str:
    """去掉桥自动写的那部分,只留她真说的话(2026-09-30)。
    - 「(她发来一个贴纸)」「(她发来一张图片…)」「(她给你的…点了 ❤)」这类括号句全是桥写的,整段去掉;
    - 语音转写 `[语音] 她说的话(语气:…)`:她说的话是真的,留下;后面那段语气分析去掉。
    ⚠️ 桥用的括号冒号有半角也有全角(语音那句是全角),下面两种都认。"""
    L, R, C = "[\\(\uff08]", "[\\)\uff09]", "[:\uff1a]"
    t = text or ""
    t = re.sub(L + "她[^()\uff08\uff09]*" + R, " ", t)
    t = re.sub(r"\[语音\]\s*", " ", t)
    t = re.sub(L + "语气(?:" + C + "|分析)[^()\uff08\uff09]*" + R, " ", t)
    return to_simplified(re.sub(r"\s+", " ", t).strip())


class WordDF:
    """一个词在全库多少条记忆里出现过(名字 + 正文 + 标签,不分大小写)。按需算、算过缓存。"""
    def __init__(self, buckets: list[dict]):
        self.docs = []
        for b in buckets:
            meta = b.get("metadata", {})
            tags = " ".join(str(t) for t in (meta.get("tags") or []))
            self.docs.append(f"{meta.get('name', '')} {b.get('content', '')} {tags}".lower())
        self._cache: dict = {}

    def get(self, word: str, default: int = 0) -> int:
        w = (word or "").lower()
        if w not in self._cache:
            self._cache[w] = sum(1 for d in self.docs if w in d)
        return self._cache[w]


_ASCII_WORD_RE = re.compile(r"^[a-z0-9]+$")


def _tag_in_query(tag: str, query_lower: str) -> bool:
    """纯英文/数字标签必须整词命中(两侧不能紧贴字母/数字),防 ds 误撞 needs/hands、mac 误撞 machine。"""
    if _ASCII_WORD_RE.match(tag):
        return re.search(rf"(?<![a-z0-9]){re.escape(tag)}(?![a-z0-9])", query_lower) is not None
    return tag in query_lower


def rare_limit(n_buckets: int) -> int:
    return min(RARE_MAX, max(RARE_MIN, math.ceil(n_buckets * RARE_RATIO)))


def rare_tags_in(query: str, tags: list, df, limit: int) -> list[str]:
    """这个桶的标签里,哪些**原样出现在她这句话里**且在全库不常见。"""
    q = (query or "").lower()
    hits = []
    seen = set()
    for t in tags or []:
        t = str(t).strip().lower()
        if len(t) >= MIN_TAG_LEN and t not in STOP_WORDS and t not in seen and _tag_in_query(t, q) and df.get(t, 0) <= limit:
            hits.append(t)
            seen.add(t)
    return hits


def is_strong_hit(rare: list[str], name: str, content: str, df) -> bool:
    """主角门槛(2026-12-25):单靠 1 个 2 字边角标签不放行,防「少爷→Anthropic上市」「写信→定时发信新功能」。
    满足任一条即放行:
      1) 同时命中 ≥ 2 个不同的稀有词;
      2) 命中了长度 ≥ 3 的具体词(如「配得感」「飞行棋」「千与千寻」「muse」);
      3) 命中的词直接出现在记忆标题里(说明它是这条记忆的主角);
      4) 极稀有专名(全库仅出现 ≤ 2 条记忆)且在正文里出现 ≥ 2 次(如「阿蟹」「小雅」)。"""
    if len(rare) >= 2:
        return True
    if any(len(r) >= 3 for r in rare):
        return True
    name_l = (name or "").lower()
    if any(r in name_l for r in rare):
        return True
    content_l = (content or "").lower()
    if any(df.get(r, 0) <= 2 and content_l.count(r) >= 2 for r in rare):
        return True
    return False


def _parse_dt(raw) -> datetime | None:
    try:
        return datetime.fromisoformat(str(raw).replace("Z", "+00:00")).replace(tzinfo=None)
    except (ValueError, TypeError):
        return None


def excerpt(content: str, max_chars: int) -> str:
    """取开头 max_chars 字;能在句号处断就在句号处断,别把半句话递给他。"""
    text = re.sub(r"\s+", " ", content or "").strip()
    if len(text) <= max_chars:
        return text
    cut = text[:max_chars]
    stop = max(cut.rfind(p) for p in "。!?!?;;")
    if stop >= max_chars * 0.5:
        return cut[: stop + 1]
    return cut + "…"


def excluded_reason(meta: dict, now: datetime, min_age_hours: float, is_expired=None) -> str:
    """不该自动附的桶返回原因,该附返回空串。"""
    if meta.get("pinned") or meta.get("protected"):
        return "pinned"              # 钉选的 awaken 每次都带全文,再附是重复
    if meta.get("type") == "feel":
        return "feel"                # 他自己的感受,不当「旧事」递
    domains = [str(d).strip() for d in (meta.get("domain") or [])]
    if "对话归档" in domains or str(meta.get("name", "")).startswith("session_"):
        return "session_archive"     # 大杂烩对话归档桶(awaken 已带最新全文),别靠边角标签乱浮现
    if meta.get("dormant"):
        return "dormant"
    if int(meta.get("denied", 0) or 0) > 0:
        return "denied"              # 她否认过的,别自动往外递
    if is_expired and is_expired(meta):
        return "expired"
    created = _parse_dt(meta.get("created"))
    if created and now - created < timedelta(hours=min_age_hours):
        return "too_new"             # 刚存的多半还在这个窗口里,附了是复读
    return ""


def name_overlap(query: str, name: str, rare: list[str]) -> int:
    """桶名和她这句话**共有的最长一段字**有多长 —— 只算包含某个命中稀有词的那段(2026-10-01)。
    为什么要它:几个桶都合格时,原来直接取 search() 分数最高的,那个分是时间/重要度/情绪的综合分,
    跟「哪件最贴她这句话」关系不大。真实一例:她说「人机恋博主」,三个桶都打了「人机恋」,
    「佳佳的情书」61.64 分险胜「人机恋博主态度」61.58,于是递了情书。按这个数:后者 5、情书 0。
    只认含稀有词的那段,是为了不让「佳佳」「我们」这种到处都是的字给桶名白加分。"""
    q, n = (query or "").lower(), (name or "").lower()
    best = 0
    for r in rare or ():
        start = n.find(r)
        while start != -1:
            # 以这次出现为核心,往两边扩,看最长能扩到多长还在她那句话里
            for i in range(start, -1, -1):
                for j in range(len(n), start + len(r) - 1, -1):
                    if j - i <= best:
                        break
                    if n[i:j] in q:
                        best = j - i
                        break
            start = n.find(r, start + 1)
    return best


def pick(query: str, matches: list[dict], all_buckets: list[dict], now: datetime,
         min_age_hours: float = 24, max_chars: int = 240, exclude_ids=(), is_expired=None) -> dict:
    """从 search() 的结果里挑**最多一条**。返回
    {"pick": {...} | None, "reason": str, "candidates": [...]}。
    candidates 给 shim 的观察记录用(前三条、各自为什么行/不行),不含正文。"""
    df = WordDF(all_buckets)
    limit = rare_limit(len(all_buckets))
    exclude = set(exclude_ids or ())
    candidates, eligible = [], []
    for b in matches:
        meta = b.get("metadata", {})
        why = excluded_reason(meta, now, min_age_hours, is_expired)
        rare = rare_tags_in(query, meta.get("tags", []), df, limit)
        if not why and b["id"] in exclude:
            why = "cooldown"
        if not why and not rare:
            why = "no_rare_word"
        if not why and not is_strong_hit(rare, meta.get("name", ""), b.get("content", ""), df):
            why = "weak_hit"
        overlap = name_overlap(query, meta.get("name", ""), rare) if not why else 0
        if len(candidates) < 3:
            candidates.append({"id": b["id"], "name": meta.get("name", b["id"]),
                               "score": b.get("score", 0), "rare": rare, "overlap": overlap, "skip": why})
        if not why:
            min_df = min((df.get(r, limit) for r in rare), default=limit)
            eligible.append((overlap, len(rare), -min_df, -len(eligible), b, rare))
    # 合格的里面:先比桶名跟她这句话重合多少(见 name_overlap),再比命中几个稀有词、词有多稀有,一样再按 search() 原来的顺序。
    chosen = None
    if eligible:
        _, _, _, _, b, rare = max(eligible, key=lambda e: (e[0], e[1], e[2], e[3]))
        chosen = (b, rare)
    if chosen is None:
        reason = "empty" if not matches else "no_trusted_hit"
        return {"pick": None, "reason": reason, "candidates": candidates}
    b, rare = chosen
    meta = b.get("metadata", {})
    created = str(meta.get("created", ""))[:10]
    return {
        "pick": {"id": b["id"], "name": meta.get("name", b["id"]), "created": created,
                 "score": b.get("score", 0), "rare": rare,
                 "excerpt": excerpt(b.get("content", ""), max_chars)},
        "reason": "ok",
        "candidates": candidates,
    }

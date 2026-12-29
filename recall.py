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

import asyncio
import json
import logging
import math
import re
from datetime import datetime, timedelta

logger = logging.getLogger("ombre_brain.recall")

# Optional Chinese segmentation (installed in Docker/CI via requirements.txt)
try:
    import jieba as _jieba
    _jieba.setLogLevel(logging.WARNING)
except Exception:  # pragma: no cover
    _jieba = None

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
            eligible.append((overlap, len(rare), -len(eligible), b, rare))
    # 合格的里面:先比桶名跟她这句话重合多少(见 name_overlap),再比命中几个稀有词、词有多稀有,一样再按 search() 原来的顺序。
    chosen = None
    if eligible:
        _, _, _, b, rare = max(eligible, key=lambda e: (e[0], e[1], e[2]))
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


# ============================================================
# 2026-12-29: 混合召回 + 小模型裁判(借鉴 Callback_DLC 思路,自研实现)
#
#   1. 纯闲聊秒跳过(is_chitchat_only):零 API 调用、毫秒返回;
#   2. 双路粗筛(build_candidates):中文切词/IDF(覆盖标题/标签/正文) + 语义向量轮流提名,
#      最多 5 条候选,彻底解决「换个说法找不到 / 标签太长对不上 / 常提主题被封杀」;
#   3. 小模型快判(judge_candidates):最多选 0 或 1 条,凑巧撞词/寒暄/笼统情绪一律选空,
#      超时或异常安全回退到严格规则 pick(),绝不乱弹。
# ============================================================

_CJK_RUN_RE = re.compile(r"[\u3400-\u9fff]+")
_ASCII_TOK_RE = re.compile(r"[a-z0-9_'-]{2,}")
_FILLER_CHARS = set(
    "的了在是我你他她它们和跟与把被给让就都也还很太好真挺超蛮去来看说想要会能过着个这那"
    "一有没不吗呢啊呀吧啦哦嗯嘛哈呵嘿呜唉噢哇呐呗喔哟呀呀"
)
_LEXICAL_STOP = STOP_WORDS | {
    "这个", "那个", "一个", "一些", "一点", "一下", "什么", "怎么", "为什么", "哪里", "时候",
    "感觉", "觉得", "好像", "其实", "但是", "因为", "所以", "如果", "虽然", "然后", "而且",
    "不过", "只是", "就是", "还是", "或者", "已经", "可以", "应该", "没有", "不是", "不会",
    "不能", "不要", "知道", "干嘛", "怎么了", "没事", "好的", "可以", "行吧", "嗯嗯", "哈哈",
    "有点", "一天", "一下", "好多", "超级", "真的", "特别", "非常", "比较", "挺好", "还好",
    "爱我", "想我", "喜欢你", "喜欢我",
}
_MAX_STOP_LEN = max(len(w) for w in _LEXICAL_STOP)
_DEGREE_BRIDGE_RE = re.compile(
    r"([\u3400-\u9fff])(?:今天|昨天|刚才|现在|最近|一直|总是|老是|又|也|都|还)*(?:好|很|太|真|挺|超|特别|非常|有点)+([\u3400-\u9fff])"
)

RECALL_JUDGE_SYSTEM = (
    "你是记忆召回裁判。对比用户当前这句话与每条候选旧事，决定是否自动附上一条旧事，最多选 0 或 1 条。\n"
    '只返回纯 JSON：{"pick":null} 或 {"pick":"0"}（编号必须来自候选列表）。\n'
    "选空：用户只是寒暄、撒娇、发牢骚、道晚安、想安静、随便聊聊，或旧事只是碰巧撞了一个词/笼统情绪，提起会显突兀。\n"
    "选中：旧事与用户此刻说的是同一件具体事、同一个具体人/物/约定，或明显呼应的相似处境，自然接住能帮上忙。\n"
    "宁可空手，绝不硬凑。"
)


_SPLIT_PHRASES = sorted(
    {
        "今天", "昨天", "明天", "现在", "刚才", "上次", "那次", "以前", "之前", "时候",
        "我们", "你们", "他们", "她们", "一起", "一下", "一点", "一个", "一些",
        "这个", "那个", "什么", "怎么", "为什么", "哪里", "就是", "因为", "所以",
        "但是", "如果", "虽然", "然后", "而且", "不过", "只是", "还是", "或者",
        "已经", "可以", "应该", "没有", "不是", "不会", "不能", "不要", "有点",
        "真的", "特别", "非常", "比较", "感觉", "觉得", "好像", "其实",
    },
    key=len,
    reverse=True,
)


def extract_tokens(text: str) -> list[str]:
    """抽取用于混合召回的有意义词元(中文词/二字词 + 英文词),过滤停用词与语气助词。"""
    q = (text or "").strip().lower()
    if not q:
        return []
    tokens: list[str] = []
    for tok in _ASCII_TOK_RE.findall(q):
        if tok not in _LEXICAL_STOP:
            tokens.append(tok)

    # 先按高频连接词/时间词切开,避免产生跨词废片(如「团子今天」→「子今」)
    q_split = q
    for ph in _SPLIT_PHRASES:
        if ph in q_split:
            q_split = q_split.replace(ph, " ")

    for run in _CJK_RUN_RE.findall(q_split):
        if len(run) < 2:
            continue
        # 去掉纯语气助词
        if all(c in _FILLER_CHARS for c in run):
            continue
        if len(run) <= 3:
            cleaned = run.strip("".join(_FILLER_CHARS))
            if len(cleaned) >= 2 and cleaned not in _LEXICAL_STOP:
                tokens.append(cleaned)
            continue
        if _jieba is not None:
            for seg in _jieba.lcut_for_search(run):
                seg = seg.strip()
                if len(seg) >= 2 and seg not in _LEXICAL_STOP and not all(c in _FILLER_CHARS for c in seg):
                    tokens.append(seg)
        else:
            # 无 jieba 时的纯标准库退路:按停用虚字切段,再取 2-3 字块或二字词
            chunks: list[str] = []
            buf: list[str] = []
            for ch in run:
                if ch in _FILLER_CHARS:
                    if buf:
                        chunks.append("".join(buf))
                        buf = []
                else:
                    buf.append(ch)
            if buf:
                chunks.append("".join(buf))
            for part in chunks:
                if len(part) < 2:
                    continue
                if len(part) <= 3:
                    if part not in _LEXICAL_STOP:
                        tokens.append(part)
                else:
                    if part not in _LEXICAL_STOP:
                        for i in range(len(part) - 1):
                            bg = part[i:i + 2]
                            if bg not in _LEXICAL_STOP:
                                tokens.append(bg)
    # 折叠「头好痛 / 胃今天好痛 / 腰好酸 / 牙好疼」中间的程度与时间副词,保留双字症状/动作词元
    for m in _DEGREE_BRIDGE_RE.finditer(q):
        c1, c2 = m.group(1), m.group(2)
        if c1 not in _FILLER_CHARS and c2 not in _FILLER_CHARS:
            pair = c1 + c2
            if pair not in _LEXICAL_STOP:
                tokens.append(pair)

    return list(dict.fromkeys(tokens))


def _cjk_covered_by_chitchat(run: str) -> bool:
    """动态规划判断一段连续中文是否 100% 由停用词与语气虚字拼成(绝不硬抠子串劈碎「工作室」或吞掉「头好痛」)。"""
    n = len(run)
    dp = [False] * (n + 1)
    dp[0] = True
    for i in range(n):
        if not dp[i]:
            continue
        if run[i] in _FILLER_CHARS:
            dp[i + 1] = True
        upper = min(n, i + _MAX_STOP_LEN)
        for j in range(i + 1, upper + 1):
            if run[i:j] in _LEXICAL_STOP:
                dp[j] = True
    return dp[n]


def is_chitchat_only(query: str) -> bool:
    """判断一句话清洗后是否纯粹是寒暄/情绪/口头语,没有具体事件线索(0ms 跳过 API)。"""
    q = (query or "").strip().lower()
    if len(q) < 2:
        return True
    if q in _LEXICAL_STOP:
        return True
    # 英文/数字词元整词判断(防 "ob" 把 "job" 从中间挖断)
    for tok in _ASCII_TOK_RE.findall(q):
        if tok not in _LEXICAL_STOP:
            return False
    cjk_runs = _CJK_RUN_RE.findall(q)
    for run in cjk_runs:
        if not _cjk_covered_by_chitchat(run):
            return False
    return True


def _token_in_text(token: str, text_lower: str) -> bool:
    if _ASCII_WORD_RE.match(token):
        return re.search(rf"(?<![a-z0-9]){re.escape(token)}(?![a-z0-9])", text_lower) is not None
    return token in text_lower


def build_candidates(
    query: str,
    all_buckets: list[dict],
    now: datetime,
    *,
    min_age_hours: float = 24,
    max_chars: int = 240,
    exclude_ids=(),
    is_expired=None,
    vector_results: list[tuple[str, float]] | None = None,
    vector_min_sim: float = 0.68,
    max_candidates: int = 5,
    strip_fn=None,
) -> list[dict]:
    """混合候选粗筛:Arm A(本地中文词/IDF + 标签/标题)与 Arm B(语义向量)轮流提名,去重后取前 max_candidates 条。"""
    exclude = set(exclude_ids or ())
    n_buckets = max(1, len(all_buckets))
    df = WordDF(all_buckets)
    r_limit = rare_limit(len(all_buckets))
    # 放宽 IDF 候选上限,让常聊的真实主题(比如 df=16~30)也能进入裁判候选池
    specific_cap = max(25, math.ceil(n_buckets * 0.12))

    eligible_by_id: dict[str, dict] = {}
    for b in all_buckets:
        bid = b.get("id")
        if not bid or bid in exclude:
            continue
        meta = b.get("metadata", {})
        if excluded_reason(meta, now, min_age_hours, is_expired):
            continue
        eligible_by_id[bid] = b

    if not eligible_by_id:
        return []

    q_tokens = extract_tokens(query)
    # --- Arm A: Lexical IDF + rare tags across name/tags/content ---
    lexical_scored = []
    for bid, b in eligible_by_id.items():
        meta = b.get("metadata", {})
        name = str(meta.get("name", ""))
        name_l = name.lower()
        tags = [str(t) for t in (meta.get("tags") or [])]
        tags_l = " ".join(tags).lower()
        raw_content = str(b.get("content", ""))
        body = strip_fn(raw_content) if strip_fn else raw_content
        body_l = body[:1800].lower()

        rare = rare_tags_in(query, tags, df, r_limit)
        matched_terms: list[str] = list(rare)
        seen_terms = set(rare)
        idf_score = 0.0
        has_specific = bool(rare)

        for tok in q_tokens:
            in_name = _token_in_text(tok, name_l)
            in_tags = _token_in_text(tok, tags_l)
            in_body = _token_in_text(tok, body_l)
            if not (in_name or in_tags or in_body):
                continue
            tok_df = df.get(tok, 0)
            idf = math.log1p(n_buckets / (1.0 + tok_df))
            if tok_df <= specific_cap:
                has_specific = True
            field_boost = 2.2 if in_name else (1.5 if in_tags else 1.0)
            idf_score += idf * field_boost
            if tok not in seen_terms:
                matched_terms.append(tok)
                seen_terms.add(tok)

        if not matched_terms:
            continue
        # 至少命中 1 个较具体的词,或同时命中 >=2 个词,防单靠极泛词把无关旧事拉进候选
        if not has_specific and len(matched_terms) < 2:
            continue

        overlap = name_overlap(query, name, matched_terms)
        lexical_scored.append((overlap, idf_score, len(rare), bid, matched_terms, body))

    lexical_scored.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    lex_by_id = {x[3]: x for x in lexical_scored[: max_candidates * 3]}
    lex_order = [x[3] for x in lexical_scored[: max_candidates * 3]]

    # --- Arm B: Semantic vector hits ---
    vec_sim_by_id: dict[str, float] = {}
    vec_order: list[str] = []
    for bid, sim in (vector_results or []):
        if bid in eligible_by_id and sim >= vector_min_sim and bid not in vec_sim_by_id:
            vec_sim_by_id[bid] = float(sim)
            vec_order.append(bid)
            if len(vec_order) >= max_candidates * 3:
                break

    # --- Interleave Arm A & Arm B (deduped by bucket_id) ---
    merged_ids: list[str] = []
    seen_ids: set[str] = set()
    arms = [lex_order, vec_order]
    max_len = max((len(a) for a in arms), default=0)
    for idx in range(max_len):
        for arm in arms:
            if idx >= len(arm):
                continue
            bid = arm[idx]
            if bid not in seen_ids:
                seen_ids.add(bid)
                merged_ids.append(bid)
                if len(merged_ids) >= max_candidates:
                    break
        if len(merged_ids) >= max_candidates:
            break

    shortlist: list[dict] = []
    for bid in merged_ids:
        b = eligible_by_id[bid]
        meta = b.get("metadata", {})
        raw_content = str(b.get("content", ""))
        body = lex_by_id[bid][5] if bid in lex_by_id else (strip_fn(raw_content) if strip_fn else raw_content)
        matched = lex_by_id[bid][4][:4] if bid in lex_by_id else ["语义联想"]
        sim = vec_sim_by_id.get(bid, 0.0)
        lex_score = round(lex_by_id[bid][1], 2) if bid in lex_by_id else 0.0
        source = "both" if (bid in lex_by_id and bid in vec_sim_by_id) else ("lexical" if bid in lex_by_id else "vector")
        score = round(max(sim * 100.0, min(95.0, 50.0 + lex_score * 5.0)), 2)
        shortlist.append({
            "id": bid,
            "name": str(meta.get("name", bid)),
            "created": str(meta.get("created", ""))[:10],
            "score": score,
            "rare": matched,
            "excerpt": excerpt(body, max_chars),
            "judge_excerpt": excerpt(body, 160),
            "source": source,
            "sim": round(sim, 3),
        })
    return shortlist


def parse_judge_choice(raw: str, valid_ids: set[str]) -> tuple[str, str | None]:
    """严格解析小模型裁判 JSON。返回 ('pick', id) / ('none', None) / ('invalid', None)。"""
    text = str(raw or "").strip()
    if not text:
        return "invalid", None
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.I).strip()
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, TypeError):
        return "invalid", None
    if not isinstance(data, dict) or "pick" not in data:
        return "invalid", None
    choice = data.get("pick")
    if choice is None or choice == "":
        return "none", None
    if isinstance(choice, int) and not isinstance(choice, bool):
        choice = str(choice)
    if isinstance(choice, str) and choice in valid_ids:
        return "pick", choice
    return "invalid", None


async def judge_candidates(
    query: str,
    shortlist: list[dict],
    dehydrator,
    *,
    model: str | None = None,
    timeout: float = 0.75,
) -> dict:
    """用小模型对候选列表做最终裁决(0 或 1 条)。"""
    if not shortlist or dehydrator is None or not getattr(dehydrator, "api_available", False):
        return {"status": "unavailable", "chosen": None, "error": None}
    client = getattr(dehydrator, "client", None)
    use_model = model or getattr(dehydrator, "model", "")
    if client is None or not use_model:
        return {"status": "unavailable", "chosen": None, "error": None}

    items = [
        {"id": str(i), "name": c["name"], "date": c["created"], "excerpt": c["judge_excerpt"]}
        for i, c in enumerate(shortlist)
    ]
    user_msg = json.dumps({"query": query[:300], "candidates": items}, ensure_ascii=False)
    try:
        req_client = client.with_options(timeout=timeout, max_retries=0) if hasattr(client, "with_options") else client
        coro = req_client.chat.completions.create(
            model=use_model,
            messages=[
                {"role": "system", "content": RECALL_JUDGE_SYSTEM},
                {"role": "user", "content": user_msg},
            ],
            max_tokens=40,
            temperature=0.0,
        )
        response = await asyncio.wait_for(coro, timeout=timeout + 0.05)
        raw = response.choices[0].message.content if getattr(response, "choices", None) else ""
    except Exception as exc:
        logger.warning(f"Recall judge failed/timeout: {type(exc).__name__}: {exc}")
        return {"status": "error", "chosen": None, "error": type(exc).__name__}

    valid_ids = {str(i) for i in range(len(shortlist))}
    kind, picked_id = parse_judge_choice(raw, valid_ids)
    if kind == "pick" and picked_id is not None:
        return {"status": "ok", "chosen": shortlist[int(picked_id)], "error": None}
    if kind == "none":
        return {"status": "none", "chosen": None, "error": None}
    return {"status": "error", "chosen": None, "error": "invalid_json"}


async def select_recall(
    query: str,
    all_buckets: list[dict],
    now: datetime,
    *,
    bucket_mgr=None,
    embedding_engine=None,
    dehydrator=None,
    min_age_hours: float = 24,
    max_chars: int = 240,
    exclude_ids=(),
    is_expired=None,
    use_judge: bool = True,
    use_embedding: bool = True,
    judge_model: str | None = None,
    judge_timeout: float = 0.75,
    embed_timeout: float = 0.45,
    vector_min_sim: float = 0.68,
    max_candidates: int = 5,
    strip_fn=None,
) -> dict:
    """自动浮现总入口:
    - 闲聊直接 0ms 空手返回;
    - 开启小模型裁判且有 API key 时:双路粗筛(词元 IDF + 向量) → 小模型终判(0 或 1 条),超时安全回退到严格规则 pick();
    - 关闭裁判或无 API key 时:沿用纯本地严格规则 pick()。"""
    if is_chitchat_only(query):
        return {"pick": None, "reason": "chitchat", "candidates": []}

    judge_ready = bool(use_judge and dehydrator is not None and getattr(dehydrator, "api_available", False))

    if judge_ready:
        vector_results: list[tuple[str, float]] = []
        if use_embedding and embedding_engine is not None and getattr(embedding_engine, "enabled", False):
            try:
                vector_results = await asyncio.wait_for(
                    embedding_engine.search_similar(query, top_k=15, timeout=embed_timeout),
                    timeout=embed_timeout + 0.05,
                )
            except Exception as exc:
                logger.warning(f"Recall vector search skipped/timeout: {type(exc).__name__}: {exc}")

        shortlist = build_candidates(
            query,
            all_buckets,
            now,
            min_age_hours=min_age_hours,
            max_chars=max_chars,
            exclude_ids=exclude_ids,
            is_expired=is_expired,
            vector_results=vector_results,
            vector_min_sim=vector_min_sim,
            max_candidates=max_candidates,
            strip_fn=strip_fn,
        )
        if not shortlist:
            return {"pick": None, "reason": "no_candidates", "candidates": []}

        verdict = await judge_candidates(
            query, shortlist, dehydrator, model=judge_model, timeout=judge_timeout
        )
        obs_cands = [
            {"id": c["id"], "name": c["name"], "score": c["score"], "rare": c["rare"], "source": c["source"], "skip": ""}
            for c in shortlist[:3]
        ]
        if verdict["status"] == "ok" and verdict["chosen"]:
            c = verdict["chosen"]
            return {
                "pick": {
                    "id": c["id"], "name": c["name"], "created": c["created"],
                    "score": c["score"], "rare": c["rare"], "excerpt": c["excerpt"],
                },
                "reason": "judge_ok",
                "candidates": obs_cands,
            }
        if verdict["status"] == "none":
            for oc in obs_cands:
                oc["skip"] = "judge_none"
            return {"pick": None, "reason": "judge_none", "candidates": obs_cands}
        # 裁判超时或返回异常:只回退到严格规则 pick(),绝不把未经裁判的纯向量候选放出去

    # 严格规则路径(关闭裁判 / 无 API key / 裁判超时兜底)
    if bucket_mgr is not None:
        matches = await bucket_mgr.search(
            query, limit=max(20, len(all_buckets)), use_embedding=False, all_buckets=all_buckets
        )
        if strip_fn:
            matches = [{**b, "content": strip_fn(b.get("content", ""))} for b in matches]
    else:
        matches = [{**b, "content": strip_fn(b.get("content", ""))} for b in all_buckets] if strip_fn else all_buckets
    out = pick(
        query, matches, all_buckets, now,
        min_age_hours=min_age_hours, max_chars=max_chars,
        exclude_ids=exclude_ids, is_expired=is_expired,
    )
    if judge_ready:
        out["reason"] = "fallback_ok" if out["pick"] else "judge_error_empty"
    return out

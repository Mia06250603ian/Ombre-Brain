# ============================================================
# Module: Memory Bucket Manager (bucket_manager.py)
# 模块：记忆桶管理器
#
# CRUD operations, multi-dimensional index search, activation updates
# for memory buckets.
# 记忆桶的增删改查、多维索引搜索、激活更新。
#
# Core design:
# 核心逻辑：
#   - Each bucket = one Markdown file (YAML frontmatter + body)
#     每个记忆桶 = 一个 Markdown 文件
#   - Storage by type: permanent / dynamic / archive
#     存储按类型分目录
#   - Multi-dimensional soft index: domain + valence/arousal + fuzzy text
#     多维软索引：主题域 + 情感坐标 + 文本模糊匹配
#   - Search strategy: domain pre-filter → weighted multi-dim ranking
#     搜索策略：主题域预筛 → 多维加权精排
#   - Emotion coordinates based on Russell circumplex model:
#     情感坐标基于环形情感模型（Russell circumplex）：
#       valence (0~1): 0=negative → 1=positive
#       arousal (0~1): 0=calm → 1=excited
#
# Depended on by: server.py, decay_engine.py
# 被谁依赖：server.py, decay_engine.py
# ============================================================

import copy
import os
import re
import math
import logging
import shutil
from datetime import datetime
from pathlib import Path
from typing import Optional

import frontmatter
from rapidfuzz import fuzz

from utils import generate_bucket_id, sanitize_name, safe_path, now_iso

logger = logging.getLogger("ombre_brain.bucket")


# Optional Chinese word segmentation (installed in production via requirements.txt)
try:
    import jieba as _jieba
    _jieba.setLogLevel(logging.WARNING)
except Exception:  # pragma: no cover
    _jieba = None

_CJK_RE = re.compile(r"[\u3400-\u9fff]+")
_ASCII_TOKEN_RE = re.compile(r"[a-z0-9_'-]{2,}")
_SEARCH_STOP_TERMS = {
    "的", "了", "在", "是", "我", "你", "他", "她", "它", "们", "我们", "你们", "他们", "她们",
    "和", "跟", "与", "把", "被", "给", "让", "就", "都", "也", "还", "很", "太", "好", "真",
    "去", "来", "看", "说", "想", "要", "会", "能", "过", "着", "个", "这", "那", "这个", "那个",
    "一个", "一些", "有", "没有", "没", "不", "不是", "吗", "呢", "啊", "呀", "吧", "啦", "哦",
    "嗯", "嘛", "哈", "哈哈", "上次", "那次", "以前", "之前", "时候", "今天", "昨天", "明天",
    "现在", "刚才", "一起", "一下", "一点", "怎么", "什么", "为什么", "哪里", "什么时候",
    "the", "and", "for", "are", "but", "not", "you", "with", "this", "that", "from", "have",
}
_SEARCH_STOP_CHARS = set("的了在是我你他她们和跟与把被给让就都也还很太去来看说想要会能过着个这那一有没不吗呢啊呀吧啦哦嗯嘛")


def extract_search_terms(query: str) -> list[str]:
    """Split a Chinese/English query into meaningful search terms without breaking 2-3 char names."""
    q = (query or "").strip().lower()
    if not q:
        return []
    # Explicit whitespace-separated multi-term queries (e.g. "asyncio Python event loop")
    ws_parts = [p for p in q.split() if len(p) >= 2 and p not in _SEARCH_STOP_TERMS]
    if len(ws_parts) >= 2:
        return list(dict.fromkeys(ws_parts))

    terms: list[str] = []
    for tok in _ASCII_TOKEN_RE.findall(q):
        if tok not in _SEARCH_STOP_TERMS:
            terms.append(tok)

    q_cjk = q
    for ph in ("上次", "那次", "以前", "之前", "时候", "今天", "昨天", "明天", "现在", "刚才",
               "我们", "你们", "他们", "她们", "一起", "一下", "一点", "一个", "这个", "那个"):
        if ph in q_cjk:
            q_cjk = q_cjk.replace(ph, " ")

    for run in _CJK_RE.findall(q_cjk):
        if len(run) < 2:
            continue
        if len(run) <= 3:
            if run not in _SEARCH_STOP_TERMS:
                terms.append(run)
            continue
        # Strip leading/trailing function chars and split on function chars into content chunks
        if _jieba is not None:
            for seg in _jieba.lcut_for_search(run):
                seg = seg.strip()
                if (
                    len(seg) >= 2
                    and seg not in _SEARCH_STOP_TERMS
                    and not all(c in _SEARCH_STOP_CHARS for c in seg)
                ):
                    terms.append(seg)
        else:
            # Pure-stdlib fallback: split on function chars, keep 2-3 char chunks or bigrams
            chunk = []
            chunks = []
            for ch in run:
                if ch in _SEARCH_STOP_CHARS:
                    if chunk:
                        chunks.append("".join(chunk))
                        chunk = []
                else:
                    chunk.append(ch)
            if chunk:
                chunks.append("".join(chunk))
            for part in chunks:
                if len(part) < 2:
                    continue
                if len(part) <= 3:
                    if part not in _SEARCH_STOP_TERMS:
                        terms.append(part)
                else:
                    for i in range(len(part) - 1):
                        bg = part[i:i + 2]
                        if bg not in _SEARCH_STOP_TERMS:
                            terms.append(bg)
    return list(dict.fromkeys(terms))


class BucketManager:
    """
    Memory bucket manager — entry point for all bucket CRUD operations.
    Buckets are stored as Markdown files with YAML frontmatter for metadata
    and body for content. Natively compatible with Obsidian browsing/editing.
    记忆桶管理器 —— 所有桶的 CRUD 操作入口。
    桶以 Markdown 文件存储，YAML frontmatter 存元数据，正文存内容。
    天然兼容 Obsidian 直接浏览和编辑。
    """

    def __init__(self, config: dict, embedding_engine=None):
        # --- Read storage paths from config / 从配置中读取存储路径 ---
        self.base_dir = config["buckets_dir"]
        self.permanent_dir = os.path.join(self.base_dir, "permanent")
        self.dynamic_dir = os.path.join(self.base_dir, "dynamic")
        self.archive_dir = os.path.join(self.base_dir, "archive")
        self.feel_dir = os.path.join(self.base_dir, "feel")
        self.fuzzy_threshold = config.get("matching", {}).get("fuzzy_threshold", 50)
        # Per-file parsed bucket cache keyed by file_path -> (mtime_ns, size, bucket_dict)
        self._bucket_cache: dict[str, tuple[int, int, dict]] = {}
        self.max_results = config.get("matching", {}).get("max_results", 5)

        # --- Wikilink config / 双链配置 ---
        wikilink_cfg = config.get("wikilink", {})
        self.wikilink_enabled = wikilink_cfg.get("enabled", True)
        self.wikilink_use_tags = wikilink_cfg.get("use_tags", False)
        self.wikilink_use_domain = wikilink_cfg.get("use_domain", True)
        self.wikilink_use_auto_keywords = wikilink_cfg.get("use_auto_keywords", True)
        self.wikilink_auto_top_k = wikilink_cfg.get("auto_top_k", 8)
        self.wikilink_min_len = wikilink_cfg.get("min_keyword_len", 2)
        self.wikilink_exclude_keywords = set(wikilink_cfg.get("exclude_keywords", []))
        self.wikilink_stopwords = {
            "的", "了", "在", "是", "我", "有", "和", "就", "不", "人",
            "都", "一个", "上", "也", "很", "到", "说", "要", "去",
            "你", "会", "着", "没有", "看", "好", "自己", "这", "他", "她",
            "我们", "你们", "他们", "然后", "今天", "昨天", "明天", "一下",
            "the", "and", "for", "are", "but", "not", "you", "all", "can",
            "had", "her", "was", "one", "our", "out", "has", "have", "with",
            "this", "that", "from", "they", "been", "said", "will", "each",
        }
        self.wikilink_stopwords |= {w.lower() for w in self.wikilink_exclude_keywords}

        # --- Search scoring weights / 检索权重配置 ---
        scoring = config.get("scoring_weights", {})
        self.w_topic = scoring.get("topic_relevance", 4.0)
        self.w_emotion = scoring.get("emotion_resonance", 2.0)
        self.w_time = scoring.get("time_proximity", 1.5)
        self.w_importance = scoring.get("importance", 1.0)
        self.content_weight = scoring.get("content_weight", 2.0)  # body×2 > domain×1.5 (tier-2 per D1 spec)

        # --- Optional embedding engine for pre-filtering / 可选 embedding 引擎，用于预筛候选集 ---
        self.embedding_engine = embedding_engine

        # --- Write-ahead snapshot dir / 写前快照目录 ---
        # Any content overwrite or delete first copies the current file here,
        # so a bad write can always be undone (daily backup only covers yesterday).
        # 任何内容覆盖或删除前，先把当前文件拷进这里；误操作随时可恢复
        # （每日备份只救得回昨天，这里救得回上一秒）。
        self.history_dir = os.path.join(self.base_dir, ".history")
        self.history_keep = int(config.get("history", {}).get("keep_per_bucket", 20))

    # ---------------------------------------------------------
    # Create a new bucket
    # 创建新桶
    # Write content and metadata into a .md file
    # 将内容和元数据写入一个 .md 文件
    # ---------------------------------------------------------
    async def create(
        self,
        content: str,
        tags: list[str] = None,
        importance: int = 5,
        domain: list[str] = None,
        valence: float = 0.5,
        arousal: float = 0.3,
        bucket_type: str = "dynamic",
        name: str = None,
        pinned: bool = False,
        protected: bool = False,
    ) -> str:
        """
        Create a new memory bucket, return bucket ID.
        创建一个新的记忆桶，返回桶 ID。

        pinned/protected=True: bucket won't be merged, decayed, or have importance changed.
        Importance is locked to 10 for pinned/protected buckets.
        pinned/protected 桶不参与合并与衰减，importance 强制锁定为 10。
        """
        bucket_id = generate_bucket_id()
        bucket_name = sanitize_name(name) if name else bucket_id
        # feel buckets are allowed to have empty domain; others default to ["未分类"]
        if bucket_type == "feel":
            domain = domain if domain is not None else []
        else:
            domain = domain or ["未分类"]
        tags = tags or []
        linked_content = content  # wikilink injection disabled; LLM adds [[]] via prompt

        # --- Pinned/protected buckets: lock importance to 10 ---
        # --- 钉选/保护桶：importance 强制锁定为 10 ---
        if pinned or protected:
            importance = 10

        # --- Build YAML frontmatter metadata / 构建元数据 ---
        metadata = {
            "id": bucket_id,
            "name": bucket_name,
            "tags": tags,
            "domain": domain,
            "valence": max(0.0, min(1.0, valence)),
            "arousal": max(0.0, min(1.0, arousal)),
            "importance": max(1, min(10, importance)),
            "type": bucket_type,
            "created": now_iso(),
            "last_active": now_iso(),
            "activation_count": 0,
        }
        if pinned:
            metadata["pinned"] = True
        if protected:
            metadata["protected"] = True

        # --- Assemble Markdown file (frontmatter + body) ---
        # --- 组装 Markdown 文件 ---
        post = frontmatter.Post(linked_content, **metadata)

        # --- Choose directory by type + primary domain ---
        # --- 按类型 + 主题域选择存储目录 ---
        if bucket_type == "permanent" or pinned:
            type_dir = self.permanent_dir
            if pinned and bucket_type != "permanent":
                metadata["type"] = "permanent"
        elif bucket_type == "feel":
            type_dir = self.feel_dir
        else:
            type_dir = self.dynamic_dir
        if bucket_type == "feel":
            primary_domain = "沉淀物"  # feel subfolder name
        else:
            primary_domain = sanitize_name(domain[0]) if domain else "未分类"
        target_dir = os.path.join(type_dir, primary_domain)
        os.makedirs(target_dir, exist_ok=True)

        # --- Filename: readable_name_bucketID.md (Obsidian friendly) ---
        # --- 文件名：可读名称_桶ID.md ---
        if bucket_name and bucket_name != bucket_id:
            filename = f"{bucket_name}_{bucket_id}.md"
        else:
            filename = f"{bucket_id}.md"
        file_path = safe_path(target_dir, filename)

        try:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))
        except OSError as e:
            logger.error(f"Failed to write bucket file / 写入桶文件失败: {file_path}: {e}")
            raise

        logger.info(
            f"Created bucket / 创建记忆桶: {bucket_id} ({bucket_name}) → {primary_domain}/"
            + (" [PINNED]" if pinned else "") + (" [PROTECTED]" if protected else "")
        )
        return bucket_id

    # ---------------------------------------------------------
    # Read bucket content
    # 读取桶内容
    # Returns {"id", "metadata", "content", "path"} or None
    # ---------------------------------------------------------
    async def get(self, bucket_id: str) -> Optional[dict]:
        """
        Read a single bucket by ID.
        根据 ID 读取单个桶。
        """
        if not bucket_id or not isinstance(bucket_id, str):
            return None
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return None
        return self._load_bucket(file_path)

    # ---------------------------------------------------------
    # Move bucket between directories
    # 在目录间移动桶文件
    # ---------------------------------------------------------
    def _move_bucket(self, file_path: str, target_type_dir: str, domain: list[str] = None) -> str:
        """
        Move a bucket file to a new type directory, preserving domain subfolder.
        Returns new file path.
        """
        primary_domain = sanitize_name(domain[0]) if domain else "未分类"
        target_dir = os.path.join(target_type_dir, primary_domain)
        os.makedirs(target_dir, exist_ok=True)
        filename = os.path.basename(file_path)
        new_path = safe_path(target_dir, filename)
        if os.path.normpath(file_path) != os.path.normpath(new_path):
            os.rename(file_path, new_path)
            logger.info(f"Moved bucket / 移动记忆桶: {filename} → {target_dir}/")
        return new_path

    # ---------------------------------------------------------
    # Update bucket
    # 更新桶
    # Supports: content, tags, importance, valence, arousal, name, resolved
    # ---------------------------------------------------------
    # ---------------------------------------------------------
    # Write-ahead snapshot / 写前快照
    # ---------------------------------------------------------
    def _snapshot(self, file_path: str, bucket_id: str, op: str) -> None:
        """
        Copy the bucket's current file into .history/{id}/ before a destructive
        write. Failure to snapshot never blocks the write itself (best-effort),
        but is logged loudly.
        破坏性写入前把当前文件拷进 .history/{id}/。快照失败不阻塞写入
        （尽力而为），但会大声记日志。
        """
        try:
            dest_dir = os.path.join(self.history_dir, bucket_id)
            os.makedirs(dest_dir, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
            dest = os.path.join(dest_dir, f"{stamp}_{op}.md")
            if os.path.exists(dest):  # two writes in the same second
                dest = os.path.join(dest_dir, f"{stamp}_{op}_{os.getpid()}{len(os.listdir(dest_dir))}.md")
            shutil.copy2(file_path, dest)
            # Prune oldest beyond keep limit / 超出保留上限删最旧
            snaps = sorted(os.listdir(dest_dir))
            for old in snaps[: max(0, len(snaps) - self.history_keep)]:
                os.remove(os.path.join(dest_dir, old))
            logger.info(f"Snapshot before {op} / 写前快照: {bucket_id} → {os.path.basename(dest)}")
        except Exception as e:
            logger.error(f"SNAPSHOT FAILED (write proceeds) / 快照失败(写入继续): {bucket_id}: {e}")

    def list_history(self, bucket_id: str) -> list[dict]:
        """List snapshots for a bucket, newest first. 列出某桶的快照，新的在前。"""
        dest_dir = os.path.join(self.history_dir, bucket_id)
        if not os.path.isdir(dest_dir):
            return []
        out = []
        for fn in sorted(os.listdir(dest_dir), reverse=True):
            if not fn.endswith(".md"):
                continue
            base = fn[:-3]
            parts = base.split("_", 1)
            out.append({
                "version": base,
                "time": parts[0],
                "op": parts[1] if len(parts) > 1 else "?",
                "size": os.path.getsize(os.path.join(dest_dir, fn)),
            })
        return out

    def existing_bucket_ids(self) -> set:
        """
        一次扫出「现在还在的桶 id」。
        为什么要它:回收站要判断「这个 id 的桶还在不在」，逐个调 `_find_bucket_file`
        会把整棵目录树走一遍 × 候选个数(编辑也留快照，候选可能接近全部桶)。这里一趟走完。
        匹配规则和 `_find_bucket_file` 一致:文件名是 `{名字}_{id}.md` 或 `{id}.md`，
        **id 永远是最后一段**(名字里带下划线也不影响)。两种形态都收进来。
        """
        ids = set()
        for dir_path in [self.permanent_dir, self.dynamic_dir, self.archive_dir, self.feel_dir]:
            if not os.path.exists(dir_path):
                continue
            for root, _, files in os.walk(dir_path):
                for fname in files:
                    if not fname.endswith(".md"):
                        continue
                    stem = fname[:-3]
                    ids.add(stem)
                    if "_" in stem:
                        ids.add(stem.rsplit("_", 1)[-1])
        return ids

    def list_trash(self) -> list[dict]:
        """
        回收站:列出「桶已经不在了、但写前快照还留着」的记忆，新删的在前。
        **只读**——不动任何文件。

        数据从哪来:`delete()` 在删之前会把整个文件拷进 `.history/{id}/`(见 `_snapshot`)，
        桶没了、这个目录还在，就是「可以捞回来的」。⚠️ 注意 `.history/` 里**不只有删掉的**——
        改内容同样留快照，所以必须拿 `existing_bucket_ids()` 把还活着的滤掉。

        每条给的是**最新那份快照**里的信息(删之前的最后状态)，`version` 就是恢复时要传的版本号。
        """
        out = []
        if not os.path.isdir(self.history_dir):
            return out
        alive = self.existing_bucket_ids()
        for bucket_id in os.listdir(self.history_dir):
            if bucket_id in alive:
                continue
            if not os.path.isdir(os.path.join(self.history_dir, bucket_id)):
                continue
            snaps = self.list_history(bucket_id)
            if not snaps:
                continue
            newest = snaps[0]
            snap = self.read_history_version(bucket_id, newest["version"]) or {}
            meta = snap.get("metadata") or {}
            content = snap.get("content") or ""
            # 快照文件名是 `YYYYMMDD-HHMMSS_{op}.md`，前半段就是当时的时间
            stamp = newest.get("time") or ""
            try:
                deleted_at = datetime.strptime(stamp, "%Y%m%d-%H%M%S").isoformat()
            except ValueError:
                deleted_at = ""
            out.append({
                "id": bucket_id,
                "name": meta.get("name") or bucket_id,
                "type": meta.get("type", "dynamic"),
                "domain": meta.get("domain") or [],
                "importance": meta.get("importance"),
                "pinned": bool(meta.get("pinned")),
                "created": str(meta.get("created") or ""),
                "deleted_at": deleted_at,
                # op 正常是 delete;不是的话说明桶是被别的方式弄没的(比如直接删文件)，照样列出来
                "last_op": newest.get("op", "?"),
                "version": newest["version"],
                "snapshots": len(snaps),
                "content_preview": content[:120],
            })
        out.sort(key=lambda x: x["deleted_at"], reverse=True)
        return out

    def read_history_version(self, bucket_id: str, version: str) -> Optional[dict]:
        """
        Load one snapshot's content+metadata. version 为 list_history 返回的 version 字段。
        """
        safe_version = os.path.basename(version.strip())
        if safe_version.endswith(".md"):
            safe_version = safe_version[:-3]
        path = os.path.join(self.history_dir, bucket_id, safe_version + ".md")
        if not os.path.isfile(path):
            return None
        try:
            post = frontmatter.load(path)
            return {"content": post.content, "metadata": dict(post.metadata)}
        except Exception as e:
            logger.error(f"Failed to read snapshot / 读快照失败: {path}: {e}")
            return None

    async def restore_from_history(self, bucket_id: str, version: str) -> Optional[dict]:
        """
        Restore a bucket to a snapshot version (full file: content + metadata).
        Handles both overwrite-recovery (bucket exists → its current state is
        snapshotted first) and undelete (file gone → rebuilt from snapshot).
        Returns {"content", "metadata"} on success, None if snapshot not found.
        把桶恢复到某个快照版本(整个文件:正文+元数据)。桶还在=先快照当前
        状态再覆盖;桶被删了=按快照里的元数据重建文件。
        """
        safe_version = os.path.basename(version.strip())
        if safe_version.endswith(".md"):
            safe_version = safe_version[:-3]
        snap_path = os.path.join(self.history_dir, bucket_id, safe_version + ".md")
        if not os.path.isfile(snap_path):
            return None
        snap = self.read_history_version(bucket_id, safe_version)
        if not snap:
            return None

        file_path = self._find_bucket_file(bucket_id)
        try:
            if file_path:
                self._snapshot(file_path, bucket_id, "restore")  # 当前状态也留底,恢复可再反悔
            else:
                meta = snap["metadata"]
                btype = meta.get("type", "dynamic")
                type_dir = {
                    "permanent": self.permanent_dir,
                    "feel": self.feel_dir,
                    "archive": self.archive_dir,
                }.get(btype, self.dynamic_dir)
                domain = meta.get("domain") or ["未分类"]
                target_dir = os.path.join(type_dir, sanitize_name(domain[0]) or "未分类")
                os.makedirs(target_dir, exist_ok=True)
                bname = sanitize_name(meta.get("name", "")) if meta.get("name") else ""
                filename = f"{bname}_{bucket_id}.md" if bname else f"{bucket_id}.md"
                file_path = safe_path(target_dir, filename)
            shutil.copy2(snap_path, file_path)
        except Exception as e:
            logger.error(f"Restore failed / 恢复失败: {bucket_id}@{safe_version}: {e}")
            return None
        logger.info(f"Restored / 已恢复: {bucket_id} ← {safe_version}")
        return snap

    async def update(self, bucket_id: str, **kwargs) -> bool:
        """
        Update bucket content or metadata fields.
        更新桶的内容或元数据字段。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        # Content overwrite is the destructive path — snapshot first.
        # Metadata-only updates (importance/resolved/...) don't lose data and
        # happen constantly; snapshotting them would flood the history.
        # 只有内容覆盖是破坏性路径，先快照;纯元数据修改不丢数据且高频，不快照。
        if "content" in kwargs:
            self._snapshot(file_path, bucket_id, "update")

        try:
            post = frontmatter.load(file_path)
        except Exception as e:
            logger.warning(f"Failed to load bucket for update / 加载桶失败: {file_path}: {e}")
            return False

        # --- Pinned/protected buckets: lock importance to 10, ignore importance changes ---
        # --- 钉选/保护桶：importance 不可修改，强制保持 10 ---
        is_pinned = post.get("pinned", False) or post.get("protected", False)
        if is_pinned:
            kwargs.pop("importance", None)  # silently ignore importance update

        # --- Update only fields that were passed in / 只改传入的字段 ---
        if "content" in kwargs:
            post.content = kwargs["content"]  # wikilink injection disabled; LLM adds [[]] via prompt
        if "tags" in kwargs:
            post["tags"] = kwargs["tags"]
        if "importance" in kwargs:
            post["importance"] = max(1, min(10, int(kwargs["importance"])))
        if "domain" in kwargs:
            post["domain"] = kwargs["domain"]
        if "valence" in kwargs:
            post["valence"] = max(0.0, min(1.0, float(kwargs["valence"])))
        if "arousal" in kwargs:
            post["arousal"] = max(0.0, min(1.0, float(kwargs["arousal"])))
        if "name" in kwargs:
            post["name"] = sanitize_name(kwargs["name"])
        if "resolved" in kwargs:
            post["resolved"] = bool(kwargs["resolved"])
        if "pinned" in kwargs:
            post["pinned"] = bool(kwargs["pinned"])
            if kwargs["pinned"]:
                post["importance"] = 10  # pinned → lock importance to 10
        if "digested" in kwargs:
            post["digested"] = bool(kwargs["digested"])
        if "dormant" in kwargs:
            post["dormant"] = bool(kwargs["dormant"])
        if "model_valence" in kwargs:
            post["model_valence"] = max(0.0, min(1.0, float(kwargs["model_valence"])))
        # --- 前瞻记忆:触发日期(YYYY-MM-DD)。空串=清除;设新日期时重置已处理标记 ---
        if "trigger_date" in kwargs:
            if kwargs["trigger_date"]:
                post["trigger_date"] = str(kwargs["trigger_date"])
                post["trigger_handled"] = False
            else:
                post.metadata.pop("trigger_date", None)
                post.metadata.pop("trigger_handled", None)
        if "trigger_handled" in kwargs:
            post["trigger_handled"] = bool(kwargs["trigger_handled"])
        # --- 否认计数(2026-08-19):她纠正过这条记忆几次。检索时按次数乘法降权 ---
        if "denied" in kwargs:
            post["denied"] = max(0, int(kwargs["denied"]))
        # --- 到期日(2026-08-19):YYYY-MM-DD。过期后退出检索,数据保留可查。空串=清除 ---
        #     与 trigger_date 是一对镜像:那个是「到那天浮现」,这个是「到那天退休」。
        if "expires_at" in kwargs:
            if kwargs["expires_at"]:
                post["expires_at"] = str(kwargs["expires_at"])
            else:
                post.metadata.pop("expires_at", None)

        # --- Auto-refresh activation time / 自动刷新激活时间 ---
        # ⚠️ touch=False 时刻意不刷新:「她纠正了我」不是「这条记忆活跃了」。
        #    时间分 _calc_time_score 是按 last_active 算的(越近分越高),
        #    否认时若顺手刷新,等于一边降权一边加权,自己打自己(2026-08-19 读代码时发现)。
        if kwargs.get("touch", True):
            post["last_active"] = now_iso()

        try:
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))
        except OSError as e:
            logger.error(f"Failed to write bucket update / 写入桶更新失败: {file_path}: {e}")
            return False

        # --- Auto-move: pinned → permanent/ ---
        # --- 自动移动：钉选 → permanent/ ---
        # NOTE: resolved buckets are NOT auto-archived here.
        # They stay in dynamic/ and decay naturally until score < threshold.
        # 注意：resolved 桶不在此自动归档，留在 dynamic/ 随衰减引擎自然归档。
        domain = post.get("domain", ["未分类"])
        if kwargs.get("pinned") and post.get("type") != "permanent":
            post["type"] = "permanent"
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))
            self._move_bucket(file_path, self.permanent_dir, domain)

        logger.info(f"Updated bucket / 更新记忆桶: {bucket_id}")
        return True

    # ---------------------------------------------------------
    # Wikilink injection — DISABLED
    # 自动添加 Obsidian 双链 — 已禁用
    # Now handled by LLM prompts (Gemini adds [[]] for proper nouns)
    # 现在由 LLM prompt 处理（Gemini 对人名/地名/专有名词加 [[]]）
    # ---------------------------------------------------------
    # def _apply_wikilinks(self, content, tags, domain, name): ...
    # def _collect_wikilink_keywords(self, content, tags, domain, name): ...
    # def _normalize_keywords(self, keywords): ...
    # def _extract_auto_keywords(self, content): ...

    # ---------------------------------------------------------
    # Delete bucket
    # 删除桶
    # ---------------------------------------------------------
    async def delete(self, bucket_id: str) -> bool:
        """
        Delete a memory bucket file.
        删除指定的记忆桶文件。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        self._snapshot(file_path, bucket_id, "delete")

        try:
            os.remove(file_path)
        except OSError as e:
            logger.error(f"Failed to delete bucket file / 删除桶文件失败: {file_path}: {e}")
            return False

        logger.info(f"Deleted bucket / 删除记忆桶: {bucket_id}")
        return True

    # ---------------------------------------------------------
    # Touch bucket (refresh activation time + increment count)
    # 触碰桶（刷新激活时间 + 累加激活次数）
    # Called on every recall hit; affects decay score.
    # 每次检索命中时调用，影响衰减得分。
    # ---------------------------------------------------------
    async def touch(self, bucket_id: str) -> None:
        """
        Update a bucket's last activation time and count.
        Also triggers time ripple: nearby memories get a slight activation boost.
        更新桶的最后激活时间和激活次数。
        同时触发时间涟漪：时间上相邻的记忆轻微唤醒。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return

        try:
            post = frontmatter.load(file_path)
            post["last_active"] = now_iso()
            post["activation_count"] = post.get("activation_count", 0) + 1
            if post.get("dormant"):
                post["dormant"] = False  # any touch wakes a dormant bucket

            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))

            # --- Time ripple: boost nearby memories within ±48h ---
            # --- 时间涟漪：±48小时内的记忆轻微唤醒 ---
            current_time = datetime.fromisoformat(str(post.get("created", post.get("last_active", ""))))
            await self._time_ripple(bucket_id, current_time)
        except Exception as e:
            logger.warning(f"Failed to touch bucket / 触碰桶失败: {bucket_id}: {e}")

    async def _time_ripple(self, source_id: str, reference_time: datetime, hours: float = 48.0) -> None:
        """
        Slightly boost activation_count of buckets created/activated near the reference time.
        轻微提升时间相邻桶的激活次数（+0.3），不改 last_active 避免递归唤醒。
        Max 5 buckets rippled per touch to bound I/O.
        """
        try:
            all_buckets = await self.list_all(include_archive=False)
        except Exception:
            return

        rippled = 0
        max_ripple = 5
        for bucket in all_buckets:
            if rippled >= max_ripple:
                break
            if bucket["id"] == source_id:
                continue
            meta = bucket.get("metadata", {})
            # Skip pinned/permanent/feel
            if meta.get("pinned") or meta.get("protected") or meta.get("type") in ("permanent", "feel"):
                continue

            created_str = meta.get("created", meta.get("last_active", ""))
            try:
                created = datetime.fromisoformat(str(created_str))
                delta_hours = abs((reference_time - created).total_seconds()) / 3600
            except (ValueError, TypeError):
                continue

            if delta_hours <= hours:
                # Boost activation_count by 0.3 (fractional), don't change last_active
                file_path = self._find_bucket_file(bucket["id"])
                if not file_path:
                    continue
                try:
                    post = frontmatter.load(file_path)
                    current_count = post.get("activation_count", 1)
                    # Store as float for fractional increments; calculate_score handles it
                    post["activation_count"] = round(current_count + 0.3, 1)
                    with open(file_path, "w", encoding="utf-8") as f:
                        f.write(frontmatter.dumps(post))
                    rippled += 1
                except Exception:
                    continue

    # ---------------------------------------------------------
    # Multi-dimensional search (core feature)
    # 多维搜索（核心功能）
    #
    # Strategy: domain pre-filter → weighted multi-dim ranking
    # 策略：主题域预筛 → 多维加权精排
    #
    # Ranking formula:
    #   total = topic(×w_topic) + emotion(×w_emotion)
    #           + time(×w_time) + importance(×w_importance)
    #
    # Per-dimension scores (normalized to 0~1):
    #   topic     = rapidfuzz weighted match (name/tags/domain/body)
    #   emotion   = 1 - Euclidean distance (query v/a vs bucket v/a)
    #   time      = e^(-0.02 × days) (recent memories first)
    #   importance = importance / 10
    # ---------------------------------------------------------
    async def search(
        self,
        query: str,
        limit: int = None,
        domain_filter: list[str] = None,
        query_valence: float = None,
        query_arousal: float = None,
        use_embedding: bool = True,
        all_buckets: list[dict] = None,
        vector_results: list[tuple[str, float]] = None,
    ) -> list[dict]:
        """
        Multi-dimensional indexed search for memory buckets.
        多维索引搜索记忆桶。

        domain_filter: pre-filter by domain (None = search all)
        query_valence/arousal: emotion coordinates for resonance scoring
        use_embedding / all_buckets(2026-09-30,给自动浮现 /api/recall 用;默认值 = 原行为):
          use_embedding=False 跳过向量预筛 —— 自动浮现只认原话里的稀有标签,向量那一步用不上,
            还会每句话多调一次 embedding API(慢、花额度);
          all_buckets 传进来就不再自己 list_all 一遍(调用方已经读过全库)。
        vector_results(2026-12-25):调用方已算好向量近邻时直接传入,避免 breath 重复调两次 embedding API。
        """
        if not query or not query.strip():
            return []

        limit = limit or self.max_results
        if all_buckets is None:
            all_buckets = await self.list_all(include_archive=False)

        if not all_buckets:
            return []

        # --- Layer 1: domain pre-filter (fast scope reduction) ---
        # --- 第一层：主题域预筛（快速缩小范围）---
        if domain_filter:
            filter_set = {d.lower() for d in domain_filter}
            candidates = [
                b for b in all_buckets
                if {d.lower() for d in b["metadata"].get("domain", [])} & filter_set
            ]
            # Fall back to full search if pre-filter yields nothing
            # 预筛为空则回退全量搜索
            if not candidates:
                candidates = all_buckets
        else:
            candidates = all_buckets

        # --- Layer 1.5: embedding pre-filter (optional, reduces multi-dim ranking set) ---
        # --- 第1.5层：embedding 预筛（可选，缩小精排候选集）---
        if use_embedding and self.embedding_engine and self.embedding_engine.enabled:
            try:
                if vector_results is None:
                    vector_results = await self.embedding_engine.search_similar(query, top_k=50)
                if vector_results:
                    vector_ids = {bid for bid, _ in vector_results[:50]}
                    emb_candidates = [b for b in candidates if b["id"] in vector_ids]
                    if emb_candidates:
                        # Always keep buckets where query exactly matches a tag,
                        # even if embedding didn't rank them in top-50.
                        # This prevents embedding from silently dropping tag-exact hits.
                        q_lower = query.strip().lower()
                        tag_exact = [
                            b for b in candidates
                            if b["id"] not in vector_ids
                            and any(
                                q_lower == t.lower() or q_lower in t.lower() or t.lower() in q_lower
                                for t in b["metadata"].get("tags", [])
                            )
                        ]
                        candidates = emb_candidates + tag_exact
                    # else: keep original candidates as fallback
            except Exception as e:
                logger.warning(f"Embedding pre-filter failed, using fuzzy only / embedding 预筛失败: {e}")

        # --- Layer 2: weighted multi-dim ranking ---
        # --- 第二层：多维加权精排 ---
        scored = []
        for bucket in candidates:
            meta = bucket.get("metadata", {})

            try:
                # Dim 1: topic relevance (fuzzy text, 0~1)
                topic_score = self._calc_topic_score(query, bucket)

                # Dim 2: emotion resonance (coordinate distance, 0~1)
                emotion_score = self._calc_emotion_score(
                    query_valence, query_arousal, meta
                )

                # Dim 3: time proximity (exponential decay, 0~1)
                time_score = self._calc_time_score(meta)

                # Dim 4: importance (direct normalization)
                importance_score = max(1, min(10, int(meta.get("importance", 5)))) / 10.0

                # --- Weighted sum / 加权求和 ---
                total = (
                    topic_score * self.w_topic
                    + emotion_score * self.w_emotion
                    + time_score * self.w_time
                    + importance_score * self.w_importance
                )
                # Normalize to 0~100 for readability
                weight_sum = self.w_topic + self.w_emotion + self.w_time + self.w_importance
                normalized = (total / weight_sum) * 100 if weight_sum > 0 else 0

                # Tag-exact / direct title or content hit always passes threshold regardless of age.
                # A bucket tagged "汤唯" or titled/containing the query (or >=2 distinct query terms)
                # must surface even if it is an older bucket with low time_score.
                q_lower_check = query.strip().lower()
                has_tag_exact = any(
                    q_lower_check == t.lower()
                    or q_lower_check in t.lower()
                    or t.lower() in q_lower_check
                    for t in meta.get("tags", [])
                )
                name_l_check = str(meta.get("name", "")).lower()
                content_l_check = str(bucket.get("content", "")[:2000]).lower()
                has_name_exact = len(q_lower_check) >= 2 and q_lower_check in name_l_check
                has_content_exact = len(q_lower_check) >= 2 and q_lower_check in content_l_check
                q_terms_check = extract_search_terms(q_lower_check)
                has_multi_exact = False
                if len(q_terms_check) >= 2:
                    haystack = f"{name_l_check} {' '.join(str(t).lower() for t in meta.get('tags', []))} {content_l_check}"
                    matched_q_terms = sum(1 for term in q_terms_check if term in haystack)
                    has_multi_exact = matched_q_terms >= 2 and (matched_q_terms / len(q_terms_check)) >= 0.5
                has_direct_hit = has_tag_exact or has_name_exact or has_content_exact or has_multi_exact

                # Noise gate: recent high-importance buckets must not clear the 50-point line
                # on near-zero text relevance when there is no direct match.
                min_topic_gate = 0.25
                passes_threshold = (
                    (normalized >= self.fuzzy_threshold and topic_score >= min_topic_gate)
                    or has_direct_hit
                )

                # Threshold check uses raw (pre-penalty) score so resolved buckets
                # 阈值用原始分数判定，确保 resolved 桶在关键词命中时仍可被搜出
                # remain reachable by keyword (penalty applied only to ranking).
                if passes_threshold:
                    if has_direct_hit and normalized < self.fuzzy_threshold:
                        normalized = float(self.fuzzy_threshold)
                    # Resolved buckets get ranking penalty (but still reachable by keyword)
                    # 已解决的桶仅在排序时降权
                    if meta.get("resolved", False):
                        normalized *= 0.3
                    # 被她纠正过的记忆:每否认一次乘 0.1(封顶两次),排到最后面。
                    # 与 resolved 同一处、同一形式的乘法惩罚 —— 刻意不发明新机制。
                    # 注意:阈值判定在上面用的是未惩罚的原始分,所以被否认的桶
                    # **仍能被关键词搜到**(和 resolved 一样),只是不会自信地排在前面。
                    denied_n = int(meta.get("denied", 0) or 0)
                    if denied_n > 0:
                        normalized *= 0.1 ** min(denied_n, 2)
                    bucket["score"] = round(normalized, 2)
                    scored.append(bucket)
            except Exception as e:
                logger.warning(
                    f"Scoring failed for bucket {bucket.get('id', '?')} / "
                    f"桶评分失败: {e}"
                )
                continue

        scored.sort(key=lambda x: x["score"], reverse=True)
        return scored[:limit]

    # ---------------------------------------------------------
    # Topic relevance sub-score — three-tier ranking:
    # Tier 1 (highest): exact/substring match in tags (keywords field) ×6/×2.5
    # Tier 2 (medium):  keyword in content ×content_weight, name ×3
    # Tier 3 (lowest):  fuzzy domain ×1.5
    # (vector/semantic matches are a separate, lower-priority channel in server.py)
    #
    # Short CJK query protection (len≤4): use exact substring matching
    # instead of fuzz.partial_ratio to prevent 2-char names from being split.
    # 短中文关键词保护：≤4字的纯中文查询改用精确子串匹配，避免被模糊算法拆散。
    # ---------------------------------------------------------
    def _calc_topic_score(self, query: str, bucket: dict) -> float:
        """
        Calculate text dimension relevance score (0~1).
        Three-tier: tags-exact > content/name > domain-fuzzy.
        计算文本维度相关性（三级权重）。
        """
        meta = bucket.get("metadata", {})
        q = query.strip()
        q_lower = q.lower()

        # Detect short CJK queries (e.g. 2-3 char person names) that must not be split
        is_short_cjk = len(q) <= 3 and any('\u4e00' <= c <= '\u9fff' for c in q)
        terms = extract_search_terms(q_lower)
        multi_term = len(terms) >= 2

        def _match_piece(piece: str, text_lower: str) -> float:
            if not text_lower:
                return 0.0
            piece_short_cjk = len(piece) <= 4 and any('\u4e00' <= c <= '\u9fff' for c in piece)
            if piece_short_cjk:
                return 100.0 if piece in text_lower else 0.0
            if piece in text_lower:
                return 100.0
            return float(fuzz.partial_ratio(piece, text_lower))

        def _match(text: str) -> float:
            """Return 0~100 relevance. Exact substring for short CJK, term coverage + fuzzy otherwise."""
            if not text:
                return 0.0
            text_l = text.lower()
            if is_short_cjk:
                return 100.0 if q_lower in text_l else 0.0
            if q_lower in text_l:
                return 100.0
            # For 4-char CJK queries with no split terms, stay strict to avoid random 1-char fuzz noise
            if len(q) <= 4 and not multi_term and any('\u4e00' <= c <= '\u9fff' for c in q):
                return 100.0 if q_lower in text_l else 0.0
            if multi_term:
                avg_terms = sum(_match_piece(t, text_l) for t in terms) / len(terms)
                has_cjk = any('\u4e00' <= c <= '\u9fff' for c in q_lower)
                if has_cjk:
                    # Only allow partial_ratio when at least one term matched (prevents absent-query noise
                    # while breaking ties like 「我妈生日」→「妈妈的生日」 vs 「她给我过的生日」).
                    if avg_terms > 0.0:
                        return max(avg_terms, float(fuzz.partial_ratio(q_lower, text_l)))
                    return 0.0
                return max(float(fuzz.partial_ratio(q_lower, text_l)), avg_terms)
            return float(fuzz.partial_ratio(q_lower, text_l))

        # --- Tier 1: tags (keywords field) ---
        tags = meta.get("tags", [])
        tag_exact = 0.0
        tag_fuzzy = 0.0
        tags_lower = [str(tag).lower() for tag in tags]
        for tag_l in tags_lower:
            if q_lower == tag_l or q_lower in tag_l or tag_l in q_lower:
                tag_exact = 100.0
                break
            if not is_short_cjk:
                tag_fuzzy = max(tag_fuzzy, fuzz.partial_ratio(q_lower, tag_l))
        if multi_term and tag_exact < 100.0 and tags_lower:
            matched_terms = sum(
                1 for term in terms
                if any(term == tl or term in tl or tl in term for tl in tags_lower)
            )
            if matched_terms > 0:
                tag_exact = max(tag_exact, 100.0 * matched_terms / len(terms))
        # Combine exact & fuzzy into one tag channel so exact hits aren't diluted by unreachable fuzzy weight
        tag_score = max(tag_exact, tag_fuzzy * 0.65)

        # --- Tier 2: name (structural) + content body ---
        name_score = _match(meta.get("name", ""))
        content_score = _match(bucket.get("content", "")[:2000])

        # --- Tier 3: domain fuzzy ---
        domain_score = max(
            (_match(d) for d in meta.get("domain", [])),
            default=0.0,
        )

        W_TAG     = 5.0
        W_NAME    = 3.5
        W_CONTENT = self.content_weight   # default 2.0
        W_DOMAIN  = 1.0

        final = (
            tag_score * W_TAG
            + name_score * W_NAME
            + content_score * W_CONTENT
            + domain_score * W_DOMAIN
        )
        max_possible = (W_TAG + W_NAME + W_CONTENT + W_DOMAIN) * 100.0
        base = final / max_possible

        # Exact-match floor: if query literally appears in title/content or >=2 terms hit content,
        # don't let missing tags/domain crush topic_score below relevance.
        floor = 0.0
        name_l = str(meta.get("name", "")).lower()
        body_l = str(bucket.get("content", "")[:2000]).lower()
        if len(q_lower) >= 2:
            if q_lower in name_l:
                floor = max(floor, 0.72)
            elif q_lower in body_l:
                floor = max(floor, 0.52)
        if multi_term:
            haystack = f"{name_l} {' '.join(tags_lower)} {body_l}"
            matched_cnt = sum(1 for term in terms if term in haystack)
            if matched_cnt >= 2:
                cov = matched_cnt / len(terms)
                if cov >= 0.5:
                    floor = max(floor, 0.45 + 0.30 * cov)
        return max(base, floor)

    # ---------------------------------------------------------
    # Emotion resonance sub-score:
    # Based on Russell circumplex Euclidean distance
    # 情感共鸣子分：基于环形情感模型的欧氏距离
    # No emotion in query → neutral 0.5 (doesn't affect ranking)
    # ---------------------------------------------------------
    def _calc_emotion_score(
        self, q_valence: float, q_arousal: float, meta: dict
    ) -> float:
        """
        Calculate emotion resonance score (0~1, closer = higher).
        计算情感共鸣度（0~1，越近越高）。
        """
        if q_valence is None or q_arousal is None:
            return 0.5  # No emotion coordinates → neutral / 无情感坐标时给中性分

        try:
            b_valence = float(meta.get("valence", 0.5))
            b_arousal = float(meta.get("arousal", 0.3))
        except (ValueError, TypeError):
            return 0.5

        # Euclidean distance, max sqrt(2) ≈ 1.414
        dist = math.sqrt((q_valence - b_valence) ** 2 + (q_arousal - b_arousal) ** 2)
        return max(0.0, 1.0 - dist / 1.414)

    # ---------------------------------------------------------
    # Time proximity sub-score:
    # More recent activation → higher score
    # 时间亲近子分：距上次激活越近分越高
    # ---------------------------------------------------------
    def _calc_time_score(self, meta: dict) -> float:
        """
        Calculate time proximity score (0~1, more recent = higher).
        计算时间亲近度。
        """
        last_active_str = meta.get("last_active", meta.get("created", ""))
        try:
            last_active = datetime.fromisoformat(str(last_active_str))
            days = max(0.0, (datetime.now() - last_active).total_seconds() / 86400)
        except (ValueError, TypeError):
            days = 30
        return math.exp(-0.02 * days)

    # ---------------------------------------------------------
    # List all buckets
    # 列出所有桶
    # ---------------------------------------------------------
    async def list_all(self, include_archive: bool = False) -> list[dict]:
        """
        Recursively walk directories (including domain subdirs), list all buckets.
        递归遍历目录（含域子目录），列出所有记忆桶。
        """
        buckets = []

        dirs = [self.permanent_dir, self.dynamic_dir, self.feel_dir]
        if include_archive:
            dirs.append(self.archive_dir)

        seen_paths: set[str] | None = set() if include_archive else None

        for dir_path in dirs:
            if not os.path.exists(dir_path):
                continue
            for root, _, files in os.walk(dir_path):
                for filename in files:
                    if not filename.endswith(".md"):
                        continue
                    file_path = os.path.join(root, filename)
                    if seen_paths is not None:
                        seen_paths.add(file_path)
                    bucket = self._load_bucket(file_path)
                    if bucket:
                        buckets.append(bucket)

        if seen_paths is not None and self._bucket_cache:
            for stale_path in list(self._bucket_cache.keys()):
                if stale_path not in seen_paths:
                    self._bucket_cache.pop(stale_path, None)

        return buckets

    # ---------------------------------------------------------
    # Statistics (counts per category + total size)
    # 统计信息（各分类桶数量 + 总体积）
    # ---------------------------------------------------------
    async def get_stats(self) -> dict:
        """
        Return memory bucket statistics (including domain subdirs).
        返回记忆桶的统计数据。
        """
        stats = {
            "permanent_count": 0,
            "dynamic_count": 0,
            "archive_count": 0,
            "feel_count": 0,
            "total_size_kb": 0.0,
            "domains": {},
        }

        for subdir, key in [
            (self.permanent_dir, "permanent_count"),
            (self.dynamic_dir, "dynamic_count"),
            (self.archive_dir, "archive_count"),
            (self.feel_dir, "feel_count"),
        ]:
            if not os.path.exists(subdir):
                continue
            for root, _, files in os.walk(subdir):
                for f in files:
                    if f.endswith(".md"):
                        stats[key] += 1
                        fpath = os.path.join(root, f)
                        try:
                            stats["total_size_kb"] += os.path.getsize(fpath) / 1024
                        except OSError:
                            pass
                        # Per-domain counts / 每个域的桶数量
                        domain_name = os.path.basename(root)
                        if domain_name != os.path.basename(subdir):
                            stats["domains"][domain_name] = stats["domains"].get(domain_name, 0) + 1

        return stats

    # ---------------------------------------------------------
    # Archive bucket (move from permanent/dynamic into archive)
    # 归档桶（从 permanent/dynamic 移入 archive）
    # Called by decay engine to simulate "forgetting"
    # 由衰减引擎调用，模拟"遗忘"
    # ---------------------------------------------------------
    async def archive(self, bucket_id: str) -> bool:
        """
        Move a bucket into the archive directory (preserving domain subdirs).
        将指定桶移入归档目录（保留域子目录结构）。
        """
        file_path = self._find_bucket_file(bucket_id)
        if not file_path:
            return False

        try:
            # Read once, get domain info and update type / 一次性读取
            post = frontmatter.load(file_path)
            domain = post.get("domain", ["未分类"])
            primary_domain = sanitize_name(domain[0]) if domain else "未分类"
            archive_subdir = os.path.join(self.archive_dir, primary_domain)
            os.makedirs(archive_subdir, exist_ok=True)

            dest = safe_path(archive_subdir, os.path.basename(file_path))

            # Update type marker then move file / 更新类型标记后移动文件
            post["type"] = "archived"
            with open(file_path, "w", encoding="utf-8") as f:
                f.write(frontmatter.dumps(post))

            # Use shutil.move for cross-filesystem safety
            # 使用 shutil.move 保证跨文件系统安全
            shutil.move(file_path, str(dest))
        except Exception as e:
            logger.error(
                f"Failed to archive bucket / 归档桶失败: {bucket_id}: {e}"
            )
            return False

        logger.info(f"Archived bucket / 归档记忆桶: {bucket_id} → archive/{primary_domain}/")
        return True

    # ---------------------------------------------------------
    # Internal: find bucket file across all three directories
    # 内部：在三个目录中查找桶文件
    # ---------------------------------------------------------
    def _find_bucket_file(self, bucket_id: str) -> Optional[str]:
        """
        Recursively search permanent/dynamic/archive for a bucket file
        matching the given ID.
        在 permanent/dynamic/archive 中递归查找指定 ID 的桶文件。
        """
        if not bucket_id:
            return None
        for dir_path in [self.permanent_dir, self.dynamic_dir, self.archive_dir, self.feel_dir]:
            if not os.path.exists(dir_path):
                continue
            for root, _, files in os.walk(dir_path):
                for fname in files:
                    if not fname.endswith(".md"):
                        continue
                    # Match by exact ID segment in filename
                    # 通过文件名中的 ID 片段精确匹配
                    name_part = fname[:-3]  # remove .md
                    if name_part == bucket_id or name_part.endswith(f"_{bucket_id}"):
                        return os.path.join(root, fname)
        return None

    # ---------------------------------------------------------
    # Internal: load bucket data from .md file
    # 内部：从 .md 文件加载桶数据
    # ---------------------------------------------------------
    @staticmethod
    def _clone_bucket(bucket: dict) -> dict:
        return {
            "id": bucket["id"],
            "metadata": copy.deepcopy(bucket["metadata"]),
            "content": bucket["content"],
            "path": bucket["path"],
        }

    def _load_bucket(self, file_path: str) -> Optional[dict]:
        """
        Parse a Markdown file and return structured bucket data.
        Uses an (mtime_ns, size)-validated in-memory cache to avoid redundant
        YAML frontmatter parsing on unchanged files, returning an isolated copy.
        解析 Markdown 文件，返回桶的结构化数据。
        """
        try:
            st = os.stat(file_path)
            sig = (st.st_mtime_ns, st.st_size)
            cached = self._bucket_cache.get(file_path)
            if cached is not None and cached[0] == sig[0] and cached[1] == sig[1]:
                return self._clone_bucket(cached[2])

            post = frontmatter.load(file_path)
            bucket = {
                "id": post.get("id", Path(file_path).stem),
                "metadata": dict(post.metadata),
                "content": post.content,
                "path": file_path,
            }
            self._bucket_cache[file_path] = (sig[0], sig[1], bucket)
            return self._clone_bucket(bucket)
        except Exception as e:
            self._bucket_cache.pop(file_path, None)
            logger.warning(
                f"Failed to load bucket file / 加载桶文件失败: {file_path}: {e}"
            )
            return None

# ============================================================
# Test: breath 向量通道的放行线(2026-09-30,OMBRE_VECTOR_MIN_SIM,默认 0.70)
#
# 真实库实测:0.5 时任何查询都有 430+ 个桶过线,库里真没有的事也拿满 5 条「语义关联」。
# 这里盯两件:① 0.65 这种「看着沾边」的不许进;② 0.75 这种真相关的照样进;
# ③ 两条都不够格时,breath 要能说出「未找到相关记忆」。
# ============================================================

import os
import sys
import tempfile
from unittest.mock import AsyncMock

import pytest


@pytest.fixture(scope="module")
def server_mod():
    bd = tempfile.mkdtemp()
    for sub in ("permanent", "dynamic", "archive", "feel"):
        os.makedirs(os.path.join(bd, sub), exist_ok=True)
    os.environ["OMBRE_BUCKETS_DIR"] = bd
    os.environ.setdefault("OMBRE_SEAL_WORD", "test-seal")
    os.environ["OMBRE_HOOK_SKIP"] = "1"
    os.environ.pop("OMBRE_VECTOR_MIN_SIM", None)
    sys.modules.pop("server", None)
    import server  # noqa: WPS433
    return server


@pytest.mark.asyncio
async def test_default_threshold_is_070(server_mod):
    assert server_mod.VECTOR_MIN_SIM == pytest.approx(0.70)


@pytest.mark.asyncio
async def test_vector_channel_uses_threshold(server_mod, monkeypatch):
    s = server_mod
    near = await s.bucket_mgr.create(content="她分享了一张截图。", tags=["截图"], importance=5,
                                     domain=["日常"], valence=0.5, arousal=0.3, name="截图那天")
    real = await s.bucket_mgr.create(content="她鼻炎犯了,换了一种药。", tags=["鼻炎"], importance=5,
                                     domain=["健康"], valence=0.5, arousal=0.3, name="鼻炎换药")
    monkeypatch.setattr(s.embedding_engine, "search_similar", AsyncMock(return_value=[(real, 0.75), (near, 0.65)]))
    monkeypatch.setattr(s.dehydrator, "dehydrate", AsyncMock(side_effect=lambda c, m=None: c))
    monkeypatch.setattr(s.random, "random", lambda: 0.99)   # 关掉「忽然想起来」的随机浮现,只看向量通道
    out = await s._breath_impl(query="过敏一直打喷嚏")
    assert real in out, out
    assert near not in out, "0.65 不该以「语义关联」递进去"

    monkeypatch.setattr(s.embedding_engine, "search_similar", AsyncMock(return_value=[(near, 0.66), (real, 0.60)]))
    out = await s._breath_impl(query="她养的狗")
    assert "未找到相关记忆" in out, out


@pytest.mark.asyncio
async def test_breath_calls_embedding_once_and_fuses_ranking(server_mod, monkeypatch):
    """2026-12-25: breath 只调一次向量接口;高分语义结果排进前 5,且过滤 archive/feel 桶。"""
    s = server_mod
    # 造 5 条靠字面勉强命中的普通桶(不带高语义分)
    fuzzy_ids = []
    for i in range(5):
        bid = await s.bucket_mgr.create(
            content=f"平时聊天的普通记事编号{i}。",
            tags=["普通记事"],
            importance=3,
            domain=["日常"],
            valence=0.5,
            arousal=0.3,
            name=f"普通记事{i}",
        )
        fuzzy_ids.append(bid)
    # 造 1 条高分语义命中(字面完全不同)
    sem_id = await s.bucket_mgr.create(
        content="她上次在公司加班到半夜崩溃大哭。",
        tags=["加班", "崩溃"],
        importance=7,
        domain=["工作"],
        valence=0.2,
        arousal=0.7,
        name="公司加班崩溃",
    )
    # 造 1 条 feel 桶 + 1 条 archive 桶,两者哪怕向量分很高也不许混进普通 breath 检索
    feel_id = await s.bucket_mgr.create(
        content="我当时很心疼她。",
        tags=["心疼"],
        importance=6,
        domain=["情感"],
        valence=0.3,
        arousal=0.4,
        bucket_type="feel",
        name="feel_加班",
    )
    arch_id = await s.bucket_mgr.create(
        content="很久以前已经遗忘归档的旧记录。",
        tags=["旧事"],
        importance=4,
        domain=["日常"],
        valence=0.5,
        arousal=0.3,
        name="已归档旧记录",
    )
    await s.bucket_mgr.archive(arch_id)

    mock_sim = AsyncMock(return_value=[(arch_id, 0.95), (feel_id, 0.92), (sem_id, 0.85)])
    monkeypatch.setattr(s.embedding_engine, "enabled", True)
    monkeypatch.setattr(s.embedding_engine, "search_similar", mock_sim)
    monkeypatch.setattr(s.dehydrator, "dehydrate", AsyncMock(side_effect=lambda c, m=None: c))
    monkeypatch.setattr(s.random, "random", lambda: 0.99)

    out = await s._breath_impl(query="普通记事", max_results=5)
    assert mock_sim.await_count == 1, f"应当只调一次 search_similar,实际 {mock_sim.await_count} 次"
    assert sem_id in out, "高分语义结果(0.85)应融合排进前 5,不应被塞队尾切掉"
    assert feel_id not in out, "feel 桶不应混进普通向量检索"
    assert arch_id not in out, "已归档桶不应混进普通向量检索"


@pytest.mark.asyncio
async def test_marginal_vector_does_not_outrank_exact_keyword_and_old_long_query(server_mod, monkeypatch):
    """2026-12-29: 刚过 0.70 线的弱语义(0.71)不得压过精准关键词;老记忆正文/中文长句能搜到。"""
    import frontmatter as fm
    from datetime import datetime, timedelta

    s = server_mod
    exact_id = await s.bucket_mgr.create(
        content="她去眼科医院做了详细检查，医生说眼睛有干眼症需要滴眼药水。",
        tags=["干眼症", "眼药水"],
        importance=6,
        domain=["健康"],
        valence=0.5,
        arousal=0.3,
        name="干眼症复查",
    )
    # 回拨为 90 天前的老记忆
    fpath = s.bucket_mgr._find_bucket_file(exact_id)
    post = fm.load(fpath)
    old_ts = (datetime.now() - timedelta(days=90)).isoformat()
    post["created"] = old_ts
    post["last_active"] = old_ts
    with open(fpath, "w", encoding="utf-8") as f:
        f.write(fm.dumps(post))

    marginal_id = await s.bucket_mgr.create(
        content="那天聊起买护眼台灯的事情。",
        tags=["台灯"],
        importance=6,
        domain=["生活"],
        valence=0.5,
        arousal=0.3,
        name="护眼台灯",
    )

    monkeypatch.setattr(s.embedding_engine, "enabled", True)
    monkeypatch.setattr(s.embedding_engine, "search_similar", AsyncMock(return_value=[(marginal_id, 0.71)]))
    monkeypatch.setattr(s.dehydrator, "dehydrate", AsyncMock(side_effect=lambda c, m=None: c))
    monkeypatch.setattr(s.random, "random", lambda: 0.99)

    out = await s._breath_impl(query="干眼症", max_results=2)
    assert exact_id in out
    if marginal_id in out:
        assert out.index(exact_id) < out.index(marginal_id), "精准关键词命中应排在 0.71 弱语义之前"

    # 中文无空格长句也能命中 90 天前的老记忆(无对应标签)
    monkeypatch.setattr(s.embedding_engine, "search_similar", AsyncMock(return_value=[]))
    out_long = await s._breath_impl(query="她上次去医院检查眼睛", max_results=5)
    assert exact_id in out_long, out_long


@pytest.mark.asyncio
async def test_embedding_cache_invalidates_on_write_and_delete(tmp_path):
    """2026-12-29: EmbeddingEngine 内存矩阵缓存在写入/更新/删除后立即失效。"""
    from embedding_engine import EmbeddingEngine

    ee = EmbeddingEngine({
        "buckets_dir": str(tmp_path),
        "embedding": {"enabled": True, "api_key": "test-key", "model": "test-model"},
    })
    ee._store_embedding("b1", [1.0, 0.0, 0.0])
    ee._store_embedding("b2", [0.0, 1.0, 0.0])
    ee._generate_embedding = AsyncMock(return_value=[1.0, 0.0, 0.0])

    r1 = await ee.search_similar("hello", top_k=2, timeout=0.5)
    assert r1 and r1[0][0] == "b1"
    assert ee._vec_cache is not None

    ee._store_embedding("b1", [0.0, 0.0, 1.0])
    assert ee._vec_cache is None
    ee._store_embedding("b3", [0.99, 0.1, 0.0])
    r2 = await ee.search_similar("hello", top_k=2)
    assert r2 and r2[0][0] == "b3"

    ee.delete_embedding("b3")
    assert ee._vec_cache is None
    r3 = await ee.search_similar("hello", top_k=2)
    assert all(bid != "b3" for bid, _ in r3)
    await ee.aclose()


@pytest.mark.asyncio
async def test_embedding_reuses_http_client_and_jieba_filters_stop_chars(tmp_path, monkeypatch):
    """2026-12-29: Google 原生向量模式复用同一事件循环的长连接;jieba 分词过滤纯虚词片段。"""
    import types
    import bucket_manager as bm_mod
    from embedding_engine import EmbeddingEngine

    ee = EmbeddingEngine({
        "buckets_dir": str(tmp_path),
        "embedding": {"enabled": True, "api_key": "test-key", "model": "gemini-embedding-001"},
    })
    c1 = ee._get_http_client()
    c2 = ee._get_http_client()
    assert c1 is c2 and not c1.is_closed
    await ee.aclose()
    c3 = ee._get_http_client()
    assert c3 is not c1 and not c3.is_closed
    await ee.aclose()

    fake_jieba = types.SimpleNamespace(
        lcut_for_search=lambda s: ["牙疼", "去看", "看了", "给我", "牙医"]
    )
    monkeypatch.setattr(bm_mod, "_jieba", fake_jieba)
    terms = bm_mod.extract_search_terms("牙疼去看牙医")
    assert "牙疼" in terms and "牙医" in terms
    assert "去看" not in terms and "看了" not in terms and "给我" not in terms

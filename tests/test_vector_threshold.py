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

"""M5 触发器：四钩子触发条件、总闸计数、H0 豁免、探针命中（全离线）。"""

from __future__ import annotations

import asyncio

import pytest

from graphkb.triggers import (
    AUTONOMOUS_LIMIT,
    EntityProbe,
    SessionGate,
    TriggerEngine,
    TriggerLog,
    short_anchor,
    summarize,
)

NAMES = ["张三", "北京", "字节跳动"]


class _Search:
    """假 search：记录每次调用，可设成空结果 / 炸掉 / 带预算。"""

    def __init__(self, answer_context="[anchor] 张三（person）：工程师", boom=False):
        self.answer_context = answer_context
        self.boom = boom
        self.calls: list[tuple[dict, dict | None]] = []

    async def __call__(self, context, budget=None):
        self.calls.append((context, budget))
        if self.boom:
            raise RuntimeError("检索炸了")
        return {
            "answer_context": self.answer_context,
            "degraded": False,
            "reason": None,
            "trace": {"budget_used": {"context_used": 12, "context_spilled": 1}},
        }


def _engine(search=None, names=None, gate=None, budget=None):
    search = search or _Search()
    engine = TriggerEngine(
        search=search,
        probe=EntityProbe(NAMES if names is None else names),
        gate=gate,
        budget=budget,
    )
    return engine, search


# ---------------------------------------------------------------- 探针


def test_probe_prefers_longest_name_at_same_position():
    """图里同时有「张三」和「张三丰」时，不能把张三丰切成张三。"""
    probe = EntityProbe(["张三", "张三丰", "北京"])
    assert probe.match("张三丰在北京") == ["张三丰", "北京"]


def test_probe_skips_overlap_and_dedupes():
    probe = EntityProbe(NAMES)
    assert probe.match("张三在北京，张三又去了北京") == ["张三", "北京"]


def test_probe_no_match_returns_empty():
    probe = EntityProbe(NAMES)
    assert probe.match("今天天气不错") == []
    assert probe.match("") == []


def test_probe_respects_limit():
    probe = EntityProbe(NAMES)
    assert probe.match("张三在北京的字节跳动", limit=1) == ["张三"]


def test_probe_scan_window_cuts_tail():
    """H3 只扫前 N 字：尾部往往是离题闲聊，扫它只会制造误触发。"""
    probe = EntityProbe(NAMES, scan_chars=5)
    assert probe.match("今天天气不错张三在北京") == []


def test_probe_refresh_loads_names_from_graph():
    class _Graph:
        async def get_all_nodes(self):
            return [{"entity_id": "张三"}, {"id": "北京"}, {"entity_id": ""}, {"nope": 1}]

    class _Rag:
        chunk_entity_relation_graph = _Graph()

    probe = EntityProbe()
    assert asyncio.run(probe.refresh(_Rag())) == 2
    assert probe.match("张三在北京") == ["张三", "北京"]


# ---------------------------------------------------------------- 总闸


def test_gate_allows_k_then_blocks():
    gate = SessionGate(2)
    assert gate.take() is True
    assert gate.take() is True
    assert gate.take() is False
    assert gate.left == 0


def test_gate_rejects_negative_limit():
    with pytest.raises(ValueError, match="总闸"):
        SessionGate(-1)


def test_gate_exhaustion_blocks_automatic_hooks():
    gate = SessionGate(1)
    engine, search = _engine(gate=gate)
    first = asyncio.run(engine.on_plan("帮张三整理周报"))
    second = asyncio.run(engine.on_plan("帮张三再整理一次"))
    assert first.event.queried is True
    assert second.event.queried is False
    assert second.event.skipped == "gate_exhausted"
    assert len(search.calls) == 1, "被总闸拦下时不该真去查"


def test_h0_is_exempt_from_gate():
    """H0 是逃生口：用户点名必须响应，总闸不能把人的话憋回去。"""
    gate = SessionGate(0)
    engine, search = _engine(gate=gate)
    out = asyncio.run(engine.on_named("张三在哪工作"))
    assert out.event.queried is True
    assert out.event.exempt is True
    assert gate.used == 0
    assert len(search.calls) == 1


def test_reset_reopens_gate_and_clears_events():
    gate = SessionGate(1)
    engine, _ = _engine(gate=gate)
    asyncio.run(engine.on_plan("张三的周报"))
    engine.reset()
    assert engine.trace() == []
    assert gate.left == 1


# ---------------------------------------------------------------- 四钩子


def test_h1_fires_with_entity_anchor():
    engine, search = _engine()
    out = asyncio.run(engine.on_plan("帮张三整理周报，顺便看看北京那边的情况"))
    assert out.event.queried is True
    assert out.event.entities == ["张三", "北京"]
    assert out.event.anchor == "张三 北京"
    context, _ = search.calls[0]
    assert context["query"] == "张三 北京"
    assert context["task"] == "帮张三整理周报，顺便看看北京那边的情况"
    assert out.event.gate_left == AUTONOMOUS_LIMIT - 1


def test_h1_without_entity_skips_and_spends_no_gate():
    """H1 探不到实体就不查：否则 query==task → texts_equal 退化 → 白花一次 LLM 生成答案。"""
    gate = SessionGate(5)
    engine, search = _engine(gate=gate)
    task = "把上周的会议记录整理成一份周报。语气要正式。"
    out = asyncio.run(engine.on_plan(task))
    assert out.event.queried is False
    assert out.event.skipped == "no_entity"
    assert out.event.entities == []
    assert out.event.anchor == "把上周的会议记录整理成一份周报。", "事件里要留下它看的是什么"
    assert gate.used == 0, "没查就不该扣格"
    assert search.calls == []


def test_h2_without_entity_also_skips():
    engine, search = _engine()
    out = asyncio.run(engine.on_stuck("Connection reset by peer"))
    assert out.event.skipped == "no_entity"
    assert search.calls == []


def test_h0_still_queries_without_entity():
    """H0 是逃生口：人点名了就得查，哪怕文本里没有图上的实体名。"""
    engine, search = _engine()
    out = asyncio.run(engine.on_named("上个月那件事怎么样了"))
    assert out.event.queried is True
    assert out.event.exempt is True
    assert search.calls[0][0]["query"] == "上个月那件事怎么样了"


def test_h2_anchor_uses_error_entities():
    engine, search = _engine()
    out = asyncio.run(
        engine.on_stuck("KeyError: 张三 的字段缺失", "刚才在读写字节跳动那条记录")
    )
    assert out.event.entities == ["张三", "字节跳动"]
    context, _ = search.calls[0]
    assert context["query"] == "张三 字节跳动"
    assert "KeyError" in context["task"]


def test_h3_skips_when_no_entity_and_spends_no_gate():
    """H3 的定义就是「字面似曾相识」：没命中就不该花预算去赌向量相似度。"""
    gate = SessionGate(5)
    engine, search = _engine(gate=gate)
    out = asyncio.run(engine.on_context("今天天气不错，适合出去走走"))
    assert out.event.skipped == "no_entity"
    assert out.event.queried is False
    assert gate.used == 0
    assert search.calls == []


def test_h3_queries_when_entity_hit():
    engine, search = _engine()
    out = asyncio.run(engine.on_context("刚才那张表里张三的入职日期对不上"))
    assert out.event.queried is True
    assert out.event.entities == ["张三"]
    assert search.calls[0][0]["query"] == "张三"


def test_events_record_hit_budget_and_gate():
    engine, _ = _engine()
    out = asyncio.run(engine.on_plan("张三的周报"))
    event = out.event.as_dict()
    assert event["hook"] == "H1"
    assert event["hook_name"] == "起手查"
    assert event["hit"] is True
    assert event["context_tokens"] == 12
    assert event["spill"] == 1
    assert event["degraded"] is False
    assert engine.trace()[-1] == event


def test_empty_result_is_recorded_as_no_hit():
    engine, _ = _engine(search=_Search(answer_context=""))
    out = asyncio.run(engine.on_plan("张三的周报"))
    assert out.event.hit is False
    assert out.result is not None


def test_search_error_does_not_break_the_task():
    """记忆查挂了不该带崩正在干的活：记一笔、当作没捞到。"""
    engine, _ = _engine(search=_Search(boom=True))
    out = asyncio.run(engine.on_plan("张三的周报"))
    assert out.result is None
    assert out.event.hit is False
    assert str(out.event.reason).startswith("search_error")
    assert engine.trace()[-1]["queried"] is True


def test_budget_is_passed_through():
    engine, search = _engine(budget={"max_context_tokens": 100})
    asyncio.run(engine.on_plan("张三的周报"))
    assert search.calls[0][1] == {"max_context_tokens": 100}


# ---------------------------------------------------------------- 锚文本


def test_short_anchor_takes_first_sentence():
    assert short_anchor("第一句在这里。第二句不该进锚。") == "第一句在这里。"


def test_short_anchor_truncates_long_text():
    text = "啊" * 200
    assert len(short_anchor(text)) == 80


def test_config_reads_trigger_gate_from_env(monkeypatch):
    from graphkb.config import load_config

    monkeypatch.setenv("GKB_TRIGGER_K", "9")
    assert load_config().triggers.autonomous_limit == 9


# ---------------------------------------------------------------- S11 决策日志


def _logged_engine(tmp_path, search=None, gate=None, shadow=False):
    path = tmp_path / "sub" / "trigger_log.jsonl"  # 父目录故意不给：日志要自己建
    engine = TriggerEngine(
        search=search or _Search(),
        probe=EntityProbe(NAMES),
        gate=gate,
        shadow=shadow,
        log=TriggerLog(path),
        session="s1",
    )
    return engine, path


def test_every_fire_is_logged_including_the_skipped(tmp_path):
    """探不到实体也要落一条——「为什么没想起」必须和「为什么想起」一样看得见。"""
    engine, path = _logged_engine(tmp_path)
    asyncio.run(engine.on_context("今天天气不错"))
    asyncio.run(engine.on_plan("帮张三整理周报"))

    rows = TriggerLog.read(path)
    assert len(rows) == 2
    assert rows[0]["hook"] == "H3" and rows[0]["skipped"] == "no_entity"
    assert rows[1]["hook"] == "H1" and rows[1]["queried"] is True
    assert all(row["ts"] and row["session"] == "s1" for row in rows)


def test_shadow_records_but_does_not_hand_out_context(tmp_path):
    """影子模式的核心：照算、照记，但调用方拿不到可注入内容。"""
    engine, path = _logged_engine(tmp_path, shadow=True)
    out = asyncio.run(engine.on_context("张三在北京"))

    assert out.result is None, "影子模式不得把上下文交出去"
    assert out.event.queried is True
    assert out.event.hit is True, "但“本来会命中”必须记下来"
    assert out.event.context_tokens == 12
    assert out.event.shadow is True

    row = TriggerLog.read(path)[0]
    assert row["shadow"] is True and row["hit"] is True


def test_log_is_append_only(tmp_path):
    engine, path = _logged_engine(tmp_path)
    asyncio.run(engine.on_plan("张三的周报"))
    first = path.read_text(encoding="utf-8")
    asyncio.run(engine.on_plan("北京的周报"))
    second = path.read_text(encoding="utf-8")

    assert second.startswith(first), "第二次触发不能把第一次的行冲掉"
    assert len(TriggerLog.read(path)) == 2


def test_search_error_is_logged_and_swallowed(tmp_path):
    engine, path = _logged_engine(tmp_path, search=_Search(boom=True))
    out = asyncio.run(engine.on_plan("张三的周报"))

    assert out.result is None
    assert out.event.hit is False
    rows = TriggerLog.read(path)
    assert len(rows) == 1
    assert str(rows[0]["reason"]).startswith("search_error")
    assert rows[0]["queried"] is True


def test_unwritable_log_does_not_break_the_trigger(tmp_path):
    """日志不值得一次崩溃：写盘失败只记一笔 warning，触发照常完成。"""
    blocker = tmp_path / "blocked"
    blocker.write_text("x", encoding="utf-8")  # 同名的普通文件 → 建不了目录
    log = TriggerLog(blocker / "trigger_log.jsonl")
    engine = TriggerEngine(
        search=_Search(), probe=EntityProbe(NAMES), log=log, session="s1"
    )

    out = asyncio.run(engine.on_plan("张三的周报"))

    assert out.event.hit is True, "写盘失败不影响查询本身"
    assert log.failures == 1
    assert len(engine.events) == 1, "内存事件仍要留下，否则连现场都没了"


def test_read_skips_broken_lines(tmp_path):
    path = tmp_path / "log.jsonl"
    path.write_text(
        '{"hook": "H1", "queried": true}\n半行截断{\n\n[1,2]\n{"hook": "H3"}\n',
        encoding="utf-8",
    )
    rows = TriggerLog.read(path)
    assert [r["hook"] for r in rows] == ["H1", "H3"], "非 JSON / 非对象行跳过，其余照读"


def test_reset_rotates_session(tmp_path):
    engine, _ = _logged_engine(tmp_path)
    first = engine.session
    engine.reset()
    assert engine.session != first
    engine.reset(new_session=False)
    assert engine.session == engine.session


def test_shadow_still_spends_the_gate(tmp_path):
    """影子不是免费：它真发起查询，所以扣格。"""
    engine, _ = _logged_engine(tmp_path, gate=SessionGate(2), shadow=True)
    for text in ("张三", "北京", "字节跳动"):
        out = asyncio.run(engine.on_context(text))
    assert out.event.skipped == "gate_exhausted"
    assert engine.gate.used == 2


def test_summarize_is_pure_and_counts_by_hook():
    records = [
        {"hook": "H3", "queried": True, "hit": True, "context_tokens": 100, "session": "a"},
        {"hook": "H3", "queried": True, "hit": False, "context_tokens": 200, "session": "a"},
        {"hook": "H3", "queried": False, "skipped": "no_entity", "session": "a"},
        {"hook": "H3", "queried": False, "skipped": "gate_exhausted", "session": "b"},
        {"hook": "H1", "queried": True, "hit": True, "shadow": True, "session": "b"},
        {"hook": "H1", "queried": True, "reason": "search_error:ConnectError", "hit": False},
    ]
    out = summarize(records)
    assert out == summarize(list(records)), "纯函数：同输入必得同输出"
    assert out["total"] == 6 and out["sessions"] == 2

    h3 = out["by_hook"]["H3"]
    assert (h3["fires"], h3["queried"], h3["hit"]) == (4, 2, 1)
    assert h3["hit_rate"] == 0.5, "分母是真发起查询的次数，不是触发次数"
    assert h3["skipped"] == {"no_entity": 1, "gate_exhausted": 1}
    assert h3["context_tokens_avg"] == 150.0

    h1 = out["by_hook"]["H1"]
    assert (h1["shadowed"], h1["would_inject"], h1["errors"]) == (1, 1, 1)


def test_summarize_reports_null_instead_of_zero_when_never_queried():
    out = summarize([{"hook": "H3", "queried": False, "skipped": "no_entity"}])
    assert out["by_hook"]["H3"]["hit_rate"] is None, (
        "0 会被读成「查了但全没中」，得用 null"
    )


def test_log_off_writes_nothing(tmp_path):
    log = TriggerLog(None)
    engine = TriggerEngine(search=_Search(), probe=EntityProbe(NAMES), log=log)
    asyncio.run(engine.on_plan("张三的周报"))

    assert log.enabled is False
    assert log.append(engine.events[0]) is False
    assert list(tmp_path.iterdir()) == []


def test_config_reads_shadow_and_log_path(monkeypatch, tmp_path):
    from graphkb.config import load_config

    monkeypatch.setenv("GKB_TRIGGER_SHADOW", "true")
    monkeypatch.setenv("GKB_TRIGGER_LOG", str(tmp_path / "t.jsonl"))
    cfg = load_config()
    assert cfg.triggers.shadow is True
    assert cfg.triggers.log_path.endswith("t.jsonl")

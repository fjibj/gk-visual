"""S12 写入治理单元测试：四类边界 + 六条判定（全离线，零 LLM）。

两层：
  · `write_policy` 纯函数与账本——不碰图，判据可逐条复算；
  · `MemoryTools.ingest` 接线——用假图确认「跳过的真的没写」「取代的真的出了图」。
"""

from __future__ import annotations

import asyncio
import json
import tempfile
from pathlib import Path
from types import SimpleNamespace

import pytest

from graphkb.config import Config
from graphkb.memory_api import MemoryTools
from graphkb.write_policy import (
    PERSONAL_SCOPE,
    Ledger,
    WriteRequest,
    judge,
    ledger_file,
    normalize_text,
    resolve_class,
    signature,
)


# ---------------------------------------------------------------- 假图（够写够删就够）


class _FakeRag:
    def __init__(self):
        self.docs: dict = {}
        self.calls: list = []
        self.chunk_entity_relation_graph = SimpleNamespace(
            get_all_nodes=self._nodes, get_all_edges=self._edges
        )
        self.doc_status = SimpleNamespace(get_by_id=self._doc_by_id, get_docs_by_statuses=self._docs)

    async def _nodes(self):
        return [{"entity_id": n, "source_id": "c1"} for n in self.docs]

    async def _edges(self):
        return []

    async def _docs(self, statuses, strict=False):
        return self.docs

    async def _doc_by_id(self, doc_id):
        row = self.docs.get(doc_id)
        return None if row is None else dict(getattr(row, "__dict__", row))

    async def ainsert(self, text, ids=None, file_paths=None):
        self.calls.append(("insert", ids[0]))
        self.docs[ids[0]] = SimpleNamespace(
            file_path=file_paths[0],
            content_length=len(text),
            chunks_list=["c1"],
            status="processed",
            error_msg=None,
        )

    async def adelete_by_doc_id(self, doc_id):
        self.calls.append(("delete", doc_id))
        self.docs.pop(doc_id, None)
        return SimpleNamespace(status="success")


def _tools(work: str | None = None, workspace: str = "", mode: str = "enforce"):
    rag = _FakeRag()
    cfg = Config(working_dir=work or tempfile.mkdtemp(prefix="gkb-ledger-"), workspace=workspace)
    cfg.write_policy.mode = mode
    return MemoryTools(cfg, rag), rag, Ledger(ledger_file(cfg))


def _req(**kwargs) -> WriteRequest:
    base = dict(content="张三在字节跳动工作", title="张三的履历", source="note")
    base.update(kwargs)
    return WriteRequest(**base)


# ---------------------------------------------------------------- 归一与签名


def test_normalize_collapses_whitespace_and_cjk_spacing():
    assert normalize_text("  张三 在字节跳动。 ") == "张三在字节跳动"
    assert normalize_text("张三\n\t在字节跳动") == "张三在字节跳动"


def test_normalize_keeps_english_word_boundaries():
    """英文不能把词间空格删掉，否则 New York 与 NewYork 会撞成一个签名。"""
    assert normalize_text("New  York") == "New York"
    assert signature("New York") != signature("NewYork")


def test_normalize_unifies_fullwidth_and_trailing_punctuation():
    assert normalize_text("ＡＢＣ（全角）！") == "ABC(全角)"
    assert signature("张三在字节跳动") == signature("  张三 在字节跳动。 ")


def test_signature_is_stable_and_short():
    a = signature("同一段话")
    assert a == signature("同一段话")
    assert len(a) == 16


# ---------------------------------------------------------------- R1 分类落位


def test_unclassified_write_falls_back_to_fact_with_a_warning():
    verdict = judge(_req(), Ledger(None), scope=PERSONAL_SCOPE)
    assert verdict.memory_class == "fact"
    assert any("R1" in w for w in verdict.warnings), verdict.warnings


def test_declared_class_is_kept_without_warning():
    verdict = judge(_req(memory_class="procedure"), Ledger(None), scope=PERSONAL_SCOPE)
    assert verdict.memory_class == "procedure"
    assert verdict.warnings == []


def test_unknown_class_is_rejected_not_guessed():
    with pytest.raises(ValueError, match="memory_class"):
        resolve_class("idea")


def test_class_and_scope_are_two_orthogonal_fields():
    verdict = judge(_req(memory_class="repo"), Ledger(None), scope="team-a")
    assert (verdict.memory_class, verdict.scope) == ("repo", "team-a")


# ---------------------------------------------------------------- R5 一次性不入库


def test_task_scoped_write_is_skipped():
    verdict = judge(_req(task_scoped=True), Ledger(None), scope=PERSONAL_SCOPE)
    assert (verdict.action, verdict.rule) == ("skip", "R5")
    assert verdict.stored is False


def test_task_scoped_beats_explicit_invalidation():
    """判定顺序固定：R5 先于 R4，一次性指令连账本都不碰。"""
    ledger = Ledger(None)
    verdict = judge(_req(task_scoped=True, invalidates="张三的履历"), ledger, scope=PERSONAL_SCOPE)
    assert verdict.rule == "R5"
    assert verdict.targets == []


# ---------------------------------------------------------------- R6 不清先问


def test_missing_identity_asks_instead_of_writing():
    verdict = judge(_req(title=""), Ledger(None), scope=PERSONAL_SCOPE)
    assert (verdict.action, verdict.rule) == ("ask", "R6")
    assert "标题" in verdict.question
    assert verdict.stored is False


# ---------------------------------------------------------------- R2 等价不改


def _seed(
    ledger: Ledger,
    *,
    content="张三在字节跳动工作",
    title="履历",
    doc_id=None,
    cls="fact",
    scope=PERSONAL_SCOPE,
):
    ledger.commit(
        {
            "doc_id": doc_id or title,
            "title": title,
            "memory_class": cls,
            "scope": scope,
            "signature": signature(content),
            "status": "active",
        }
    )


def test_equivalent_text_is_skipped(tmp_path):
    ledger = Ledger(tmp_path / "memory_ledger.json")
    _seed(ledger, doc_id="履历")
    verdict = judge(_req(), ledger, scope=PERSONAL_SCOPE)
    assert (verdict.action, verdict.rule) == ("skip", "R2")
    assert "履历" in verdict.reason


def test_equivalent_but_different_class_is_a_new_memory(tmp_path):
    ledger = Ledger(tmp_path / "memory_ledger.json")
    _seed(ledger)
    verdict = judge(_req(memory_class="procedure"), ledger, scope=PERSONAL_SCOPE)
    assert verdict.action == "write"


def test_equivalent_but_different_scope_is_a_new_memory(tmp_path):
    ledger = Ledger(tmp_path / "memory_ledger.json")
    _seed(ledger, scope="team-a")
    verdict = judge(_req(), ledger, scope="team-b")
    assert verdict.action == "write"


# ---------------------------------------------------------------- R3 细化则取代


def test_supersede_points_at_the_old_doc(tmp_path):
    ledger = Ledger(tmp_path / "memory_ledger.json")
    _seed(ledger, title="张三的履历", doc_id="履历")
    verdict = judge(_req(content="张三改去北京工作了", supersedes="张三的履历"), ledger, scope=PERSONAL_SCOPE)
    assert (verdict.action, verdict.rule) == ("supersede", "R3")
    assert verdict.targets == ["履历"]
    assert verdict.stored is True


def test_supersede_of_unknown_target_falls_back_to_plain_write(tmp_path):
    ledger = Ledger(tmp_path / "memory_ledger.json")
    verdict = judge(_req(content="新内容", supersedes="不存在的标题"), ledger, scope=PERSONAL_SCOPE)
    assert verdict.action == "write"
    assert any("R3" in w for w in verdict.warnings), verdict.warnings


# ---------------------------------------------------------------- R4 失效则删除


def test_invalidate_deletes_only_the_named_one(tmp_path):
    ledger = Ledger(tmp_path / "memory_ledger.json")
    _seed(ledger, title="张三的履历", doc_id="履历")
    _seed(ledger, title="张三的偏好", doc_id="偏好", cls="preference")
    verdict = judge(_req(invalidates="张三的履历"), ledger, scope=PERSONAL_SCOPE)
    assert (verdict.action, verdict.rule) == ("invalidate", "R4")
    assert verdict.targets == ["履历"]
    assert verdict.stored is False


def test_invalidate_of_unknown_target_is_an_honest_noop(tmp_path):
    ledger = Ledger(tmp_path / "memory_ledger.json")
    verdict = judge(_req(invalidates="查无此条"), ledger, scope=PERSONAL_SCOPE)
    assert verdict.action == "invalidate"
    assert verdict.targets == []
    assert any("空操作" in w for w in verdict.warnings), verdict.warnings


# ---------------------------------------------------------------- 账本与开关


def test_ledger_tolerates_broken_file_and_noisy_records(tmp_path):
    path = tmp_path / "memory_ledger.json"
    path.write_text("{ 这不是 json", encoding="utf-8")
    assert Ledger(path).read() == {}

    path.write_text(
        json.dumps({"version": 1, "records": {"a": {"signature": "x"}, "b": "脏数据"}}),
        encoding="utf-8",
    )
    records = Ledger(path).read()
    assert list(records) == ["a"], records


def test_ledger_commit_and_mark_roundtrip(tmp_path):
    ledger = Ledger(tmp_path / "memory_ledger.json")
    _seed(ledger, title="张三的履历", doc_id="履历")
    assert Path(ledger.path).is_file()
    assert ledger.find_identity("张三的履历")["doc_id"] == "履历"

    assert ledger.mark("履历", "superseded", superseded_by="新履历") is True
    rec = ledger.read()["履历"]
    assert (rec["status"], rec["superseded_by"]) == ("superseded", "新履历")
    # 不在册的条目翻转要如实回 False，不能假装成功
    assert ledger.mark("查无此条", "invalidated") is False


def test_superseded_record_no_longer_blocks_an_equivalent_write(tmp_path):
    """旧条目被取代后，同样的内容可以重新进来——否则「改回去」永远写不进去。"""
    ledger = Ledger(tmp_path / "memory_ledger.json")
    _seed(ledger, title="张三的履历", doc_id="履历")
    ledger.mark("履历", "superseded", superseded_by="新履历")
    verdict = judge(_req(), ledger, scope=PERSONAL_SCOPE)
    assert verdict.action == "write"


def test_policy_off_stops_judging(tmp_path):
    verdict = judge(_req(task_scoped=True), Ledger(tmp_path / "m.json"), scope=PERSONAL_SCOPE, mode="off")
    assert verdict.action == "write"
    assert verdict.mode == "off"


def test_bad_mode_is_rejected():
    with pytest.raises(ValueError, match="mode"):
        judge(_req(), Ledger(None), mode="maybe")


def test_ledger_file_is_workspace_scoped(tmp_path):
    base = dict(working_dir=str(tmp_path))
    a = ledger_file(Config(**base, workspace="team-a"))
    b = ledger_file(Config(**base, workspace="team-b"))
    assert a.name == "memory_ledger.team-a.json"
    assert b.name == "memory_ledger.team-b.json"
    assert ledger_file(Config(**base)).name == "memory_ledger.json"


# ---------------------------------------------------------------- 接线：真 MemoryTools.ingest


def test_ingest_records_memory_class_and_scope_in_ledger():
    tools, rag, ledger = _tools(workspace="team-a")
    out = asyncio.run(
        tools.ingest(source="note", content="张三在字节跳动工作", title="张三的履历",
                     memory_class="fact", wait=True)
    )
    assert out["status"] == "done"
    rec = ledger.read()["张三的履历"]
    assert (rec["memory_class"], rec["scope"], rec["status"]) == ("fact", "team-a", "active")
    assert rec["signature"] == signature("张三在字节跳动工作")
    assert rag.calls == [("insert", "张三的履历")]


def test_ingest_twice_with_same_text_writes_only_once():
    tools, rag, ledger = _tools()
    async def scenario():
        first = await tools.ingest(source="note", content="张三在字节跳动工作", title="履历甲", wait=True)
        second = await tools.ingest(source="note", content="  张三 在字节跳动工作。 ", title="履历乙", wait=True)
        return first, second

    first, second = asyncio.run(scenario())
    assert first["status"] == "done"
    assert (second["status"], second["action"], second["rule"]) == ("skipped", "skip", "R2")
    assert second["stored"] is False
    assert rag.calls == [("insert", "履历甲")], rag.calls
    assert len(ledger.read()) == 1


def test_ingest_supersede_deletes_old_doc_before_writing_new():
    tools, rag, ledger = _tools()

    async def scenario():
        await tools.ingest(source="note", content="张三在字节跳动工作", title="履历甲", wait=True)
        return await tools.ingest(
            source="note", content="张三改去北京工作了", title="履历乙", supersedes="履历甲", wait=True
        )

    out = asyncio.run(scenario())
    assert out["rule"] == "R3"
    assert rag.calls == [("insert", "履历甲"), ("delete", "履历甲"), ("insert", "履历乙")], rag.calls
    records = ledger.read()
    assert records["履历甲"]["status"] == "superseded"
    assert records["履历甲"]["superseded_by"] == "履历乙"
    assert records["履历乙"]["status"] == "active"


def test_ingest_invalidate_removes_doc_and_marks_ledger():
    tools, rag, ledger = _tools()

    async def scenario():
        await tools.ingest(source="note", content="张三在字节跳动工作", title="履历甲", wait=True)
        return await tools.ingest(source="note", content="随便", title="废纸", invalidates="履历甲", wait=True)

    out = asyncio.run(scenario())
    assert (out["status"], out["action"]) == ("invalidated", "invalidate")
    assert out["deleted"] == ["履历甲"]
    assert rag.calls == [("insert", "履历甲"), ("delete", "履历甲")], rag.calls
    assert ledger.read()["履历甲"]["status"] == "invalidated"


def test_ingest_task_scoped_never_touches_the_graph():
    tools, rag, ledger = _tools()
    out = asyncio.run(
        tools.ingest(source="note", content="先这样试试", title="临时想法", task_scoped=True, wait=True)
    )
    assert (out["status"], out["rule"]) == ("skipped", "R5")
    assert out["job_id"] is None
    assert rag.calls == []
    assert ledger.read() == {}


def test_ingest_without_title_asks_and_writes_nothing():
    tools, rag, ledger = _tools()
    out = asyncio.run(tools.ingest(source="note", content="一段没头没尾的话", wait=True))
    assert (out["status"], out["rule"]) == ("needs_confirmation", "R6")
    assert out["question"]
    assert rag.calls == []
    assert ledger.read() == {}


def test_ingest_off_mode_writes_even_task_scoped():
    """逃生门要真能关得上：off 时不判、不记账，行为退回从前。"""
    tools, rag, ledger = _tools(mode="off")
    out = asyncio.run(
        tools.ingest(source="note", content="先这样试试", title="临时想法", task_scoped=True, wait=True)
    )
    assert out["status"] == "done"
    assert out["policy"]["mode"] == "off"
    assert rag.calls == [("insert", "临时想法")]
    assert ledger.read() == {}

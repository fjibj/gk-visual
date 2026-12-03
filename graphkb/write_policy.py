"""写入治理：四类记忆边界 + 六条确定性判定（S12）。

「照单全收」的写入口有三个病：同一段话反复写会堆近似重复实体；改了主意没有表达方式，
新旧结论在检索里互相打架；调试废话也被当成证据召回。这一层在写之前判一次。

**铁律：判定只用确定性依据**——请求字段、排序后的文本归一、账本查表。
不调模型、不算相似度、没有阈值。等价/细化/过时的**判断权在调用方**，
这里只保证「判完之后图里只剩一个说法」。

六条按固定顺序判（第一条命中即停）：

    R5 一次性不入库 → R6 不清先问 → R4 失效则删除 → R3 细化则取代
    → R2 等价不改 → R1 分类落位（不是闸门，是始终执行的归类） → 写入
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path

from .config import Config

logger = logging.getLogger(__name__)

LEDGER_FILE_NAME = "memory_ledger.json"
"""账本：一条记忆一次登记，落在 `working_dir` 下（有 workspace 就分开存）。"""

MEMORY_CLASSES: dict[str, str] = {
    "fact": "事实",  # 文档里说了什么
    "repo": "工程",  # 这个项目/仓库本身的结构与证据
    "preference": "偏好",  # 怎么和这个人协作：语言、深度、格式
    "procedure": "过程",  # 这类任务该怎么做：步骤、清单、前置条件
}
DEFAULT_MEMORY_CLASS = "fact"
PERSONAL_SCOPE = "(个人)"

POLICY_MODES = ("off", "enforce")

RULE_SPECS: dict[str, str] = {
    "R1": "分类落位",
    "R2": "等价不改",
    "R3": "细化则取代",
    "R4": "失效则删除",
    "R5": "一次性不入库",
    "R6": "不清先问",
}

_TRAILING = "。．.！!？?；;，,、：: \t\n"
_WS = re.compile(r"\s+")
_CJK = "\u4e00-\u9fff"
# 空白里紧挨着汉字的那些直接删掉：「张三 在字节」与「张三在字节」是同一句话。
# 英文保持单空格（否则 New York 会和 NewYork 撞车）。
_CJK_SPACE = re.compile(f"(?<=[{_CJK}])\\s+|\\s+(?=[{_CJK}])")


def normalize_text(text: str) -> str:
    """等价判断用的归一：全角半角统一 → 空白折叠 → 去首尾与句末标点。

    刻意只做这些：字形层面能对齐的都对齐，**不做近义词/同义改写**——
    「张三在字节」与「张三就职于字节」不在这里判，那属于别名层（S10）。
    """
    s = unicodedata.normalize("NFKC", str(text or ""))
    s = _WS.sub(" ", s).strip()
    s = _CJK_SPACE.sub("", s)
    return s.strip(_TRAILING)


def signature(text: str) -> str:
    """归一后文本的 sha256 前 16 位。同一段话必得同一个签名，跨进程也一样。"""
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()[:16]


def resolve_class(raw: str | None) -> str:
    """把 `memory_class` 解析成四类之一；词表外直接拒绝（不猜）。"""
    value = str(raw or "").strip().lower()
    if not value:
        return DEFAULT_MEMORY_CLASS
    if value not in MEMORY_CLASSES:
        raise ValueError(
            f"memory_class 只能是 {sorted(MEMORY_CLASSES)}（{list(MEMORY_CLASSES.values())}），"
            f"收到 {raw!r}"
        )
    return value


def ledger_file(cfg: Config) -> Path:
    """账本路径：与 job 票据同样的 workspace 分桶方式（同名 workspace 才共享账本）。"""
    base = Path(str(cfg.working_dir or "./data"))
    ws = "".join(c if (c.isalnum() or c in "._-") else "-" for c in str(cfg.workspace or ""))[:40]
    return base / (f"memory_ledger.{ws}.json" if ws else LEDGER_FILE_NAME)


# ---- 账本 ----


class Ledger:
    """写入账本：`doc_id -> 记录`。坏文件按空表处理，写盘失败只告警。

    为什么容错到这个程度：账本是治理的依据，但它不是业务数据本身。
    账本读不了就退化成「没有历史可比」，写入仍应继续——只是会在告警里说清楚。
    """

    def __init__(self, path: Path | str | None):
        self.path = Path(path) if path else None

    # 读

    def read(self) -> dict[str, dict]:
        if self.path is None:
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except Exception as exc:  # noqa: BLE001 — 读坏了退化成空表，不拦写入
            logger.warning("写入账本读不了（%s）：%s: %s；按空表处理", self.path, type(exc).__name__, exc)
            return {}
        records = data.get("records") if isinstance(data, dict) else None
        if not isinstance(records, dict):
            return {}
        return {str(k): dict(v) for k, v in records.items() if isinstance(v, dict)}

    def records(self) -> list[dict]:
        """全部记录，每条都带上 `doc_id`（它本来是字典键，导出时得补回来）。"""
        return [{"doc_id": doc_id, **rec} for doc_id, rec in self.read().items()]

    def find_signature(self, sig: str, memory_class: str, scope: str) -> dict | None:
        """同签名 + 同类型 + 同范围的在册条目（状态必须还是 active）。"""
        for doc_id, rec in self.read().items():
            if str(rec.get("status") or "active") != "active":
                continue
            if str(rec.get("signature") or "") != sig:
                continue
            if str(rec.get("memory_class") or "") != memory_class:
                continue
            if str(rec.get("scope") or "") != scope:
                continue
            return {"doc_id": doc_id, **rec}
        return None

    def find_identity(self, key: str) -> dict | None:
        """按 doc_id 或标题找一条（标题比较用归一后的文本）。"""
        k = str(key or "").strip()
        if not k:
            return None
        target = normalize_text(k)
        for doc_id, rec in self.read().items():
            if doc_id == k:
                return {"doc_id": doc_id, **rec}
            title = str(rec.get("title") or "")
            if title and normalize_text(title) == target:
                return {"doc_id": doc_id, **rec}
        return None

    # 写

    def commit(self, record: dict) -> bool:
        """登记一条记忆（按 doc_id upsert）。返回是否写成功。"""
        doc_id = str(record.get("doc_id") or "").strip()
        if not doc_id or self.path is None:
            return False
        try:
            records = self.read()
            old = records.get(doc_id) or {}
            records[doc_id] = {**old, **{k: v for k, v in record.items() if k != "doc_id"}}
            self._write(records)
            return True
        except Exception as exc:  # noqa: BLE001 — 账本写不进不该让一次写入失败
            logger.warning("写入账本落盘失败（不影响本次写入）：%s: %s", type(exc).__name__, exc)
            return False

    def mark(self, doc_id: str, status: str, *, superseded_by: str = "") -> bool:
        """翻转一条的状态（superseded / invalidated）。"""
        if self.path is None or not doc_id:
            return False
        try:
            records = self.read()
            rec = records.get(str(doc_id))
            if rec is None:
                return False
            rec["status"] = status
            if superseded_by:
                rec["superseded_by"] = superseded_by
            records[str(doc_id)] = rec
            self._write(records)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("账本状态翻转失败：%s: %s", type(exc).__name__, exc)
            return False

    def _write(self, records: dict[str, dict]) -> None:
        assert self.path is not None
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_name(self.path.name + ".tmp")
        payload = {"version": 1, "records": records}
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
        os.replace(tmp, self.path)


# ---- 判定 ----


@dataclass
class WriteRequest:
    content: str = ""
    title: str = ""  # 原始标题（空 = 调用方没给身份）
    source: str = "doc"
    origin: str = "extracted"
    memory_class: str | None = None
    task_scoped: bool = False
    supersedes: str = ""
    invalidates: str = ""


@dataclass
class Verdict:
    action: str  # write | skip | supersede | invalidate | ask
    rule: str  # R1..R6 / none
    reason: str
    memory_class: str = DEFAULT_MEMORY_CLASS
    scope: str = ""
    signature: str = ""
    question: str = ""
    targets: list[str] = field(default_factory=list)  # 要出图的 doc_id
    warnings: list[str] = field(default_factory=list)
    mode: str = "enforce"

    @property
    def stored(self) -> bool:
        return self.action in ("write", "supersede")

    def as_dict(self) -> dict:
        return {
            "action": self.action,
            "rule": self.rule,
            "rule_name": RULE_SPECS.get(self.rule, ""),
            "reason": self.reason,
            "memory_class": self.memory_class,
            "memory_class_label": MEMORY_CLASSES.get(self.memory_class, ""),
            "scope": self.scope,
            "signature": self.signature,
            "question": self.question,
            "targets": list(self.targets),
            "warnings": list(self.warnings),
            "stored": self.stored,
            "mode": self.mode,
        }


def judge(request: WriteRequest, ledger: Ledger, *, scope: str = "", mode: str = "enforce") -> Verdict:
    """对一次写入下判断。纯查表，同输入必得同输出（账本不变的前提下）。"""
    mode = str(mode or "enforce").strip().lower()
    if mode not in POLICY_MODES:
        raise ValueError(f"write policy mode 只能是 {list(POLICY_MODES)}，收到 {mode!r}")

    mc = resolve_class(request.memory_class)
    scope_key = str(scope or "") or PERSONAL_SCOPE
    sig = signature(request.content)
    verdict = Verdict(
        action="write",
        rule="none",
        reason="正常写入",
        memory_class=mc,
        scope=scope_key,
        signature=sig,
        mode=mode,
    )
    if not str(request.memory_class or "").strip():
        verdict.warnings.append(
            f"R1 分类落位：调用方没声明 memory_class，按 {mc}（{MEMORY_CLASSES[mc]}）落位。"
            f"四类可选 {sorted(MEMORY_CLASSES)}。"
        )

    if mode == "off":
        verdict.reason = "治理已关闭（GKB_WRITE_POLICY=off）：不判、不记，行为与从前一致。"
        return verdict

    # R5 一次性不入库：最便宜的一条先挡
    if request.task_scoped:
        return _decide(
            verdict, "skip", "R5",
            "一次性任务指令不改变已保存的记忆（task_scoped=true）：本次不写入、账本不动。",
        )

    # R6 不清先问：认不出是谁，就谈不上等价/取代，也必然会每次新建一篇文档
    if not str(request.title or "").strip():
        question = (
            "这条记忆属于哪件事？请给一个标题（或 stable_id）。"
            "没有标题时 doc_id 会由 job_id 派生，每次写入都会新建一篇文档，等价判断永远无法命中。"
        )
        return _decide(verdict, "ask", "R6", "写入目标不明确，先问再写。", question=question)

    # R4 失效则删除：只删点名的那个
    if str(request.invalidates or "").strip():
        target = ledger.find_identity(request.invalidates)
        if target is None:
            verdict.warnings.append(
                f"R4：账本里没有 {request.invalidates!r} 这条记忆，本次是空操作（不编造一次删除）。"
            )
            return _decide(verdict, "invalidate", "R4", "点名的条目不在册，没有可删的。", targets=[])
        doc_id = str(target.get("doc_id") or "")
        return _decide(
            verdict, "invalidate", "R4",
            f"按显式指令让 {doc_id} 失效：出图 + 账本标 invalidated，不写新内容。",
            targets=[doc_id],
        )

    # R3 细化则取代：显式声明，旧条目出图
    if str(request.supersedes or "").strip():
        target = ledger.find_identity(request.supersedes)
        if target is None:
            verdict.warnings.append(
                f"R3：账本里没有 {request.supersedes!r}，取代无从谈起，按普通写入处理。"
            )
        else:
            doc_id = str(target.get("doc_id") or "")
            return _decide(
                verdict, "supersede", "R3",
                f"新内容取代 {doc_id}：新条目落库，旧条目出图并在账本标 superseded。",
                targets=[doc_id],
            )

    # R2 等价不改：同签名 + 同类型 + 同范围
    same = ledger.find_signature(sig, mc, scope_key)
    if same is not None:
        doc_id = str(same.get("doc_id") or "")
        return _decide(
            verdict, "skip", "R2",
            f"与在册条目 {doc_id} 归一后等价（同类型同范围），本次不做任何改动。",
            targets=[],
        )

    # R1 分类落位已经完成（见上面的告警），到这里就是普通写入
    return verdict


def _decide(
    verdict: Verdict,
    action: str,
    rule: str,
    reason: str,
    *,
    targets: list[str] | None = None,
    question: str = "",
) -> Verdict:
    verdict.action = action
    verdict.rule = rule
    verdict.reason = reason
    verdict.targets = list(targets or [])
    verdict.question = question
    return verdict


def build_record(
    *,
    doc_id: str,
    title: str,
    request: WriteRequest,
    verdict: Verdict,
    created_at: str,
) -> dict:
    """写入成功后登记到账本的那条记录。"""
    return {
        "doc_id": doc_id,
        "title": str(title or doc_id),
        "memory_class": verdict.memory_class,
        "scope": verdict.scope,
        "signature": verdict.signature,
        "source": str(request.source or ""),
        "origin": str(request.origin or ""),
        "status": "active",
        "superseded_by": "",
        "created_at": created_at,
    }

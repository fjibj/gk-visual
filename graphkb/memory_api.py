"""Agent 记忆面的逻辑层：三个工具的实现，**不 import mcp**。

为什么单独一个模块：MCP 是适配器，不是能力。把「检索/写入/查任务」放在这里，
好处有三——测试不需要装 MCP SDK、Web 面将来也能复用、SDK 换版本只动 `mcp_server.py`。

铁律（对齐《接口设计》P1–P7）：
  P1 单一核心：search 直接调 `query()`，不新开检索分支
  P3 注入与审计分离：`answer_context`（预算内、可注入） ≠ `trace`（完整、只供审计）
  P4 预算是展示预算：超限如实截断并计数，不静默丢弃
  P5 降级要诚实：`degraded` + `reason` 一起回，让调用方自己决定信多少
  P6 溯源可见：`hits` 与 `expand` 都带 `origin`（extracted|manual|mixed|unknown）+ 来源文档（M4）
  P7 任务可追：job 票据落盘，状态以 LightRAG 的 `doc_status` 为准——
     进程死了票不该跟着死（MCP 是 stdio，**每个 agent 会话就是一个新进程**）
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from .config import Config, RetrievalConfig
from .documents import delete_document, slugify, upsert_document
from .provenance import (
    NON_CHUNK_REFS,
    ORIGIN_EXTRACTED,
    ORIGIN_UNKNOWN,
    Provenance,
    annotate,
    for_entities,
    for_relations,
)
from .query import _literal_names, query
from .write_policy import (
    Ledger,
    Verdict,
    WriteRequest,
    build_record,
    judge,
    ledger_file,
)

try:  # 只是为把 LightRAG 的多段描述拆开显示；拿不到就按约定值兜底
    from lightrag.utils import GRAPH_FIELD_SEP
except Exception:  # noqa: BLE001
    GRAPH_FIELD_SEP = "<SEP>"

logger = logging.getLogger(__name__)

API_VERSION = "1"

DEFAULT_MAX_CONTEXT_TOKENS = 800
"""`answer_context` 的默认预算（token），按**小图**定的（≤100 个实体）。

大图用 `adaptive_context_tokens()` 往上调：固定 800 对 17 实体的小图刚好，但 260 实体的真图上
一次命中就有 30~40 条内容、块永远挤不进来（实测见 `idsd/notes/m3-inline-spill.md`）。
"""

# 按图规模自适应的档位（实体数上限, 预算）。
# 这三个数不是调优旋钮，是「这张图一次说得出来多少」的量级估计：
# 命中量主要随 top_k 与路径长度长，而不是随图规模线性长，所以档位取得粗、 десяти倍一跳。
# 上限 2000 是硬道理：注入是给 harness 的上下文，不能一个人把预算吃光。
ADAPTIVE_CONTEXT_STEPS: tuple[tuple[int, int], ...] = (
    (100, DEFAULT_MAX_CONTEXT_TOKENS),
    (400, 1200),
    (1000, 1600),
)
MAX_ADAPTIVE_CONTEXT_TOKENS = 2000


def adaptive_context_tokens(graph_nodes: int, base: int = DEFAULT_MAX_CONTEXT_TOKENS) -> int:
    """按图里的实体数给默认注入预算（`graph_nodes <= 0` = 不知道，退回固定默认值）。"""
    if graph_nodes <= 0:
        return base
    for limit, tokens in ADAPTIVE_CONTEXT_STEPS:
        if graph_nodes <= limit:
            return max(base, tokens)
    return max(base, MAX_ADAPTIVE_CONTEXT_TOKENS)

DESC_CLIP = 240  # 实体/关系描述进上下文时最多保留多少字（全文靠 spill_ref 取回）
CHUNK_CLIP = 400  # 块内容进上下文时最多保留多少字
SPILL_SUMMARY_CHARS = 60  # spill_ref 的一行摘要多少字

# 按层分配预算（2026-11-06 真图实测后改）：每层一份软上限，用不完的往下传（waterfall）。
# 为什么分层：真图上 `1 个锚 + 2 个引用点` 的 13 行注入里有 10 行是 [path]——
# 中间节点只需要证明「锚点和引用点确实连得上」，却和锚点抢同一份额度，把关系与块挤去溢出。
# 所以 path 层只拿最小额度，且**只出关系行、不出实体行**（见 `build_answer_context`），
# 锚点/证据用不完的额度会传给后面的层，不会白白浪费。
LAYER_SHARES: dict[str, float] = {
    "anchor": 0.40,  # 问题的落点：完整描述
    "cited": 0.25,  # 证据：完整描述
    "direct": 0.15,  # 命中关系（两端都是锚点/引用点，本身就是证据）
    "path": 0.12,  # 连通性证据：只留 `A -> B［关键词］`
    "chunk": 0.08,  # 原文：只进来一点点，其余靠 spill_ref 取
}
LAYER_ORDER: tuple[str, ...] = tuple(LAYER_SHARES)

MAX_EXPAND_ITEMS = 20  # memory.expand 一次最多取回几条，防止被当批量导出器用
DEFAULT_EXPAND_MAX_TOKENS = 2000  # 单条取回内容的默认预算

INGEST_SOURCES = frozenset({"doc", "session", "note"})
MODES = frozenset({"agent", "human", "auto"})

# 降级原因按「越靠前越该让调用方知道」排序：query 与 task 相同是调用方写法问题，
# 最可操作，所以排第一。
REASON_PRIORITY = ("texts_equal", "vdb_error", "no_anchor", "vector_fallback", "budget_truncated")

JOB_RETENTION = 200
"""票据文件里最多留多少条（跨进程）。超了先丢最早的已完成任务，再丢最早的整体。"""

JOBS_FILE_NAME = "mcp_jobs.json"
"""job 票据的落盘文件名（放在 `working_dir`；有 workspace 时带上后缀分开存）。"""

DOC_STATUS_TO_JOB: dict[str, tuple[str, str]] = {
    "pending": ("queued", "排队中：等 pipeline 取件"),
    "preprocessed": ("running", "解析完成，待抽取"),
    "parsing": ("running", "正在解析文档"),
    "analyzing": ("running", "正在抽取实体/关系"),
    "processing": ("running", "正在写图/写向量"),
    "processed": ("done", "完成"),
    "failed": ("error", "失败"),
}
"""LightRAG 的文档状态 → 工具面状态（工具面词表保持 queued/running/done/error，
具体阶段放在 progress + doc_status 里——调用方按固定词表分支，不用猜上游有几种状态）。"""


# ---------------------------------------------------------------- 预算


def _int(value, default: int) -> int:
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        raise ValueError(f"预算必须是整数，收到 {value!r}") from None


def _score_of(value) -> float | None:
    """向量分数原样透传（拿不到就给 None，不臆造）。

    不在 answerable 里拿它做任何判断——`check_answerable` 的结论只看字面锚点，
    分数只是给人看「话题最接近的是谁」。这条限制很重要：一旦分数参与判定，
    它就变成了 2026-08-30 已经废掉的那个相似度闸门。
    """
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


@dataclass
class Budget:
    retrieval: RetrievalConfig
    max_context_tokens: int

    def as_dict(self) -> dict:
        return {
            "top_k": self.retrieval.hit_top_k,
            "max_hops": self.retrieval.max_hops,
            "max_paths": self.retrieval.max_paths,
            "context_tokens": self.max_context_tokens,
        }


def resolve_budget(
    raw: dict | None,
    default: RetrievalConfig,
    default_context_tokens: int = DEFAULT_MAX_CONTEXT_TOKENS,
) -> Budget:
    """`budget` 入参 → 检索预算。负值/零值一律报错：预算是上限，不允许悄悄变成 0。

    `default_context_tokens` 由调用方给（`MemoryTools.search` 会传按图规模自适应的值）；
    显式传了 `budget.max_context_tokens` 就听调用方的。
    """
    raw = raw or {}
    if not isinstance(raw, dict):
        raise ValueError("budget 必须是对象")
    rc = RetrievalConfig(
        hit_top_k=_int(raw.get("top_k"), default.hit_top_k),
        max_hops=_int(raw.get("max_hops"), default.max_hops),
        max_paths=_int(raw.get("max_paths"), default.max_paths),
    )
    max_ctx = _int(raw.get("max_context_tokens"), default_context_tokens)
    for name, value in (
        ("top_k", rc.hit_top_k),
        ("max_hops", rc.max_hops),
        ("max_paths", rc.max_paths),
        ("max_context_tokens", max_ctx),
    ):
        if value < 1:
            raise ValueError(f"budget.{name} 必须 ≥1，收到 {value}")
    return Budget(retrieval=rc, max_context_tokens=max_ctx)


# ---------------------------------------------------------------- answer_context


def estimate_tokens(text: str) -> int:
    """粗估 token：CJK 按 1 字 ≈ 1 token，其余按 4 字符 ≈ 1 token。

    M2 先用粗估（不为此引一个 tokenizer 依赖）；M3 改 Inline&Spill 时换成精确计数。
    粗估只会偏保守，不会让注入内容超预算太多。
    """
    cjk = sum(1 for ch in text if "\u4e00" <= ch <= "\u9fff")
    return cjk + (len(text) - cjk + 3) // 4


def _clip(text: str, limit: int) -> str:
    text = " ".join(str(text).split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _plain(text: str) -> str:
    """把 LightRAG 用 <SEP> 拼起来的多段描述抖开成可读文本（去空、去重、保序）。"""
    parts: list[str] = []
    for p in str(text or "").split(GRAPH_FIELD_SEP):
        p = " ".join(p.split())
        if p and p not in parts:
            parts.append(p)
    return "；".join(parts)


def _layer_rank(layer: str | None) -> int:
    return {"anchor": 0, "cited": 1, "path": 2, "direct": 0}.get(layer or "", 9)


def _with_provenance(item: dict, prov: Provenance | None) -> dict:
    """给命中项贴上 `origin` 和 `provenance`；查不到就老实回 unknown（不省字段）。"""
    p = prov or Provenance()
    return {**item, "origin": p.origin, "provenance": p.as_dict()}


def _chunk_provenance(row: dict) -> dict:
    """块的溯源：它本身就属于某篇文档，所以恒为 extracted，不用去图里反查。"""
    doc_id = str(row.get("full_doc_id") or "")
    file_path = str(row.get("file_path") or "")
    title = file_path if file_path not in NON_CHUNK_REFS else doc_id
    p = Provenance(
        origin=ORIGIN_EXTRACTED,
        manual=False,
        docs=[title] if title else [],
        doc_ids=[doc_id] if doc_id else [],
        chunks=1,
    )
    return {"origin": p.origin, "provenance": p.as_dict()}


# ---------------------------------------------------------------- Inline & Spill


def entity_ref(name: str) -> str:
    return f"entity:{name}"


def relation_ref(src: str, tgt: str) -> str:
    return f"relation:{src}->{tgt}"


def chunk_ref(chunk_id: str) -> str:
    return f"chunk:{chunk_id}"


@dataclass
class Candidate:
    """一条可注入的内容。装得下就 Inline，装不下就变成 spill_ref 等着被取。"""

    kind: str  # entity | relation | chunk
    ref: str
    line: str  # 进 answer_context 的那一行
    summary: str  # 进 spill_refs 的一行摘要（不占注入预算）
    tokens: int  # 取回它要花的预算，让调用方自己决定值不值


@dataclass
class ContextBundle:
    text: str = ""
    used_tokens: int = 0
    inline_count: int = 0
    spill_refs: list[dict] = field(default_factory=list)
    spilled_tokens: int = 0
    layer_used: dict[str, dict] = field(default_factory=dict)

    def budget_trace(self) -> dict:
        return {
            "context_used": self.used_tokens,
            "context_inline": self.inline_count,
            "context_spilled": len(self.spill_refs),
            "spilled_tokens": self.spilled_tokens,
            # 每层实际花了多少（审计面：不只告诉你总量，还告诉你是谁花的）
            "context_by_layer": {k: dict(v) for k, v in self.layer_used.items()},
        }


def _bucket_of_entity(e: dict) -> str:
    layer = str(e.get("layer") or "")
    return layer if layer in ("anchor", "cited", "path") else "cited"


def _bucket_of_relation(r: dict) -> str:
    return "path" if str(r.get("layer") or "") == "path" else "direct"


def _entity_candidate(e: dict) -> Candidate | None:
    name = str(e.get("name") or "")
    if not name:
        return None
    layer = e.get("layer") or "entity"
    desc = _plain(e.get("description"))
    line = f"[{layer}] {name}"
    if e.get("type"):
        line += f"（{e['type']}）"
    if desc:
        line += f"：{_clip(desc, DESC_CLIP)}"
    summary = name + (f"（{e['type']}）" if e.get("type") else "")
    if desc:
        summary += f"：{_clip(desc, SPILL_SUMMARY_CHARS)}"
    return Candidate("entity", entity_ref(name), line, summary, estimate_tokens(line) + 1)


def _relation_candidate(r: dict, *, compact: bool = False) -> Candidate | None:
    src, tgt = str(r.get("src") or ""), str(r.get("tgt") or "")
    if not src or not tgt:
        return None
    layer = r.get("layer") or "edge"
    desc = _plain(r.get("description"))
    line = f"[{layer}] {src} -> {tgt}"
    if r.get("keywords"):
        line += f"［{_plain(r.get('keywords'))}］"
    if desc and not compact:
        line += f"：{_clip(desc, DESC_CLIP)}"
    summary = f"{src} -> {tgt}" + (f"：{_clip(desc, SPILL_SUMMARY_CHARS)}" if desc else "")
    return Candidate("relation", relation_ref(src, tgt), line, summary, estimate_tokens(line) + 1)


def _chunk_candidate(c: dict) -> Candidate | None:
    cid = str(c.get("chunk_id") or "")
    content = _clip(c.get("content") or "", CHUNK_CLIP)
    if not cid or not content:
        return None
    line = f"[chunk] {content}"
    return Candidate("chunk", chunk_ref(cid), line, _clip(content, SPILL_SUMMARY_CHARS), estimate_tokens(line) + 1)


def build_answer_context(
    entities: list[dict],
    relationships: list[dict],
    chunks: list[dict],
    max_tokens: int,
) -> ContextBundle:
    """Inline & Spill + **按层分配预算**：预算内的进 `answer_context`，超出的变成 `spill_refs`。

    三条规矩：
    · 注入内容只从这里出（零 LLM、可复算、确定性顺序）；
    · **溢出不是丢弃**——预算是「展示预算」，不是「语义筛」；装不下的保留引用 + 一行摘要，
      调用方需要时再取（third way：既不是「全塞进 prompt」也不是「默默丢掉」）；
    · **按层给额度**（`LAYER_SHARES`）：锚点 → 证据 → 命中关系 → 路径 → 块。
      每层只分到一份软上限，花不完的额度自动传给下一层。
    · **path 层只出关系行，不出实体行**：中间节点的唯一作用是证明「锚点和引用点连得上」，
      而这件事已经由 `[path] A -> B［关键词］` 说完了；再单列一行「名字（类型）」是重复，
      而真图上这类行能占注入行数的六七成（80 实体夹具：14 行里 4 行；260 实体真图：10/14）。
      要这些节点的描述仍然可以用 `entity:` 取——注入里少一行，不等于看不见它。
      完整性靠 `hit_relationships` 保证：路径上每一条跳边都会成关系行，所以每个中间节点
      至少出现在一条关系行里（回归用例 `test_path_entities_are_visible_through_relation_lines`）。
    """
    buckets: dict[str, list[Candidate]] = {key: [] for key in LAYER_ORDER}
    for e in sorted(entities, key=lambda x: (_layer_rank(x.get("layer")), str(x.get("name") or ""))):
        bucket = _bucket_of_entity(e)
        if bucket == "path":
            continue  # 中间节点只通过关系行出场，见上面的 docstring
        cand = _entity_candidate(e)
        if cand:
            buckets[bucket].append(cand)
    for r in sorted(relationships, key=lambda x: _layer_rank(x.get("layer"))):
        bucket = _bucket_of_relation(r)
        cand = _relation_candidate(r, compact=(bucket == "path"))
        if cand:
            buckets[bucket].append(cand)
    for raw in chunks:
        cand = _chunk_candidate(raw)
        if cand:
            buckets["chunk"].append(cand)

    bundle = ContextBundle()
    seen: set[str] = set()

    # 先算每层的"真实需求"（去重后），后面拿它来判"后面几层还需不需要这么多额度"。
    # 不分需求只看份额，会把“预算刚好够用”的场景错杀：一个 60 token 的锚点配 60 的预算，
    # 按 40% 只能给它 24，窝一下就溢出了。份额是**软**上限：后面没人抢时，本层可以吃满。
    demand: dict[str, int] = {}
    for bucket in LAYER_ORDER:
        need = 0
        for c in buckets[bucket]:
            if c.ref in seen:
                continue
            seen.add(c.ref)
            need += c.tokens
        demand[bucket] = need
    seen.clear()

    lines: list[str] = []
    carry = 0  # 上一层没花完、传给下一层的额度
    for index, bucket in enumerate(LAYER_ORDER):
        rest_demand = sum(demand[b] for b in LAYER_ORDER[index + 1 :])
        left = max_tokens - bundle.used_tokens
        allowance = max(0, left - rest_demand)  # 后面几层花不完的部分，本层可以先吃
        cap = max(0, min(left, int(max_tokens * LAYER_SHARES[bucket]) + carry + allowance))
        started = bundle.used_tokens
        inline = 0
        for c in buckets[bucket]:
            if c.ref in seen:  # 同一引用只留一条（路径实体常同时出现在实体表与关系表里）
                continue
            seen.add(c.ref)
            used_here = bundle.used_tokens - started
            if bundle.used_tokens + c.tokens <= max_tokens and used_here + c.tokens <= cap:
                lines.append(c.line)
                bundle.used_tokens += c.tokens
                bundle.inline_count += 1
                inline += 1
            else:
                bundle.spill_refs.append(
                    {"ref": c.ref, "kind": c.kind, "summary": c.summary, "tokens": c.tokens}
                )
                bundle.spilled_tokens += c.tokens
        spent = bundle.used_tokens - started
        bundle.layer_used[bucket] = {"inline": inline, "tokens": spent, "cap": cap}
        carry = max(0, cap - spent)
    bundle.text = "\n".join(lines)
    return bundle


# ---------------------------------------------------------------- 写入任务


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _jobs_file(cfg: Config) -> Path:
    """job 票据文件路径：`working_dir` 下，有 workspace 就分开存（同名 workspace 才共享票据）。"""
    base = Path(str(cfg.working_dir or "./data"))
    ws = "".join(c if (c.isalnum() or c in "._-") else "-" for c in str(cfg.workspace or ""))[:40]
    return base / (f"mcp_jobs.{ws}.json" if ws else JOBS_FILE_NAME)


def _read_job_records(path: Path) -> dict[str, dict]:
    """读票据文件。读不到/读坏了都当空表——票据是辅助信息，不能让它拦住写入。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 — 文件坏了就重建，不能把服务拖下水
        logger.warning("票据文件读不了（%s）：%s: %s；按空表处理", path, type(exc).__name__, exc)
        return {}
    jobs = data.get("jobs") if isinstance(data, dict) else None
    if not isinstance(jobs, dict):
        return {}
    return {str(k): dict(v) for k, v in jobs.items() if isinstance(v, dict)}


def _write_job_records(path: Path, records: dict[str, dict]) -> None:
    """原子写（tmp + os.replace）：写到一半被杀也不会留下半截 JSON。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    payload = {"version": 1, "jobs": records}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, path)


def _trim_job_records(records: dict[str, dict]) -> None:
    """超出上限就丢：先丢最早的已完成/失败，再丢最早的——没结果的活尽量留着。"""
    while len(records) > JOB_RETENTION:
        finished = [
            k for k, v in records.items() if str(v.get("status") or "") in ("done", "error")
        ]
        pool = finished or list(records)
        oldest = min(pool, key=lambda k: str(records[k].get("started_at") or ""))
        records.pop(oldest, None)


_LEDGER_LOCKS: dict[tuple[int, str], asyncio.Lock] = {}


def _ledger_lock(path: Path) -> asyncio.Lock:
    """账本读改写的串行化（进程内）。

    与 `documents._write_lock` 同一个分桶思路：不同库/不同事件循环各拿各的锁。
    注意它只保证**账本不被互相覆盖**，不保证去重绝对唯一——判断发生在写入之前，
    两个几乎同时抵达的等价写入可能都过闸（已在 S12 intent 里写明是已知边界）。
    """
    loop = asyncio.get_running_loop()
    key = (id(loop), str(path))
    lock = _LEDGER_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _LEDGER_LOCKS[key] = lock
    return lock


def _entity_text(name: str, node: dict) -> str:
    etype = node.get("entity_type") or node.get("type") or ""
    head = name + (f"（{etype}）" if etype else "")
    desc = _plain(node.get("description"))
    return head + (f"：{desc}" if desc else "")


def _relation_text(src: str, tgt: str, edge: dict) -> str:
    head = f"{src} -> {tgt}"
    keywords = _plain(edge.get("keywords"))
    if keywords:
        head += f"［{keywords}］"
    desc = _plain(edge.get("description"))
    return head + (f"：{desc}" if desc else "")


@dataclass
class Job:
    job_id: str
    doc_id: str = ""
    origin: str = "extracted"
    status: str = "queued"  # queued | running | done | error
    progress: str = "排队中"
    error: str | None = None
    result: dict | None = None
    warnings: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        return {
            "job_id": self.job_id,
            "doc_id": self.doc_id,
            "origin": self.origin,
            "status": self.status,
            "progress": self.progress,
            "error": self.error,
            "result": self.result,
            "warnings": self.warnings,
        }


# ---------------------------------------------------------------- 工具实现


class MemoryTools:
    """`memory.*` 四个工具的落点（search / expand / ingest / ingest_status）。

    构造即绑定 workspace（由 MCP server 启动时决定）。
    """

    def __init__(self, cfg: Config, rag):
        self.cfg = cfg
        self.rag = rag
        self._jobs: dict[str, Job] = {}
        self._jobs_path = _jobs_file(cfg)  # 跨进程可查的票据（只到 job_id → doc_id）
        self._ledger_path = ledger_file(cfg)  # S12 写入账本：类型/范围/签名/状态
        self._ledger = Ledger(self._ledger_path)
        self._tasks: set[asyncio.Task] = set()
        self._graph_nodes: int | None = None  # 图规模缓存（自适应预算用），写侧完成后失效
        self._node_names: list[str] | None = None  # 实体名缓存（answerable 用），同上失效

    # ---- 预算 ----

    async def graph_nodes(self) -> int:
        """图里有多少个实体（缓存；读不到就回 0，退回固定默认预算）。"""
        if self._graph_nodes is None:
            try:
                nodes = await self.rag.chunk_entity_relation_graph.get_all_nodes()
                self._graph_nodes = len(nodes or [])
            except Exception as exc:  # noqa: BLE001 — 数不出来不该让检索挂掉
                logger.warning("读图规模失败（%s: %s），本次用固定默认预算", type(exc).__name__, exc)
                self._graph_nodes = 0
        return self._graph_nodes

    async def node_names(self) -> list[str]:
        """图里所有实体名（缓存）。读不到就给空表——但空表会让 answerable 误报 empty_graph，
        所以这一处失败必须大声说一次，不能静静当成「库是空的」。"""
        if self._node_names is None:
            try:
                nodes = await self.rag.chunk_entity_relation_graph.get_all_nodes() or []
                self._node_names = [
                    str(n.get("entity_id") or n.get("id") or "") for n in nodes
                ]
                self._node_names = [n for n in self._node_names if n]
            except Exception as exc:  # noqa: BLE001
                logger.warning("读实体名失败（%s: %s）", type(exc).__name__, exc)
                self._node_names = []
        return self._node_names

    # ---- memory.check_answerable ----

    async def check_answerable(self, query_text: str, top_k: int | None = None) -> dict:
        """这个库答得了这个问题吗？——**只读、零 LLM、可复算**。

        判据只有一条：问题里有没有字面出现的图内实体名（复用 `query._literal_names`，
        与 `memory.search` 的锚点层**是同一份代码**——两份判据迟早打架）。
        有锚点 = 能答；没有 = 答不了，但把向量本来会召回到谁列在 `recall_only` 里，
        供人分诊「是图里真没东西，还是问错了」。

        与 2026-11-22 f1 修复的对应关系：`search` 在没有字面锚点时交白卷，
        这个工具就是把同一个结论**提前、免费**地说出来——省掉一次检索（和一次 LLM 抽词）。

        `top_k` 只影响 `recall_only` 列几条，**不影响 answerable**：
        改 top_k 不能改变判据，否则它就是个隐形的相似度闸门。
        """
        text = str(query_text or "").strip()
        if not text:
            raise ValueError("query 不能为空：没有问句就没有可判断的对象")

        names = await self.node_names()
        nodes = await self.graph_nodes()
        if not names:
            return {
                "answerable": "no",
                "reason": "empty_graph",
                "anchors": [],
                "recall_only": [],
                "graph_nodes": nodes,
                "hint": "库里一个实体都没有：先用 memory.ingest 导入文档，再问。",
                "warnings": [],
                "version": API_VERSION,
            }

        anchors = _literal_names(text, names)
        recall_only: list[dict] = []
        warnings: list[str] = []
        if not anchors:
            # 只在没字面锚点时花这一次向量查询（只走 embedding，不调 LLM）
            try:
                rows = await self.rag.entities_vdb.query(
                    text, top_k=int(top_k or self.cfg.retrieval.hit_top_k)
                )
                for row in rows or []:
                    name = row.get("entity_name")
                    if name is None or str(name) not in names:
                        continue
                    recall_only.append({"name": str(name), "score": _score_of(row.get("distance"))})
            except Exception as exc:  # noqa: BLE001 — 向量库挂了不能翻转结论
                warnings.append(
                    f"向量库查询失败（{type(exc).__name__}）：recall_only 为空，"
                    "但本次结论只看字面锚点，不受影响。"
                )

        if anchors:
            return {
                "answerable": "yes",
                "reason": "anchors_found",
                "anchors": anchors,
                "recall_only": [],
                "graph_nodes": nodes,
                "hint": f"可以查：问题点名了图里已有的 {len(anchors)} 个实体，直接调 memory.search。",
                "warnings": warnings,
                "version": API_VERSION,
            }

        return {
            "answerable": "no",
            "reason": "no_anchor",
            "anchors": [],
            "recall_only": recall_only,
            "graph_nodes": nodes,
            "hint": (
                "问不到：问题里的实体一个也不在图里。要么换个库内实体的叫法，要么先 ingest 相关文档。"
                "recall_only 只是「话题最接近的候选」，不是证据。"
            ),
            "warnings": warnings,
            "version": API_VERSION,
        }

    # ---- memory.search ----

    async def search(
        self,
        context: dict,
        budget: dict | None = None,
        mode: str = "agent",
        caller: str | None = None,
    ) -> dict:
        if not isinstance(context, dict):
            raise ValueError("context 必须是对象（含 task / query / anchors_hint / recent）")
        if mode not in MODES:
            raise ValueError(f"mode 只能是 {sorted(MODES)}，收到 {mode!r}")

        task = str(context.get("task") or "").strip()
        if not task:
            # 证据位不能空着跑：task 就是证据源，缺了它分层只能靠猜
            raise ValueError(
                "context.task 必填——Agent 场景用它当证据源（对应人类面的「答案」），"
                "缺了它就没有证据层"
            )
        query_text = str(context.get("query") or "").strip()
        anchor_text = query_text or task
        nodes = await self.graph_nodes()
        adaptive = adaptive_context_tokens(nodes)
        explicit = isinstance(budget, dict) and budget.get("max_context_tokens") not in (None, "")
        b = resolve_budget(budget, self.cfg.retrieval, adaptive)

        if mode == "auto":
            mode = "agent" if anchor_text != task else "human"

        reasons: list[str] = []
        warnings: list[str] = []

        if mode == "agent" and anchor_text != task:
            # Agent 主路：锚点取 query，证据取 task，且不生成答案（省一次 LLM）
            result = await query(
                self.rag,
                anchor_text,
                budget=b.retrieval,
                anchor_text=anchor_text,
                evidence_text=task,
                generate_answer=False,
            )
            used_mode = "agent"
        else:
            if mode == "agent":
                reasons.append("texts_equal")
                warnings.append(
                    "context.query 缺省或与 context.task 相同：锚点与证据是同一段文本，"
                    "证据层会塌成空，所以已退回人类面语义（用生成答案当证据位）。"
                    "想要干净的 Agent 分层，请传一个更短的问题当 context.query。"
                )
            # 人类面语义：anchor=问题（或 query）、evidence=答案
            result = await query(self.rag, anchor_text, budget=b.retrieval)
            used_mode = "human"

        trace = result.trace or {}
        layers = trace.get("hit_layers") or {}
        anchor_mode = layers.get("anchor_mode")
        if anchor_mode == "vdb_error":
            reasons.append("vdb_error")
            warnings.append("向量库查询异常：本次不分层、不猜锚点，上下文原样交出（score=None）。")
        elif anchor_mode == "no_anchor":
            reasons.append("no_anchor")
            warnings.append("问题与任务文本里都没有字面实体名，也没有可用兜底锚点。")
        elif anchor_mode == "vector_fallback":
            reasons.append("vector_fallback")
            warnings.append(
                "问题里没有字面实体名：向量只按「话题相似」召回了几条候选，全都没进注入"
                "（它们不是证据）。候选及其分数在 trace.recall_only，要原文可用 chunk:<id> 取。"
            )

        entities = list(trace.get("entities", []))
        relationships = list(trace.get("relationships", []))
        chunks = list(trace.get("chunks", []))

        # M4 溯源标签：给命中项贴上「从文档抽的 / 人手工加的」与来源文档。
        # 读图失败不能让检索倒掉——拿不到就当 unknown，但要在 warnings 里说清。
        try:
            ent_prov = await for_entities(self.rag, [str(e.get("name") or "") for e in entities])
            rel_prov = await for_relations(
                self.rag, [(str(r.get("src") or ""), str(r.get("tgt") or "")) for r in relationships]
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("memory.search 溯源查询失败：%s: %s", type(exc).__name__, exc)
            ent_prov, rel_prov = {}, {}
            warnings.append(
                "溯源查询失败：本次 hits 的 origin 一律为 unknown，不代表这些内容没有来源。"
            )
        entities = [_with_provenance(e, ent_prov.get(str(e.get("name") or ""))) for e in entities]
        relationships = [
            _with_provenance(r, rel_prov.get(f"{r.get('src')}->{r.get('tgt')}"))
            for r in relationships
        ]

        # 块只在与命中实体/关系有来源交集时才进注入：
        # S7 那条不变量的反面案例——“话题相似但实体无关的不得算命中”；向量召回的块
        # （top_k）本来就不是命中，把整块原文塞进 agent 上下文就是拿预算买噪声。
        # 审计面不删：hits.chunks 仍列全，只是标上 linked。
        linked_chunks: set[str] = set()
        for p in list(ent_prov.values()) + list(rel_prov.values()):
            linked_chunks.update(p.chunk_ids)
        kept_chunks = [
            c for c in chunks if str(c.get("chunk_id") or "") in linked_chunks
        ]
        if not linked_chunks:
            # 溯源拿不到（块存储挂了 / 旧数据没记录）时不能把注入饿死，退回全量并说明
            kept_chunks = list(chunks)
        dropped = len(chunks) - len(kept_chunks)
        chunks = [
            {
                **c,
                "linked": (
                    None
                    if not linked_chunks
                    else str(c.get("chunk_id") or "") in linked_chunks
                ),
            }
            for c in chunks
        ]
        if dropped:
            warnings.append(
                f"{dropped} 块与命中实体没有来源交集，未进注入（话题相似 ≠ 实体相关）："
                "它们仍在 hits.chunks 里，既没丢也没算命中；要原文可用 chunk:<id> 调 memory.expand。"
            )

        # 「空注入」的判据：**有没有分层出来的证据**，而不是「上下文里有没有东西」。
        # 问题里没有图内实体时（no_anchor / vector_fallback），上下文是召回候选，不是证据；
        # 把它们当事实塞给 agent，就会出现「问火星殖民地氧气批发价，回一段成都仓储调度」
        # 这种事（2026-11-22 f1 考卷）。而 vdb_error 不在此列——那是故障降级，
        # 把原样的上下文交出去比什么都不给好，只是标明没分层。
        layered_evidence = bool(layers.get("anchors") or layers.get("cited"))
        no_evidence = anchor_mode in ("no_anchor", "vector_fallback")
        if result.trace_hit and (layered_evidence or not no_evidence):
            bundle = build_answer_context(
                entities, relationships, kept_chunks, b.max_context_tokens
            )
        elif result.trace_hit:
            bundle = ContextBundle()
            warnings.append(
                "问题里没有图内实体：answer_context 为空（交白卷），不拿话题相似的召回顶替证据。"
                "候选在 trace.recall_only，需要时可带 id 去取。"
            )
        else:
            bundle = ContextBundle()
            warnings.append("检索没有命中任何实体/关系：answer_context 为空，不会编造内容。")

        if bundle.spill_refs:
            reasons.append("budget_truncated")
            warnings.append(
                f"answer_context 只装下 {bundle.inline_count} 条 / {bundle.used_tokens} token"
                f"（预算 {b.max_context_tokens}）；另有 {len(bundle.spill_refs)} 条"
                f"（≈{bundle.spilled_tokens} token）没进注入，已放进 spill_refs，"
                "需要时用 memory.expand 取回——是溢出，不是丢弃。"
            )

        # evidence_empty：锚点有、证据一条都没有 —— 分层事实上只停在半路。
        # 不作 degraded（上下文本身是可靠的），但必须结构化暴露，不能只缴给 warnings。
        anchors_list = layers.get("anchors") or []
        cited_list = layers.get("cited") or []
        evidence_empty = bool(anchors_list) and not cited_list
        if evidence_empty and result.trace_hit:
            what = "context.task" if used_mode == "agent" else "生成答案"
            warnings.append(
                f"证据层未触发：{what} 里没有字面出现任何图实体名（cited 为空），"
                "当前 answer_context 只有锚点邻域。若这次任务确实涉及具体实体，"
                "在 task / query 里点名，证据层才会亮。"
            )

        reason = next((r for r in REASON_PRIORITY if r in reasons), None)
        if caller:
            logger.info("memory.search caller=%s mode=%s reason=%s", caller, used_mode, reason)

        return {
            "answer_context": bundle.text,
            "spill_refs": bundle.spill_refs,
            "hits": {
                "entities": entities,
                "relationships": relationships,
                "chunks": chunks,
            },
            "trace": {
                "anchors": layers.get("anchors", []),
                "cited": layers.get("cited", []),
                "paths": layers.get("paths", []),
                "disconnected": layers.get("disconnected", []),
                "recall_only": layers.get("recall_only", []),
                "unmatched_keywords": layers.get("unmatched_keywords", []),
                "anchor_mode": anchor_mode,
                "evidence_empty": evidence_empty,
                "budget_used": {
                    **b.as_dict(),
                    **bundle.budget_trace(),
                    # 自适应预算得看得见依据：图多大、这次预算从哪来的
                    "graph_nodes": nodes,
                    "context_tokens_source": "explicit" if explicit else "adaptive",
                },
                "retrieved": trace.get("retrieved"),
            },
            "degraded": bool(reasons),
            "reason": reason,
            "version": API_VERSION,
            "mode": used_mode,
            "warnings": warnings,
        }

    # ---- memory.expand ----

    async def expand(self, refs, max_tokens: int = DEFAULT_EXPAND_MAX_TOKENS) -> dict:
        """把 `spill_refs` 里的引用取回原文。

        引用是**无状态的**：`entity:张三` / `relation:张三->字节跳动` / `chunk:c123`
        直接指向图与块存储，不靠进程内缓存。所以 server 重启、换一次会话，引用照样能取——
        这比在内存里存一份 spill 内容实在（代价是只适用于“还在库里”的东西，被删就取不到，
        此时如实报 missing 而不是编）。
        """
        if isinstance(refs, str):
            refs = [refs]
        if not refs:
            raise ValueError("refs 不能为空")
        if len(refs) > MAX_EXPAND_ITEMS:
            raise ValueError(f"一次最多取 {MAX_EXPAND_ITEMS} 条，收到 {len(refs)}")
        cap = _int(max_tokens, DEFAULT_EXPAND_MAX_TOKENS)
        if cap < 1:
            raise ValueError(f"max_tokens 必须 ≥1，收到 {cap}")

        items: list[dict] = []
        missing: list[dict] = []
        pending: list[tuple[dict, dict]] = []  # (item, 原始图记录) —— 攒起来一次算溯源
        for raw in refs:
            ref = str(raw).strip()
            kind, _, key = ref.partition(":")
            text: str | None = None
            reason: str | None = None
            extra: dict = {}
            record: dict | None = None
            try:
                if kind == "entity":
                    node = await self.rag.chunk_entity_relation_graph.get_node(key)
                    if node:
                        text = _entity_text(key, node)
                        record = node
                    else:
                        reason = "图里没有这个实体（可能已删除或改名）"
                elif kind == "relation":
                    src, sep, tgt = key.partition("->")
                    if not sep:
                        reason = "关系引用应形如 relation:A->B"
                    else:
                        edge = await self.rag.chunk_entity_relation_graph.get_edge(src, tgt)
                        if edge:
                            text = _relation_text(src, tgt, edge)
                            record = edge
                        else:
                            reason = "图里没有这条关系（可能两端改名或边已删）"
                elif kind == "chunk":
                    row = await self.rag.text_chunks.get_by_id(key)
                    if row:
                        text = str(row.get("content") or "")
                        extra = _chunk_provenance(row)
                    else:
                        reason = "块存储里没有这个 chunk（所属文档可能被覆盖或删除）"
                else:
                    reason = "未知引用类型（只认 entity: / relation: / chunk:）"
            except Exception as exc:  # noqa: BLE001 — 取不到就说取不到，不矞着调用方
                reason = f"取回失败：{type(exc).__name__}: {exc}"

            if text is None:
                missing.append({"ref": ref, "reason": reason or "取不到"})
                continue
            tokens = estimate_tokens(text)
            truncated = tokens > cap
            if truncated:
                keep = max(1, int(len(text) * cap / max(tokens, 1)))
                text = text[:keep] + "…"
            items.append(
                {
                    "ref": ref,
                    "kind": kind,
                    "text": text,
                    "tokens": tokens,
                    "truncated": truncated,
                    **extra,
                }
            )
            if record is not None:
                pending.append((items[-1], record))

        # M4：取回的内容也带上来来源（读的是同一条图记录，与 /api/graph 不会两处各说一套）
        if pending:
            try:
                provs = await annotate(self.rag, [rec for _, rec in pending])
                for (item, _), p in zip(pending, provs):
                    item["origin"] = p.origin
                    item["provenance"] = p.as_dict()
            except Exception as exc:  # noqa: BLE001
                logger.warning("memory.expand 溯源查询失败：%s: %s", type(exc).__name__, exc)
                for item, _ in pending:
                    item["origin"] = ORIGIN_UNKNOWN
                    item["provenance"] = Provenance().as_dict()
        return {"items": items, "missing": missing, "version": API_VERSION}

    # ---- memory.ingest ----

    async def ingest(
        self,
        source: str,
        content: str,
        title: str | None = None,
        stable_id: str | None = None,
        origin: str = "extracted",
        wait: bool = False,
        memory_class: str | None = None,
        task_scoped: bool = False,
        supersedes: str | None = None,
        invalidates: str | None = None,
    ) -> dict:
        """写入记忆：默认异步（回 job_id 就走），`wait=True` 等到写完再回。

        设计文档里写的是 `async: true/false`——`async` 是 Python 关键字，当不了参数名，
        所以这里叫 `wait`，语义等价（`async: false` == `wait: true`）。
        实测一次抽取约 28s，异步优先是必须的。

        S12 的四个参数把「写入意图」说清楚（判定全部确定性，见 `write_policy.judge`）：
        - `memory_class` 四类之一：fact / repo / preference / procedure
        - `task_scoped`  一次性任务指令 → 不入库
        - `supersedes`   这条内容取代哪一条（标题或 doc_id）→ 旧的出图
        - `invalidates`  只让哪一条失效（不写新内容）
        """
        if source not in INGEST_SOURCES:
            raise ValueError(f"source 只能是 {sorted(INGEST_SOURCES)}，收到 {source!r}")
        if not str(content or "").strip():
            raise ValueError("content 不能为空（空文档会白跑一次 LLM 抽取）")

        raw_title = (title or stable_id or "").strip()
        request = WriteRequest(
            content=str(content),
            title=raw_title,
            source=source,
            origin=str(origin or "extracted"),
            memory_class=memory_class,
            task_scoped=bool(task_scoped),
            supersedes=str(supersedes or ""),
            invalidates=str(invalidates or ""),
        )
        # 判一次：全部查表，同一个请求必得同一个结论（除非账本变了）
        verdict = judge(request, self._ledger, scope=self.cfg.workspace, mode=self.cfg.write_policy.mode)

        if verdict.action in ("skip", "ask", "invalidate"):
            return await self._policy_outcome(verdict, request)

        job_id = f"job-{uuid.uuid4().hex[:12]}"
        doc_title = raw_title
        job = Job(job_id=job_id, doc_id=slugify(doc_title), origin=request.origin)
        job.warnings.extend(verdict.warnings)
        if job.origin != "extracted":
            job.warnings.append(
                f"origin={job.origin} 是「这段记忆从哪来」的文档级标签，当前只回显不落库；"
                "图上的节点/边溯源（extracted/manual）由 provenance 另行判定。"
            )
        self._register(job)
        self._remember(job, title=doc_title)  # 先落票据再干活：进程被杀也还知道这张票指向哪篇文档

        if wait:
            await self._run(job, doc_title, request.content, request=request, verdict=verdict)
            return self._with_policy(job, verdict)

        task = asyncio.create_task(
            self._run(job, doc_title, request.content, request=request, verdict=verdict)
        )
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return self._with_policy(job, verdict)

    # ---- S12 写入治理 ----

    def _with_policy(self, job: Job, verdict: Verdict) -> dict:
        """写入路径的回包：票据字段 + 判定结果（两份 warning 分开，不互相覆盖）。"""
        out = job.as_dict()
        out.update(verdict.as_dict())
        out["warnings"] = list(job.warnings)
        out["policy"] = {
            "rule": verdict.rule,
            "reason": verdict.reason,
            "warnings": list(verdict.warnings),
            "mode": verdict.mode,
            "targets": list(verdict.targets),
        }
        return out

    async def _policy_outcome(self, verdict: Verdict, request: WriteRequest) -> dict:
        """不写入的三种结果（skip / ask / invalidate）：回包形状与 job 保持同构，
        调用方不用为「没写」写一套分支。"""
        status = {"skip": "skipped", "ask": "needs_confirmation", "invalidate": "invalidated"}[
            verdict.action
        ]
        out = {
            "job_id": None,
            "doc_id": "",
            "origin": request.origin,
            "status": status,
            "progress": verdict.reason,
            "error": None,
            "result": None,
            "warnings": list(verdict.warnings),
            "version": API_VERSION,
        }
        out.update(verdict.as_dict())
        out["warnings"] = list(verdict.warnings)

        if verdict.action == "invalidate" and verdict.targets:
            deleted: list[str] = []
            for doc_id in verdict.targets:
                try:
                    await delete_document(self.rag, doc_id)
                except Exception as exc:  # noqa: BLE001 — 删不掉要如实说
                    out["warnings"].append(f"R4 删除 {doc_id} 失败：{type(exc).__name__}: {exc}")
                    continue
                async with _ledger_lock(self._ledger_path):
                    self._ledger.mark(doc_id, "invalidated")
                deleted.append(doc_id)
            self._graph_nodes = None
            self._node_names = None
            out["deleted"] = deleted
        return out

    async def ingest_status(self, job_id: str) -> dict:
        """查写入进度。两级来源：本进程票据 > 落盘票据 + LightRAG 的 `doc_status`。

        为什么要有第二级：MCP 是 stdio，**每个 agent 会话就是一个新进程**——job_id 靠内存活不过去。
        但活儿不会丢：LightRAG 对 pending/processing/parsing/analyzing 的文档会自动续跑，
        状态也落在磁盘上。所以查不到内存票不是「查无此人」，而是去库上照实回话。
        """
        jid = str(job_id)
        job = self._jobs.get(jid)
        if job is not None:
            out = job.as_dict()
            out["status_source"] = "process"
            return out

        record = _read_job_records(self._jobs_path).get(jid)
        if record is None:
            # 不报错：agent 拿到结构化答复比吃异常好；但要把「为什么会没有」说清楚
            return {
                "job_id": jid,
                "doc_id": "",
                "origin": "",
                "status": "unknown",
                "progress": "",
                "error": (
                    f"没有这个 job_id：本进程的任务表和落盘票据（{self._jobs_path.name}）里都没有。"
                    "票据只保最近的任务，更早的会被清；文档本身是否在库里，用 memory.search 查。"
                ),
                "result": None,
                "warnings": [],
                "status_source": "process+store",
            }

        doc_id = str(record.get("doc_id") or "")
        status, progress, error, result, raw = await self._doc_status_of(doc_id)
        return {
            "job_id": jid,
            "doc_id": doc_id,
            "origin": record.get("origin") or "",
            "status": status,
            "progress": progress,
            "error": error,
            "result": result,
            "doc_status": raw,
            "started_at": record.get("started_at") or "",
            "updated_at": record.get("updated_at") or "",
            "warnings": [
                "这张票不是本进程发出的：状态来自落盘票据 + LightRAG 的 doc_status（磁盘）。"
                "LightRAG 会给 pending/processing/parsing/analyzing 的文档自动续跑，"
                "所以 running 不等于卡住；真失败会回 failed 并带 error。"
            ],
            "status_source": "store",
        }

    async def _doc_status_of(
        self, doc_id: str
    ) -> tuple[str, str, str | None, dict | None, str]:
        """拿 doc_id 去库上看真状态：`(status, progress, error, result, 原始状态)`。"""
        if not doc_id:
            return "unknown", "", "票据里没有 doc_id（这次写入没走到建文档那一步）", None, ""
        try:
            row = await self.rag.doc_status.get_by_id(doc_id)
        except Exception as exc:  # noqa: BLE001 — 读不到要如实说，不能假装还在跑
            logger.warning("读 doc_status 失败：%s: %s", type(exc).__name__, exc)
            return "unknown", "", f"读库上 doc_status 失败：{type(exc).__name__}: {exc}", None, ""
        if not row:
            return (
                "unknown",
                "库上没有这个 doc_id 的记录",
                "文档不在 doc_status 里：可能写入还没开始、已被删除，或票据早于库存在。",
                None,
                "",
            )
        if not isinstance(row, dict):
            row = getattr(row, "__dict__", {}) or {}
        # 盘上读回来是字符串，进程内刚写完是 `DocStatus` 枚举——两种形态都得认。
        status_value = row.get("status")
        raw = str(getattr(status_value, "value", None) or status_value or "")
        status, progress = DOC_STATUS_TO_JOB.get(raw, ("unknown", f"未知的文档状态：{raw!r}"))
        error = None
        if status == "error":
            error = str(row.get("error_msg") or "") or "写入失败（库上没有给出原因）"
        result = None
        if status == "done":
            result = {
                "doc_id": doc_id,
                "created": None,  # 库里只有状态，分不出「新建」还是「覆盖」
                "file_path": row.get("file_path") or doc_id,
                "content_length": int(row.get("content_length") or 0),
                "entity_count": None,  # 要算得扫图，这个工具不干重活
                "relation_count": None,
                "chunks": len(row.get("chunks_list") or []),
            }
        return status, progress, error, result, raw

    # ---- 内部 ----

    def _remember(self, job: Job, *, title: str | None = None) -> None:
        """把票据落盘（job_id → doc_id 等）。写盘失败只记日志：记忆写入不能因为一本账写不进去就崩。"""
        try:
            records = _read_job_records(self._jobs_path)
            old = records.get(job.job_id) or {}
            records[job.job_id] = {
                "job_id": job.job_id,
                "doc_id": job.doc_id,
                "title": title if title is not None else old.get("title", ""),
                "origin": job.origin,
                "status": job.status,
                "started_at": old.get("started_at") or _now(),
                "updated_at": _now(),
            }
            _trim_job_records(records)
            _write_job_records(self._jobs_path, records)
        except Exception as exc:  # noqa: BLE001
            logger.warning("任务票据落盘失败（不影响本次写入）：%s: %s", type(exc).__name__, exc)

    def _register(self, job: Job) -> None:
        self._jobs[job.job_id] = job
        if len(self._jobs) > JOB_RETENTION:
            for old in list(self._jobs.values()):
                if old.status in ("done", "error"):
                    self._jobs.pop(old.job_id, None)
                    break

    async def _record_write(
        self,
        doc_id: str,
        title: str,
        request: WriteRequest,
        verdict: Verdict,
        job: Job,
    ) -> None:
        """写入成功后登记账本。落盘失败只告警：治理是辅助，不能拦住业务写入。"""
        if verdict.mode == "off":  # 逃生门：off 时连账都不记（E10）
            return
        record = build_record(
            doc_id=doc_id,
            title=title,
            request=request,
            verdict=verdict,
            created_at=_now(),
        )
        async with _ledger_lock(self._ledger_path):
            ok = self._ledger.commit(record)
        if not ok:
            job.warnings.append(
                "写入账本没能落盘（不影响本次写入，但下次的等价/取代判断会看不到这一条）"
            )

    async def _run(
        self,
        job: Job,
        title: str,
        content: str,
        *,
        request: WriteRequest | None = None,
        verdict: Verdict | None = None,
    ) -> None:
        job.status = "running"
        job.progress = "抽取实体/关系并写图（LightRAG ainsert）"
        targets = [t for t in (verdict.targets if verdict else []) if t != job.doc_id]
        if verdict and verdict.action == "supersede" and job.doc_id in verdict.targets:
            # 取代自己和要写的是同一篇（同标题）：那就是覆盖更新，交给 upsert 的先删后插
            job.warnings.append("取代目标是同名文档，按覆盖更新处理（先删后插，doc_id 不变）")
        try:
            # 取代：先把旧的请出图。删不掉就不写新的——两套说法并存正是要治的病
            for doc_id in targets:
                await delete_document(self.rag, doc_id)
                async with _ledger_lock(self._ledger_path):
                    self._ledger.mark(doc_id, "superseded", superseded_by=job.doc_id)

            result = await upsert_document(self.rag, title, content)
            job.result = {
                "doc_id": result.doc_id,
                "created": result.created,
                "entity_count": result.entity_count,
                "relation_count": result.relation_count,
            }
            if request is not None and verdict is not None:
                await self._record_write(result.doc_id, title, request, verdict, job)
            self._graph_nodes = None  # 图变了，自适应预算的档位得重算
            self._node_names = None  # 同上：新实体进了图，answerable 的名单也跟着变
            job.status = "done"
            job.progress = "完成"
        except Exception as exc:  # noqa: BLE001 — 任务失败要如实回给调用方，不回滚也不假装成功
            job.status = "error"
            job.progress = "失败"
            job.error = f"{type(exc).__name__}: {exc}"
            logger.exception("memory.ingest 失败 job=%s", job.job_id)
        finally:
            # 收尾状态也告诉票据：下次重启查这张票时，能区分「当时跑完了」和「跑到一半被杀」
            self._remember(job)

"""M5 触发器：三钩子 + 一兜底，住在 harness 状态机里（不是编排层）。

## 触发器 ≠ 判据

|  | 触发器 | 判据 |
| --- | --- | --- |
| 回答什么 | **要不要查** | **查到什么算数** |
| 能否用廉价启发式 | ✅ 能 | ❌ 不能（必须可复算） |

「阈值是运气不是判据」针对的是判据。触发器是**调度**：误触发只多花一次查询，
漏触发只是维持现状。所以这里可以便宜。分工立好：**触发器随便便宜，判据必须严格。**

## 四个口子

| 钩子 | 时机 | 锚（query 位） | 证据（task 位） |
| --- | --- | --- | --- |
| **H1 起手查** | Plan 入口 | 任务里探到的实体名 | 任务描述 |
| **H2 卡壳查** | 报错 / 重试 | 错误信息里探到的实体名 | 错误 + 上下文 |
| **H3 回想查** | 上下文命中图实体时 | 命中实体名 | 当前上下文 |
| **H0 显式点名** | 随时 | 实体名；没有就点名原文 | 点名文本 |

自动的只有 H1/H2/H3；H0 是**逃生口**，不占总闸（用户点名必须响应）。

自动钩子探不到实体就**不查**，只记一笔 `skipped="no_entity"`。这不是懒：
M1 约定下 query 与 task 相等会让证据层塌成空、退化成人类面语义（**白花一次 LLM 生成答案**），
拿这个去赌向量相似度是把钱花在噪声上。探不到实体就说明「这段文本里没有任何图上认得的东西」，
漏查的代价只是少一次助攻，H0 随时可补。

## H3 的精髓：零成本探针

「似曾相识」= 当前上下文里**字面命中**图上已有的实体名。不走 embedding、不调 LLM，
命中即命中（无阈值抖动）。盲区是「语义相关但字面上不共享实体名」——那会漏查，
代价是少一次助攻而不是错误，旁边还有 H1/H2/H0 兜底。

## 总闸

自动查询上限 `K`（默认 5）。每次真正发起 `memory.search` 才扣一格；被拦下 /
探针不亮不算「查过」。触发事件一律入 `events()`，包括被拦的那些——
「这次为什么没想起」必须和「这次为什么想起」一样看得见。
"""

from __future__ import annotations

import json
import logging
import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

logger = logging.getLogger(__name__)

AUTONOMOUS_LIMIT = 5
"""会话内自动查询上限 K。起始经验值，不是判据；H0 不受它限制。"""

HOOK_NAMES = {
    "H0": "显式点名",
    "H1": "起手查",
    "H2": "卡壳查",
    "H3": "回想查",
}

SHORT_ANCHOR_CHARS = 80
"""没有实体可当锚时，退而取文本首句当锚；太长会把锚点稀释掉。"""

H3_SCAN_CHARS = 4000
"""H3 只扫上下文前 N 字：尾部通常是离题的闲聊，扫它只会制造误触发。"""

H3_MAX_ENTITIES = 8
"""一次最多拿几个实体当锚。多了锚点就散了（判据那侧的锚点本来就不该是一大堆）。"""


# ---------------------------------------------------------------- 总闸


@dataclass
class SessionGate:
    """会话总闸：管「查几次」。与每次调用的 `budget`（管「每次查多重」）互不替代。"""

    limit: int = AUTONOMOUS_LIMIT
    used: int = 0

    def __post_init__(self) -> None:
        if self.limit < 0:
            raise ValueError(f"总闸 K 不能为负，收到 {self.limit}")

    @property
    def left(self) -> int:
        return max(0, self.limit - self.used)

    def take(self) -> bool:
        """取一格。取不到返回 False（不是异常——被拦下是正常路径）。"""
        if self.used >= self.limit:
            return False
        self.used += 1
        return True


# ---------------------------------------------------------------- 实体探针


class EntityProbe:
    """图实体名探针：字符级精确匹配，O(文本长度) 量级，不建索引也能用。

    实现取巧但有效：按首字分桶，桶内按名字长度降序——这样同一位置优先吃最长的名字
    （图里同时有「张三」和「张三丰」时，命中后者而不是把前三个字切走），
    命中后跳过该名字的长度，避免重叠切片。
    """

    def __init__(self, names: list[str] | None = None, scan_chars: int = H3_SCAN_CHARS):
        self.scan_chars = scan_chars
        self._buckets: dict[str, tuple[str, ...]] = {}
        self.replace(names or [])

    # ---- 载入 ----

    def replace(self, names: list[str]) -> None:
        buckets: dict[str, list[str]] = {}
        for raw in names:
            name = str(raw or "").strip()
            if not name:
                continue
            buckets.setdefault(name[0], []).append(name)
        self._buckets = {
            ch: tuple(sorted(set(v), key=len, reverse=True)) for ch, v in buckets.items()
        }

    @property
    def size(self) -> int:
        return sum(len(v) for v in self._buckets.values())

    async def refresh(self, rag) -> int:
        """会话启动时载入一次图节点名（之后靠 `replace()` 增量维护）。"""
        nodes = await rag.chunk_entity_relation_graph.get_all_nodes()
        names = []
        for n in nodes:
            name = str(n.get("entity_id") or n.get("id") or "").strip()
            if name:
                names.append(name)
        self.replace(names)
        return self.size

    # ---- 匹配 ----

    def match(self, text: str, limit: int = H3_MAX_ENTITIES) -> list[str]:
        """返回按出现顺序、去重后的实体名（最多 `limit` 个）。"""
        s = str(text or "")[: self.scan_chars]
        if not s or not self._buckets or limit <= 0:
            return []
        hits: list[str] = []
        i = 0
        n = len(s)
        while i < n:
            matched = None
            for name in self._buckets.get(s[i], ()):
                if s.startswith(name, i):
                    matched = name
                    break
            if matched:
                if matched not in hits:
                    hits.append(matched)
                    if len(hits) >= limit:
                        break
                i += len(matched)
            else:
                i += 1
        return hits


# ---------------------------------------------------------------- 触发事件


@dataclass
class TriggerEvent:
    """一次触发尝试的完整记录。「没查」也要有记录，否则触发器就成了新的黑箱。"""

    hook: str
    phase: str
    anchor: str = ""
    entities: list[str] = field(default_factory=list)
    queried: bool = False
    skipped: str | None = None  # gate_exhausted | no_entity
    hit: bool | None = None
    degraded: bool | None = None
    reason: str | None = None
    gate_left: int | None = None
    exempt: bool = False
    shadow: bool = False
    context_tokens: int | None = None
    spill: int | None = None

    def as_dict(self) -> dict:
        return {
            "hook": self.hook,
            "hook_name": HOOK_NAMES.get(self.hook, self.hook),
            "phase": self.phase,
            "anchor": self.anchor,
            "entities": list(self.entities),
            "queried": self.queried,
            "skipped": self.skipped,
            "hit": self.hit,
            "degraded": self.degraded,
            "reason": self.reason,
            "gate_left": self.gate_left,
            "exempt": self.exempt,
            "shadow": self.shadow,
            "context_tokens": self.context_tokens,
            "spill": self.spill,
        }


@dataclass
class TriggerOutcome:
    event: TriggerEvent
    result: dict | None = None

    def as_dict(self) -> dict:
        return {"trigger": self.event.as_dict(), "result": self.result}


def short_anchor(text: str, limit: int = SHORT_ANCHOR_CHARS) -> str:
    """压成一句短锚：折叠空白、取首个句子、超长截断。"""
    collapsed = " ".join(str(text or "").split())
    for sep in ("。", "！", "？", "；", "\n"):
        idx = collapsed.find(sep)
        if 0 < idx < limit:
            return collapsed[: idx + 1]
    return collapsed[:limit]


# ---------------------------------------------------------------- 决策日志


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class TriggerLog:
    """触发决策的追加日志（JSONL，一行一次触发）。

    **只记录，不判断**：这里没有阈值、没有建议 K 值，写进去的就是当时发生了什么。
    日志不在关键路径上：任何异常都被吞掉并降级成一条 warning——
    记忆查挂了已经够糟，不该再因为一行记录把正在干的活带崩。
    """

    def __init__(self, path: str | Path | None = None):
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        self.failures = 0

    @property
    def enabled(self) -> bool:
        return self.path is not None

    def append(self, event: TriggerEvent, session: str | None = None) -> bool:
        """追加一行。返回是否真写下去了（关掉日志时恒 False，不是错误）。"""
        if self.path is None:
            return False
        line = {"ts": _now_iso(), "session": session or "", **event.as_dict()}
        try:
            with self._lock:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                with self.path.open("a", encoding="utf-8") as fh:
                    fh.write(json.dumps(line, ensure_ascii=False) + "\n")
            return True
        except Exception as exc:  # noqa: BLE001 — 一条日志不值得一次崩溃
            self.failures += 1
            logger.warning(
                "触发日志写盘失败（%s: %s），本次丢弃这一行", type(exc).__name__, exc
            )
            return False

    @staticmethod
    def read(path: str | Path) -> list[dict]:
        """读回日志。坏行跳过——半行只在写一半就崩时出现，不该让整份日志读不出来。"""
        rows: list[dict] = []
        p = Path(path)
        if not p.is_file():
            return rows
        for raw in p.read_text(encoding="utf-8", errors="replace").splitlines():
            raw = raw.strip()
            if not raw:
                continue
            try:
                obj = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                rows.append(obj)
        return rows


def summarize(records: list[dict]) -> dict:
    """把日志行换成计数。**纯函数**：不读文件、不看时钟、不判好坏。

    `hit_rate` 的分母是**真发起查询**的次数（不是触发次数）：探不到实体、被总闸拦下
    的那几次不该拉低命中率。一次都没查就记 `null` 而不是 0——0 会被读成「查了但全没中」。
    """
    by_hook: dict[str, dict] = {}
    sessions: set[str] = set()
    for rec in records:
        if not isinstance(rec, dict):
            continue
        hook = str(rec.get("hook") or "?")
        slot = by_hook.setdefault(
            hook,
            {
                "fires": 0,
                "queried": 0,
                "hit": 0,
                "skipped": {"no_entity": 0, "gate_exhausted": 0},
                "errors": 0,
                "shadowed": 0,
                "would_inject": 0,
                "tokens_total": 0,
                "tokens_n": 0,
            },
        )
        slot["fires"] += 1
        session = str(rec.get("session") or "")
        if session:
            sessions.add(session)
        skipped = rec.get("skipped")
        if skipped:
            key = str(skipped)
            slot["skipped"][key] = slot["skipped"].get(key, 0) + 1
        queried = bool(rec.get("queried"))
        if queried:
            slot["queried"] += 1
        shadow = bool(rec.get("shadow"))
        if shadow:
            slot["shadowed"] += 1
        if rec.get("hit"):
            slot["hit"] += 1
            if shadow:
                slot["would_inject"] += 1
        if str(rec.get("reason") or "").startswith("search_error"):
            slot["errors"] += 1
        tokens = rec.get("context_tokens")
        if queried and isinstance(tokens, int):
            slot["tokens_total"] += tokens
            slot["tokens_n"] += 1

    hooks_out: dict[str, dict] = {}
    for hook, slot in sorted(by_hook.items()):
        queried = slot["queried"]
        hooks_out[hook] = {
            "fires": slot["fires"],
            "queried": queried,
            "hit": slot["hit"],
            "hit_rate": round(slot["hit"] / queried, 3) if queried else None,
            "skipped": dict(slot["skipped"]),
            "errors": slot["errors"],
            "shadowed": slot["shadowed"],
            "would_inject": slot["would_inject"],
            "context_tokens_avg": (
                round(slot["tokens_total"] / slot["tokens_n"], 1) if slot["tokens_n"] else None
            ),
        }
    return {"total": sum(h["fires"] for h in hooks_out.values()), "sessions": len(sessions), "by_hook": hooks_out}


# ---------------------------------------------------------------- 引擎


class TriggerEngine:
    """harness 侧的四钩子实现。检索走注入的 `search`（生产是 `MemoryTools.search`）。

    不 import mcp：触发器是纯调度逻辑，谁承载都行（最小 Python runner / cc-weixin / 别的）。
    """

    def __init__(
        self,
        search,
        probe: EntityProbe | None = None,
        gate: SessionGate | None = None,
        budget: dict | None = None,
        shadow: bool = False,
        log: TriggerLog | None = None,
        session: str | None = None,
    ):
        self._search = search
        self.probe = probe if probe is not None else EntityProbe()
        self.gate = gate if gate is not None else SessionGate()
        self.budget = budget
        self.shadow = shadow
        self.log = log if log is not None else TriggerLog(None)
        self.session = session or uuid.uuid4().hex[:8]
        self.events: list[TriggerEvent] = []

    # ---- 四个口子 ----

    async def on_plan(self, task: str) -> TriggerOutcome:
        """H1 起手查：任务边界清晰、频率低、价值高——「开干之前先想起」。"""
        return await self._fire("H1", "plan", task, task, require_entity=True)

    async def on_stuck(self, error: str, context: str = "") -> TriggerOutcome:
        """H2 卡壳查：价值最高——「上次这个坑是这么填的」。"""
        evidence = f"{error}\n{context}".strip() if context else str(error)
        return await self._fire("H2", "stuck", str(error), evidence, require_entity=True)

    async def on_context(self, text: str) -> TriggerOutcome:
        """H3 回想查：只在探针命中图实体时才查，不做周期性主动扫描。"""
        return await self._fire("H3", "context", text, text, require_entity=True)

    async def on_named(self, query: str, task: str | None = None) -> TriggerOutcome:
        """H0 显式点名：逃生口，不占总闸。"""
        return await self._fire("H0", "named", query, task or query, exempt=True)

    # ---- 观测 ----

    def trace(self) -> list[dict]:
        return [e.as_dict() for e in self.events]

    def reset(self, new_session: bool = True) -> None:
        """新的会话 / 新的任务段：总闸重开、事件清空（探针保留，图没变就不用重载）。

        `new_session=True` 时换一个会话号——日志里的行才能按会话分开数。
        """
        self.events.clear()
        self.gate.used = 0
        if new_session:
            self.session = uuid.uuid4().hex[:8]

    def summarize(self) -> dict:
        """给当前事件算一遍计数（与落盘日志同一份 `summarize`，避免两套口径）。"""
        return summarize([e.as_dict() for e in self.events])

    # ---- 内部 ----

    def _record(self, event: TriggerEvent) -> None:
        """一处落两处：内存事件 + 落盘日志。日志失败不影响内存。"""
        self.events.append(event)
        self.log.append(event, self.session)

    async def _fire(
        self,
        hook: str,
        phase: str,
        anchor_text: str,
        evidence_text: str,
        exempt: bool = False,
        require_entity: bool = False,
    ) -> TriggerOutcome:
        entities = self.probe.match(evidence_text)
        anchor = " ".join(entities) if entities else short_anchor(anchor_text)
        event = TriggerEvent(
            hook=hook,
            phase=phase,
            anchor=anchor,
            entities=entities,
            exempt=exempt,
            shadow=self.shadow,
            gate_left=self.gate.left,
        )

        if require_entity and not entities:
            # 自动钩子探不到实体就不查（H3 的定义本来就是这样，H1/H2 同理）：
            # query 与 task 相等会触发 texts_equal 退化 → 白花一次 LLM 生成答案。
            event.skipped = "no_entity"
            self._record(event)
            return TriggerOutcome(event)

        if not exempt and not self.gate.take():
            event.skipped = "gate_exhausted"
            event.gate_left = self.gate.left
            self._record(event)
            return TriggerOutcome(event)

        event.queried = True
        event.gate_left = self.gate.left
        try:
            result = await self._search(
                {"query": anchor, "task": evidence_text}, self.budget
            )
        except Exception as exc:  # noqa: BLE001 — 记忆查挂了不该带崩正在干的活
            logger.warning("触发查询失败 hook=%s：%s: %s", hook, type(exc).__name__, exc)
            event.reason = f"search_error:{type(exc).__name__}"
            event.hit = False
            self._record(event)
            return TriggerOutcome(event, None)

        event.hit = bool(result.get("answer_context"))
        event.degraded = result.get("degraded")
        event.reason = result.get("reason")
        used = (result.get("trace") or {}).get("budget_used") or {}
        event.context_tokens = used.get("context_used")
        event.spill = used.get("context_spilled")
        self._record(event)
        # 影子模式：照算、照记，但不把结果交出去——注入这件事由调用方决定，
        # 这里只负责让它在没有结果的情况下也能观察到「本来会注入什么」。
        return TriggerOutcome(event, None if self.shadow else result)

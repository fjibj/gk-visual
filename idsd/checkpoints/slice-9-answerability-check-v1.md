# Checkpoint: slice-9-answerability-check v1

> 2026-12-03 · 「这个库答不答得了？」—— 只读、零 LLM、可复算的主动判断。
> 来源：2026-12-03 四篇外部拆解分诊（NVIDIA auto-ontology 的 `check_answerable` 借件）。

## 完成情况

核心结论：**能答率这件事，不该靠「查一次看看」来回答。** 新增 `MemoryTools.check_answerable`，
判据只有一条——问题里有没有**字面出现的图内实体名**，复用 `query._literal_names`，
与 `memory.search` 的锚点层**是同一份代码**。零 LLM（只可能花一次 embedding），
因此与「检索类考卷要真 LLM」的依赖彻底解耦。

1. **Intent / Expectations**：`idsd/intents/slice-9-answerability-check/{intent,expectations}.md`，
   成功判据一句话：「`check_answerable` 说能答 ⟺ `memory.search` 的 `answer_context` 非空」。
2. **实现**（`graphkb/memory_api.py`）：`node_names()` 实体名缓存（写侧完成后置 `None`）、
   `_score_of()`、`check_answerable(query_text, top_k=None)` → `answerable / reason / anchors /
   recall_only / graph_nodes / hint / warnings / version`；`reason` 三值
   `empty_graph` / `anchors_found` / `no_anchor`。
3. **两个入口**：MCP 工具 `memory.check_answerable`（`graphkb/mcp_server.py`，工具数 4→5）+
   判卷机端点 `POST /api/_test/check_answerable`（`graphkb/testing.py`，`GKB_TEST_MODE` 才挂载）。
4. **pytest**：`tests/test_mcp.py` 新增 8 条，覆盖 E1–E7。
5. **holdout**：`holdout/scenarios/{success/s9-answerable-yes, failure/s9-answerable-no-blank,
   boundary/s9-answerable-input-guards}.md`，共 9 个 check（文件名统一 `s9-` 前缀，
   可用 `--slice=s9` 单跑整片）。

### 预期覆盖面（E1–E7）

| 期望 | 内容 | 落点 | 状态 |
|------|------|------|------|
| E1 | 有字面锚点 → `yes / anchors_found`，且**不产出** `answer_context` | pytest + holdout success | ✅ |
| E2 | 长名优先，不把 `北京中关村` 切成两个锚点 | pytest + holdout boundary | ✅ |
| E3 | 与 `memory.search` 同结论（yes ⟹ 有注入，no ⟺ 空注入） | pytest（假图，离线） | ✅ 离线 |
| E3' | 同上，真栈 + 真夹具 | holdout success/failure 的第二条 | ⛔ **上游不可用，待补** |
| E4 | 答不了时列出 `recall_only` 候选（分诊，不当证据） | pytest + holdout failure | ✅ |
| E5 | `empty_graph` ≠ `no_anchor` | pytest | ✅ |
| E6 | 空/空白问题抛 `ValueError`（端点 400） | pytest + holdout boundary | ✅ |
| E7 | 零 LLM（假图的 `aquery` 一被调用就断言失败） | pytest | ✅ |

### 判卷结果

- pytest：`pytest -q -m "not slow"` → **217 passed, 2 deselected**（原 209 + 新 8）。
- holdout `s9-answerable-obs2`（`--observe --slice=s9`）：**9 check 中 7 绿 / 2 红**。
  红的两条都是「同一条问题的 `memory.search` 对比」（E3'），原因是**LLM 上游连不上**：
  `502 {"detail":"上游不可用（ConnectError）: All connection attempts failed"}`。

### 环境阻塞（不是实现缺陷）
`http://100.93.77.107:9001`（Tailscale → GPUStack，qwen3.8-27b）此刻**端口不通**：

- `tailscale ping` 有 pong（节点在，走 DERP(tok) 中继，无直连）；
- `TCP connect 9001` 20s 超时，`GET /v1/models` 21s 失败。

影响面：所有要 LLM 抽取关键词的检索类考卷（`s7-memory-search-*`、`f1`、以及 S9 的两条 E3'）。
**`check_answerable` 本身不受影响**——这恰好反向证明了 S9 的前提：判断「能不能答」不必先花钱调模型。

## 附属修正（CI #31 红）：lightrag-hku 1.5.8 闸门

同一批提交 `2b2e4f7` 在 CI 上 py3.12 红、py3.10 绿。查日志后定因：**同一条 pin 两边解析到
不同版本**——`lightrag-hku 1.5.8`（2026-11-23 发布）声明 `requires_python >=3.11`，
所以 py3.10 退回 1.5.7，py3.12 拿到 1.5.8。总共 18 条连锁红，头一条是
`tests/test_rag_guard.py::test_single_instance_reads_its_own_chunks`（`VectorStorageEmptyError`），
其后全部是 `SharedNamespaceBackingConflictError`（首条失败后 namespace 没释放）。

处置：`pyproject.toml` 钉 `lightrag-hku[api]>=1.5.6,<1.5.8`（`f11c5b9`，CI #32 双绿），
适配另开票（backlog 26，含夹具要补 mock 向量、测试要 `finally` 释放 namespace、
`reset_rag` 要不要把新异常翻成 degraded）。

## 诚实交代（缺口 / 风险）

1. **E3' 未经真栈验证**。离线等价性（假图）成立，但真栈上「`yes` 却查回白卷」这种分叉尚未实测。
   上游恢复后必须补跑 `--slice=s9` 与全量 observe。
2. **`top_k` 的边界只做了正例**。`$length: 1` 是对实现契约的断言（`top_k=N` 截到 N 条），
   第一轮误写成对数组用 `$lte`（操作符错，不是实现错）。
3. **`recall_only` 的语义仍是「话题最接近」**，不是证据。工具在 `hint` 里明写，但调用方
   （agent）会不会误读，取决于它读不读 hint——这正是 S12「写入治理」之后要管的
   「读侧克制」问题。
4. **`answerable` 是二值，不给「能答多少」**。若要统计「能答率」，那是另一个切片（backlog 待定）。

## 提交链

待提交（与 2026-11-22 的 f1 空注入修复、S9 首批、12-03 分诊笔记同批）。

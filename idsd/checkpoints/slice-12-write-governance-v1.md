# Checkpoint: slice-12-write-governance v1

> 2026-12-03 · 记忆四类边界 + 写入治理六条 · **规则预算 +1**（用户明示「按六条做」，S10 排到下个周期）。

## 完成情况

核心结论：**写入口不能照单全收。** 三个病根各自有对应的规则：

| 病 | 现在怎么治 |
|---|---|
| 同一段话反复写，图里堆近似重复实体 | R2 等价不改：归一后同签名同类型同范围 → 跳过，不产生第二篇文档 |
| 改了主意没有表达方式，新旧结论在检索里打架 | R3 细化则取代 / R4 失效则删除：旧的出图，账本记谁取代了谁 |
| 调试废话也进图，被当成证据召回 | R5 一次性不入库：`task_scoped=true` 不写、账本不动 |
| 分不清「这是这个项目的」还是「这是我的习惯」 | 四类边界 × 共享范围，两个正交字段 |

1. **`graphkb/write_policy.py`**（新）：
   - `normalize_text()`：NFKC → 空白折叠 → **删掉紧挨汉字的空格**（`张三 在字节` = `张三在字节`）
     → 去首尾与句末标点。英文保留单空格（否则 `New York` 会和 `NewYork` 撞签名）。
   - `signature()`：sha256 前 16 位，跨进程稳定。
   - `judge(request, ledger, scope, mode)`：六条按固定顺序判（R5 → R6 → R4 → R3 → R2 → R1 → 写），
     第一条命中即停。**纯查表，零 LLM。**
   - `Ledger`：`memory_ledger*.json`，原子写（tmp + replace），坏文件按空表、坏记录跳过、
     写失败只告警。
2. **`MemoryTools.ingest`** 四个新参数：`memory_class / task_scoped / supersedes / invalidates`。
   回包多一个 `action`（`write`/`supersede`/`skip`/`invalidate`/`ask`）——**「没写」也是结论**，
   而且回包形状与 job 同构，调用方不用为没写的情况另写一套分支。
3. **取代与失效真的动图**：`_run` 里先 `delete_document(target)` 再 `upsert`；删不掉就不写新的
   （两套说法并存正是要治的病）。失效路径删完就返回，不写新内容。
4. **配置**：`GKB_WRITE_POLICY=enforce|off`（默认 enforce）。`off` 是逃生门：不判、不记账。
5. **CLI**：`graphkb ledger [path] [--status active|superseded|invalidated]`，按类型/状态出计数。
6. **判卷机端点**：`POST /api/_test/write_policy`（与 `ingest` 同一份 `judge()` 和同一本账本），
   `commit=true` 只把「写成功了」记进账本、**不碰图**——六条规则因此可以全离线验。

### 期望覆盖（E1–E12）

| 期望 | 内容 | 落点 | 状态 |
|------|------|------|------|
| E1 | 四类边界两字段正交 | pytest（`test_class_and_scope_are_two_orthogonal_fields`） | ✅ |
| E2 | R1 未声明要告警、词表外要拒 | pytest（3 条）+ holdout（400 / warning） | ✅ |
| E3 | R2 等价不改，归一规则明确 | pytest（4 条）+ holdout | ✅ |
| E4 | R3 取代：目标出图、账本翻转 | pytest（2 条）+ holdout | ✅ |
| E5 | R4 失效：只删点名那条 | pytest（2 条）+ holdout | ✅ |
| E6 | R5 一次性不入库 | pytest（2 条）+ holdout | ✅ |
| E7 | R6 先问不写 | pytest + holdout | ✅ |
| E8 | 判定顺序固定 | pytest + holdout（R5 压过 R4、压过 R6） | ✅ |
| E9 | 账本可容错、按 workspace 分文件 | pytest（3 条） | ✅ |
| E10 | `off` 逃生门真能关 | pytest（1 条） | ✅ |
| E11 | 真 `ingest` 接线（写入/取代/失效/跳过） | pytest（6 条） | ✅ |
| E12 | 真栈上写两次只落一篇（需 LLM） | — | ⛔ **待上游** |

### 判卷结果

- pytest：`-m "not slow"` → **260 passed, 2 deselected**（原 229 + 新 31）。
- holdout `s12-write-governance-obs`（`--observe --slice=s12`）：**3 场景 17/17 check 全绿**，
  零 LLM。3 条 property 仍因 `/memory_search` 需要关键词抽取而 502（上游不通，与 S9 同因）。
- `compileall` OK。

## 判卷过程中被自己的考卷抓到的两处

1. **`ledger_status` 全是 `"None"`**：`Ledger.read()` 用 `doc_id` 当字典键、值里不再重复存
   `doc_id`，端点却从值里取 → 于是导出的映射键成了 `None`。修法：`records()` 补回 `doc_id`。
   *这是真缺陷，不是考题错*——任何按 `records()` 导出的视图都会踩到。
2. **`ledger_cleared: 1` 判不过**：原以为要单独清账本，实际上 `reset_rag` 的 `_wipe_dir` 已经把
   `working_dir` 整个清空，账本就住在那里。于是把我加的那段「额外清账本」删了（冗余代码配错误
   理由比没有更糟），并把考题改成**验性质**：重置后同样的内容能重新进来。

## 诚实交代（缺口 / 风险）

1. **去重不保证绝对唯一**：判断发生在写入之前，两个几乎同时抵达的等价写入可能都过闸。
   进程内锁只保证「账本不被互相覆盖」。已在 intent 里写成已知边界，没有假装它不存在。
2. **「等价」「细化」「过时」的判断权在调用方**。系统不猜意图——这是设计，不是能力不足：
   一旦交给模型判，同一个请求两次可能两个结论，可复算就没了。代价是调用方要显式声明
   `supersedes` / `invalidates`；哪天不想声明，就得接受图里两套说法并存。
3. **「张三在字节」与「张三就职于字节」明确规定不判**——那是叫法差异，归 S10 别名层。
   换句话说：这一片治「同一段话写两次」，不治「同一个意思换个说法」。
4. **`memory_class` 只落账本，不进图**。图上的节点/边没有内容类型字段，`/api/graph` 也看不到。
   要让检索按类型分层得先有写入侧的批量回填，那是下一片的事。
5. **`off` 模式不记账**，所以关掉再打开会有一段时间的记忆不在册——等价判断对这些是盲的。
   逃生门的代价，写在这里而不是让人自己发现。
6. **MCP 面只加了参数，没改调用约定文档**：agent 端要不要强制声明 `memory_class`，
   属于「agent 面正式启用」那件事的一部分，仍待用户表态。

## 提交链

S11 之后第二个提交（本批改动：`graphkb/write_policy.py` 新增，
`memory_api.py` / `config.py` / `cli.py` / `testing.py` / `mcp_server.py` / `README.md` 修改，
`tests/test_write_policy.py` 新增 31 条，`tests/test_mcp.py` 一处调整，3 个 holdout 场景）。

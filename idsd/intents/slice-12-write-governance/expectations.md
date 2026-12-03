# S12 期望（Expectations）

> 全部零 LLM：六条规则都是确定性判定，判据来自请求字段或账本查表。
> 每条都给「反例判据」——说明白了看到什么算错、错在哪一类（实现 / 出题）。

## E1 四类边界：两个字段正交

- `memory_class ∈ {fact, repo, preference, procedure}` 原样回显并落账本。
- `scope` = 配置里的 workspace；未绑定时记 `"(个人)"`。
- **反例判据**：把类型和范围塞进同一个枚举（如 `fact:team-a`）→ 两个维度塌成一个，
  下个周期加范围就得改字段。

## E2 R1 分类落位：未声明要告警，不合法的要拒绝

- 未声明 `memory_class` → 按 `fact` 落位，且 `warnings` 里有一条点明「按 fact 落位」。
- 声明了词表外的值（如 `"idea"`）→ 抛 `ValueError`（HTTP 400），**不落库、不落账本**。
- **反例判据**：未声明还悄悄写成 fact 而 `warnings` 为空 → 调用方永远不知道自己没分类。

## E3 R2 等价不改：同内容同类型同范围，第二次不产生文档

- 写 `A`（title=`甲`，class=`fact`）→ 再写同样的文本（title=`乙`）→
  `action="skip", rule="R2"`，账本仍是 1 条，**没有新 doc_id**。
- 归一规则：全角/半角统一（NFKC）、空白折叠、去首尾空白与句末标点。
  所以 `"张三在字节跳动。"` 与 `"  张三 在字节跳动  "` 视为等价。
- 不同类型 → **不等价**：同样文本以 `procedure` 再写一次，能进库（这是两条不同性质的记忆）。
- **反例判据**：第二条也写了 → 图里会堆近似重复实体，正是这一片要治的病。

## E4 R3 细化则取代：旧条目出图、账本记谁取代了谁

- `supersedes="甲"` → `action="supersede"`，`targets=["甲"]`（上是 doc_id 形态），
  账本里「甲」变为 `status="superseded"` 且 `superseded_by=<新 doc_id>`。
- 取代目标不在账本里 → 退回普通写入（`action="write"`）并告警，**不假装取代成功**。
- **反例判据**：新条目写了、旧条目还 active → 检索时两套说法并存，等于没治理。

## E5 R4 失效则删除：只删点名的那个，不写新内容

- `invalidates="甲"` → `action="invalidate"`，`targets=["甲"]`，`stored=false`。
- 账本里「甲」变为 `status="invalidated"`；**其他条目状态不变**。
- 点名的目标不存在 → `action="invalidate"` 且 `targets=[]` + 告警（空操作，但不编造）。
- **反例判据**：顺手把同类的其他条目也清了 → 违反「只删指定的那一项」。

## E6 R5 一次性不入库

- `task_scoped=True` → `action="skip", rule="R5"`，账本行数不变。
- 它优先于其他规则：即使内容与已有条目等价，报的规则也应是 R5（先挡最便宜的）。
- **反例判据**：一次性指令进了图 → 调试废话会被当成证据召回。

## E7 R6 不清先问：认不出是谁就不写

- 没有 `title` 也没有 `stable_id` → `action="ask", rule="R6"`，`question` 非空，
  账本行数不变，`stored=false`。
- 依据：无标题时 doc_id 由 job_id 派生，**每次写入都是新文档**——等价判断永远不可能命中。
- **反例判据**：回一个空 question 或者直接写进去 → 「先问」变成「先写再说」。

## E8 判定顺序固定

- 一次写入同时满足多条时，落第一条命中：**R5 → R6 → R4 → R3 → R2 → R1(落位) → 写入**。
- 理由：最便宜、最明确的先判；显式指令（取代/失效）压过隐式去重（等价）。
- 判据：`task_scoped=True` 且 `invalidates=...` → 回 R5，不动账本。

## E9 账本：可读、可容错、按 workspace 分文件

- `memory_ledger.json`（有 workspace 时 `memory_ledger.<ws>.json`），原子写（tmp + replace）。
- 坏文件/坏记录 → 按空表处理并告警；**不因为账本坏了就拒绝写入**。
- 反序列化只认 dict 记录，脏数据跳过。

## E10 逃生门：`GKB_WRITE_POLICY=off` 时行为退回从前

- `off` → 不判、不写账本，`ingest` 返回里的 `policy` 块标 `mode="off"`。
- **反例判据**：`off` 时还在悄悄拦写入 → 逃生门其实关不上。

## E11 接线（真 `MemoryTools.ingest`）

- `wait=True` 的写入：账本里出现新记录，字段与请求一致。
- R3 取代：目标文档从图里消失（`adelete_by_doc_id` 被调用），账本状态翻转。
- 判卷机端点 `/api/_test/write_policy` 与 `ingest` 走**同一份** `judge()` 与同一本账本。
- `/api/_test/reset` 清账本（否则上一个场景的等价判断会串到下一个场景）。

## E12 真栈（**需 LLM，本轮 pending**）

- 真栈上写同一段文本两次：第二次 `action=skip`，且图里实体数不变。
- 上游可用后补；不阻塞本片——六条判据本身零 LLM。

## 不验什么

- 不验「等价判断符不符合人的直觉」——那需要人看样本，属于后续调参，不是本片判据。
- 不验语义相似但不相同的内容（如「张三在字节」vs「张三就职于字节」）：**明确规定不判**，
  这类叫法差异归 S10 别名层。

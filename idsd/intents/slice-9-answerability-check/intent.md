# 切片 9：答不答得了（`memory.check_answerable`）

> 来源：`idsd/notes/external-docs-triage-20261203.md` 第 1 条（NVIDIA auto-ontology §4.2）。
> 规则预算：**+0**（复用既有判据，不新增规则族）。

## 问题

现在 agent 想知道「这个库答不答得了」只有一条路：**先查一次** `memory.search`，再读
`degraded` / `reason` / `answer_context` 是否为空。

三个代价：

1. **贵**：`search` 要走一次关键抽取（真 LLM）或至少一次向量检索，只为得出「答不了」；
2. **绕**：`degraded` 是给「检索过程出了问题」用的，用它表达「库里没有」是借用语义；
3. **晚**：等 `answer_context` 回来才发现是白卷，agent 已经花了一轮上下文。

NVIDIA 的做法是把这件事做成**主动工具** `check_answerable`：先问「够不够答」，再决定查不查。

## 目标

1. 一个**只读**工具 `memory.check_answerable(query)`，回答「这个问题在库里有没有落点」。
2. **零 LLM**：答案由字面匹配 + 向量召回给出，可复算、可离线、成本约等于一次 embedding。
3. 结论必须**与 `memory.search` 一致**——同一句话，这里说「能答」，`search` 就不该交白卷。

## 约束

1. **判据只能有一份**：直接复用 `graphkb/query.py::_literal_names`，不另写一套匹配逻辑。
   两套判据 = 两个真相源，迟早打架（这正是 2026-08-30 那次「分数闸门」的老毛病）。
2. **不引入新规则族**（overall intent 约束 6）：本切片只是把既有判据的结论**提前说出来**。
3. **不调 LLM**：`check_answerable` 要在 agent 的每次起手都能负担得起。
4. **读入口宽、写入口窄**（NVIDIA §5.1）：这是只读工具，可以广泛开放；它没有任何写副作用。
5. **不确定就说不知道**：库里一个实体都没有时，结论必须是 `empty_graph`，不能因为
   「所有问题都答不了」而看起来像正常判断。

## 失败条件

1. 判据需要 LLM 或统计模型 → 不可复算 → 违背项目立身之本。
2. 与 `memory.search` 结论冲突（这里说能答，`search` 却空注入；或反过来）→ 第二套判据。
3. 把「答不了」误报成「能答」→ agent 白查一轮，且拿到空上下文。
4. 引入任何**写**副作用（哪怕是缓存落盘）→ 破坏只读语义。

## 成功判据（一句话）

> 给定一个问题，`check_answerable` 说「能答」⟺ `memory.search` 的 `answer_context` 非空。
> 这条等价关系会被写成一条回归用例，而不仅仅是一句设计意图。

---
{"fixture": "kb-small", "checks": [
  {"name": "空问题：明确拒绝，不当成「答不了」", "method": "POST", "url": "/api/_test/check_answerable",
   "body": {"question": ""},
   "expect": {"status": 400}},
  {"name": "纯空白问题同样拒绝", "method": "POST", "url": "/api/_test/check_answerable",
   "body": {"question": "   "},
   "expect": {"status": 400}},
  {"name": "top_k=1：只剪候选条数，不改结论", "method": "POST", "url": "/api/_test/check_answerable",
   "body": {"question": "火星殖民地的氧气批发价是多少", "top_k": 1},
   "expect": {"status": 200, "json": {"answerable": "no", "recall_only": {"$length": 1}}}},
  {"name": "top_k=5：候选变多，结论仍不变", "method": "POST", "url": "/api/_test/check_answerable",
   "body": {"question": "火星殖民地的氧气批发价是多少", "top_k": 5},
   "expect": {"status": 200, "json": {"answerable": "no", "reason": "no_anchor"}}},
  {"name": "长实体名整体命中，不会被切碎成两个锚点", "method": "POST", "url": "/api/_test/check_answerable",
   "body": {"question": "北京中关村有哪些公司"},
   "expect": {"status": 200, "json": {"answerable": "yes", "anchors": {"$length": 1}}}}
]}
---

# 边界：空白输入、候选条数、长实体名

**为什么有这一条**：三处容易被糊过去的地方——

1. **空问题 ≠ 答不了**。空问题是**调用方出错**（400），若返回 `answerable=no`，
   调用方会以为「库不行」，实际是自己没传问题。
2. **`top_k` 不得参与判定**。2026-08-30 已经废掉过一次相似度闸门（`HIT_MIN_RATIO`），
   同一个错不该从 `top_k` 这个口子爬回来：`top_k` 只剪候选列表，不动结论。
3. **长名整体命中**。`北京中关村` 是一个实体，不是「北京 + 中关村」两个——锚点必须一条。

**期望**：空/空白 → 400；`top_k=1` 下结论仍是 `no` 且候选恰好 1 条（top_k 确实在剪列表）；
`top_k=5` 结论依旧；长名问题锚点恰好 1 条。

> `$length: 1` 是对实现契约的断言（`top_k=N` 就是截到 N 条），不是抄现场的实测值——
> 第一轮 `$lte` 写成对数组比较（该死的是操作符，不是实现）。

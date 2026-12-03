---
{"fixture": "kb-small", "checks": [
  {"name": "问库里没有的东西：判定为答不了", "method": "POST", "url": "/api/_test/check_answerable",
   "body": {"question": "火星殖民地的氧气批发价是多少"},
   "expect": {"status": 200, "json": {"answerable": "no", "reason": "no_anchor", "anchors": {"$length": 0}}}},
  {"name": "说答不了 ⟺ memory.search 交白卷（同一份判据）", "method": "POST", "url": "/api/_test/memory_search",
   "body": {"question": "火星殖民地的氧气批发价是多少", "evidence_text": "我们没有任何关于火星的记录", "budget": 800},
   "expect": {"status": 200, "json": {"context_chars": 0}}},
  {"name": "答不了但把「本来会召回谁」交出来，供分诊", "method": "POST", "url": "/api/_test/check_answerable",
   "body": {"question": "火星殖民地的氧气批发价是多少"},
   "expect": {"status": 200, "json": {"recall_only": {"$exists": true}}}}
]}
---

# 失败面：说答不了，就不许留一手

**为什么有这一条**：这是 S9 的整个理由。判断工具最坏的失效不是「说不会」，而是
**说不会、却顺手把候选当证据塞进上下文**——2026-11-22 修的 f1 就是这种情况
（`vector_fallback` 把向量 top1 成都提拔成锚点，注入了 88 个字符）。

**期望**：
1. 问「火星殖民地的氧气批发价是多少」→ `answerable == "no"`、`reason == "no_anchor"`、锚点为空；
2. 同一个问题的 `memory.search` 注入为 0（两层结论必须一致）；
3. `recall_only` 字段存在——「本来会召回谁」是**分诊线索**，不是证据。

> 这条的 `recall_only` 只断言字段存在、不断言内容：里面出现「张三」是正常的
> （向量相似≠实体相关），它不是缺陷，恰恰是本该被挡在注入之外的东西。

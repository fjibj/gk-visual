---
{"fixture": "kb-small", "checks": [
  {"name": "先写一条在册的记忆", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "张三在字节跳动工作", "title": "履历甲", "commit": true},
   "expect": {"status": 200, "json": {"verdict": {"action": "write"}, "ledger_lines": 1}}},
  {"name": "细化则取代：旧条目出图并记 superseded", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "张三改去北京工作了", "title": "履历乙", "supersedes": "履历甲", "commit": true},
   "expect": {"status": 200, "json": {
     "verdict": {"action": "supersede", "rule": "R3", "targets": {"$length": 1}},
     "would_delete": {"$any": {"$eq": "履历甲"}},
     "ledger_status": {"履历甲": "superseded", "履历乙": "active"},
     "ledger_lines": 2}}},
  {"name": "账本记得是谁取代了谁", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "另一件事", "title": "无关条目"},
   "expect": {"status": 200, "json": {"verdict": {"action": "write"}, "ledger_lines": 2}}},
  {"name": "失效则删除：只点名删一条，不写新内容", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "废弃", "title": "废纸", "invalidates": "履历乙", "commit": true},
   "expect": {"status": 200, "json": {
     "verdict": {"action": "invalidate", "rule": "R4", "stored": false},
     "would_delete": {"$any": {"$eq": "履历乙"}},
     "committed": {"$any": {"$eq": "履历乙"}},
     "ledger_status": {"履历乙": "invalidated"}}}},
  {"name": "点名的条目不在册：空操作，但不编造一次删除", "method": "POST", "url": "/api/_test/write_policy",
   "body": {"content": "废弃", "title": "废纸2", "invalidates": "查无此条"},
   "expect": {"status": 200, "json": {
     "verdict": {"action": "invalidate", "targets": {"$length": 0}, "warnings": {"$any": {"$contains": "空操作"}}},
     "would_delete": {"$length": 0}}}}
]}
---

# S12 取代与失效：改主意要说得出来

**为什么有这一条**：图里最贵的病不是「找不到」，是「两套说法都在」。改了主意之后，
旧结论不会自己失效——检索时两条同时命中，人看到的是互相打架的证据。

**期望**：
1. 写入并取代 → `action=supersede, rule=R3`，`targets` 里就是那条旧记忆（要出图的）；
2. 账本状态翻转：旧条目 `superseded`、新条目 `active`——**事后能追到谁取代了谁**；
3. 失效 → `action=invalidate`，只删点名的那一条，**不写新内容**（`stored=false`）；
4. 点名一条不在册的 → 空操作 + 明确告警，绝不假装删过。

> 判读失败性质：`would_delete` 为空 → 取代/失效没落到图（实现）；`ledger_status` 没翻转 →
> 账本没记，等于下次还得再判一遍（实现）；告警缺失但结果为空 → 出题问题（这条本来就没东西可删）。

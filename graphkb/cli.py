"""CLI 入口。"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path

from .config import load_config, load_repo_dotenv
from .ingest import ingest_document
from .memory_api import MemoryTools
from .merge import merge_entities
from .providers import build_embedding, build_llm
from .query import query
from .rag import init_rag
from .render import render
from .triggers import EntityProbe, SessionGate, TriggerEngine, TriggerLog, summarize
from .write_policy import Ledger, ledger_file


async def _doctor() -> int:
    cfg = load_config()
    print(f"LLM       provider={cfg.llm.provider} model={cfg.llm.model} base={cfg.llm.base_url}")
    print(f"Embedding provider={cfg.embedding.provider} model={cfg.embedding.model} dim={cfg.embedding.dim}")

    llm = build_llm(cfg)
    emb = build_embedding(cfg)

    print("testing LLM ...")
    out = await llm("只回复两个字：收到", system_prompt="你是测试助手")
    print(f"  LLM -> {out!r}")

    print("testing embedding ...")
    vecs = await emb(["你好", "世界"])
    print(f"  embedding shape={vecs.shape} dtype={vecs.dtype}")

    print("initializing LightRAG ...")
    rag = await init_rag(cfg)
    print("  LightRAG initialized OK")
    await rag.finalize_storages()
    print("doctor OK")
    return 0


async def _ingest(path: str) -> int:
    cfg = load_config()
    rag = await init_rag(cfg)
    text = Path(path).read_text(encoding="utf-8")
    result = await ingest_document(rag, text)
    await rag.finalize_storages()

    print(f"doc_id: {result.doc_id}")
    print(f"entity_count: {result.entity_count}")
    print(f"relation_count: {result.relation_count}")
    if result.new_entities:
        print(f"new_entities ({len(result.new_entities)}):")
        for e in result.new_entities:
            print(f"  + {e}")
    else:
        print("new_entities: 无（本次无新增，实体均与已有同名对齐）")
    if result.lost_entities:
        print(f"⚠ 增量丢失 {len(result.lost_entities)} 个实体（图可能被重建）: {result.lost_entities}")
    if result.entity_count == 0:
        print("⚠ 未抽取到实体（文档可能无可抽取内容）")
    print("entities:")
    for e in result.entities:
        print(f"  - {e}")
    print("relations:")
    for s, t in result.relations:
        print(f"  - {s} -> {t}")
    return 0


async def _query(question: str, as_json: bool = False) -> int:
    cfg = load_config()
    rag = await init_rag(cfg)
    result = await query(rag, question, budget=cfg.retrieval)
    await rag.finalize_storages()

    if as_json:
        print(json.dumps(result.trace, ensure_ascii=False, indent=2))
    else:
        print(render(result))
    return 0


async def _merge(sources: list[str], target: str) -> int:
    cfg = load_config()
    rag = await init_rag(cfg)
    result = await merge_entities(rag, sources, target)
    await rag.finalize_storages()

    print(f"merged into: {result.target_entity}")
    print(f"deleted_entities: {result.deleted_entities}")
    print(f"relationships_transferred: {result.relationships_transferred}")
    if result.sources_remaining:
        print(f"⚠ 合并后源实体仍残留（半合并）: {result.sources_remaining}")
    print("target_final:")
    print(json.dumps(result.target_final, ensure_ascii=False, indent=2))
    return 0


async def _trigger(phase: str, anchor: str, context: str = "", gate: int | None = None) -> int:
    """最小 harness runner：手动抬一次钩子，打印触发事件与 memory.search 结果。

    这不是完整的 harness，只是把「钩子会怎么发、发完记账成什么形状」变成可跑的命令：
    H1/H2/H3 靠状态机信号触发，真人干活时怎么接是 harness 的事（M6 再跑闭环）。
    """
    cfg = load_config()
    rag = await init_rag(cfg)
    try:
        probe = EntityProbe()
        probe_size = await probe.refresh(rag)
        tools = MemoryTools(cfg, rag)
        engine = TriggerEngine(
            search=tools.search,
            probe=probe,
            gate=SessionGate(gate if gate is not None else cfg.triggers.autonomous_limit),
            shadow=cfg.triggers.shadow,
            log=TriggerLog(cfg.triggers.log_path or None),
        )
        if phase == "plan":
            outcome = await engine.on_plan(anchor)
        elif phase == "stuck":
            outcome = await engine.on_stuck(anchor, context)
        elif phase == "context":
            outcome = await engine.on_context(anchor)
        else:
            outcome = await engine.on_named(anchor, context or None)
    finally:
        await rag.finalize_storages()

    payload = {"probe_size": probe_size, **outcome.as_dict()}
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _trigger_log(path: str) -> int:
    """读回触发决策日志并出计数（S11）。不读模型、不连图——只算账。"""
    cfg = load_config()
    target = path or cfg.triggers.log_path
    if not target:
        print("没有日志可看：传一个路径，或设 GKB_TRIGGER_LOG=<路径>")
        return 2
    rows = TriggerLog.read(target)
    print(json.dumps({"path": str(target), **summarize(rows)}, ensure_ascii=False, indent=2))
    return 0


def _ledger(path: str, status: str) -> int:
    """读回写入账本（S12）。不读模型、不连图——只算账。"""
    cfg = load_config()
    target = path or str(ledger_file(cfg))
    records = Ledger(target).records()
    if status:
        records = [r for r in records if str(r.get("status") or "active") == status]
    by_class: dict[str, int] = {}
    by_status: dict[str, int] = {}
    for rec in records:
        by_class[str(rec.get("memory_class") or "?")] = by_class.get(str(rec.get("memory_class") or "?"), 0) + 1
        st = str(rec.get("status") or "active")
        by_status[st] = by_status.get(st, 0) + 1
    print(
        json.dumps(
            {
                "path": str(target),
                "records": len(records),
                "by_class": by_class,
                "by_status": by_status,
                "mode": cfg.write_policy.mode,
                "items": records,
            },
            ensure_ascii=False,
            indent=2,
        )
    )
    return 0


def _serve(host: str, port: int, reload: bool) -> int:
    """起 Web UI（后端 + 前端静态页）。前端需先 `npm run build`（见 README）。"""
    import uvicorn

    print(f"graphkb server -> http://{host}:{port}")
    uvicorn.run("graphkb.server:app", host=host, port=port, reload=reload)
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(prog="graphkb")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("doctor", help="自检：验证 LLM/embedding/LightRAG 初始化")

    p_ingest = sub.add_parser("ingest", help="摄入单个文档（UTF-8 文本）")
    p_ingest.add_argument("path", help="文档路径")

    p_query = sub.add_parser("query", help="检索问答（默认渲染透明窗，--json 输出原始 trace）")
    p_query.add_argument("question", help="问题")
    p_query.add_argument("--json", action="store_true", dest="as_json", help="输出原始 JSON trace")

    p_merge = sub.add_parser("merge", help="显式合并实体（源并入目标，复用 LightRAG 对齐）")
    p_merge.add_argument("sources", nargs="+", help="要合并并删除的源实体名（一个或多个）")
    p_merge.add_argument("--into", required=True, dest="target", help="合并后的目标实体名")

    p_serve = sub.add_parser("serve", help="启动 Web UI（默认 127.0.0.1:8000）")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--reload", action="store_true", help="后端代码热重载（开发用）")

    p_trigger = sub.add_parser(
        "trigger", help="抬一次记忆钩子（plan=H1 / stuck=H2 / context=H3 / named=H0）并打印触发事件"
    )
    p_trigger.add_argument("phase", choices=["plan", "stuck", "context", "named"])
    p_trigger.add_argument("anchor", help="钩子锚文本（任务描述 / 错误信息 / 上下文 / 点名问题）")
    p_trigger.add_argument("--context", default="", help="H2/H0 的补充文本（上下文 / 证据）")
    p_trigger.add_argument("--gate", type=int, default=None, help="本次会话总闸 K（默认读 GKB_TRIGGER_K）")

    p_tlog = sub.add_parser("trigger-log", help="读回触发决策日志并出计数（S11 影子样本）")
    p_tlog.add_argument("path", nargs="?", default="", help="日志路径（默认读 GKB_TRIGGER_LOG）")

    p_ledger = sub.add_parser("ledger", help="读回写入账本并出分类/状态计数（S12）")
    p_ledger.add_argument("path", nargs="?", default="", help="账本路径（默认 working_dir 下那份）")
    p_ledger.add_argument("--status", default="", help="只看某个状态：active / superseded / invalidated")

    args = parser.parse_args()
    load_repo_dotenv()

    if args.cmd == "doctor":
        raise SystemExit(asyncio.run(_doctor()))
    if args.cmd == "ingest":
        raise SystemExit(asyncio.run(_ingest(args.path)))
    if args.cmd == "query":
        raise SystemExit(asyncio.run(_query(args.question, args.as_json)))
    if args.cmd == "merge":
        raise SystemExit(asyncio.run(_merge(args.sources, args.target)))
    if args.cmd == "serve":
        raise SystemExit(_serve(args.host, args.port, args.reload))
    if args.cmd == "trigger":
        raise SystemExit(
            asyncio.run(_trigger(args.phase, args.anchor, args.context, args.gate))
        )
    if args.cmd == "trigger-log":
        raise SystemExit(_trigger_log(args.path))
    if args.cmd == "ledger":
        raise SystemExit(_ledger(args.path, args.status))
    parser.print_help()


if __name__ == "__main__":
    main()

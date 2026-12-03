"""配置层：从环境变量（.env / 进程 env）读取，env 优先于默认值。

两个与「从哪个目录启动」有关的约定（stdio 的 MCP 客户端把 cwd 设成什么都可能，
探针 A 实测 Cola 把 MCP 进程的 cwd 定在 `D:\\Cola`）：
  · `.env` 不从 cwd 找，而是认**仓库根**那一份（`load_repo_dotenv()`）；
  · `GKB_WORKING_DIR` 给相对路径时，按**仓库根**解析，而不是 cwd——
    否则从别处启动会静静地在 `D:\\Cola\\data` 这种地方建一个新库。
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ENV_FILE = REPO_ROOT / ".env"


def load_repo_dotenv() -> None:
    """加载 `.env`：优先仓库根那份；没有就退回 python-dotenv 的 cwd 搜索。"""
    from dotenv import load_dotenv

    if ENV_FILE.is_file():
        load_dotenv(dotenv_path=ENV_FILE)
    else:
        load_dotenv()


def resolve_dir(raw: str) -> str:
    """把目录配置解析成绝对路径：相对路径按**仓库根**算，不按 cwd。"""
    p = Path(str(raw or "./data")).expanduser()
    return str(p if p.is_absolute() else (REPO_ROOT / p).resolve())


def _env(name: str, default: str = "") -> str:
    return os.environ.get(name, default)


def _bool(v: str) -> bool:
    return str(v).strip().lower() in ("1", "true", "yes", "on")


@dataclass
class LLMConfig:
    provider: str = "anthropic"  # anthropic | openai_compat | ollama | mock
    model: str = "deepseek-v4-flash"
    base_url: str = ""
    api_key: str = ""
    max_tokens: int = 8192
    disable_thinking: bool = False
    # 仅 ollama 用：上下文窗口与单次请求超时。默认值针对「本地 CPU 跑 7B」。
    # 窗口默认 8192 不是拍脑袋：LightRAG 的实体抽取 prompt 装得下它才不被静默截断。
    num_ctx: int = 8192
    timeout_s: float = 1800.0


@dataclass
class EmbeddingConfig:
    provider: str = "ollama"  # ollama | openai_compat | mock
    model: str = "bge-m3"
    base_url: str = "http://localhost:11434"
    api_key: str = ""
    dim: int = 1024
    max_token_size: int = 8192


@dataclass
class RetrievalConfig:
    """检索命中分层的预算值（graphkb/query.py 用）。

    这三个数不是“调优参数”而是“防爆炸上限”：默认值经 S7 五轮实测选定，
    改它们不会改变判据（锚点/答案引用/最短路），只改变允许多宽。
    """

    hit_top_k: int = 5  # 向量召回规模：只用于兵底锚点 + 给候选打分，不决定谁进高亮
    max_hops: int = 4  # 锚点↔答案引用点之间最多连几跳；连不上就如实报「无路径」
    max_paths: int = 6  # 等长最短路最多展示几条（图上真有歧义时全显示，不静默挑一条）


@dataclass
class TriggerConfig:
    """harness 触发器的调度预算（M5）。

    `autonomous_limit` 不是判据，是「别话瘁」的调度上限：误触发只多花一次查询，
    漏触发只是维持现状。H0（显式点名）不受它限制。
    """

    autonomous_limit: int = 5
    # S11 决策观测：两个开关都**不参与判断**。
    # shadow=True 照算、照记，但不把结果交给调用方；log_path 为空 = 不落盘。
    shadow: bool = False
    log_path: str = ""


@dataclass
class WritePolicyConfig:
    """写入口治理（S12）。

    `mode` 只有两个值：`enforce`（默认，六条都生效）与 `off`（逃生门，行为退回从前）。
    它不参与任何检索判断，只决定「写不写、写的时候把旧的怎么办」。
    """

    mode: str = "enforce"  # enforce | off


@dataclass
class Config:
    llm: LLMConfig = field(default_factory=LLMConfig)
    embedding: EmbeddingConfig = field(default_factory=EmbeddingConfig)
    retrieval: RetrievalConfig = field(default_factory=RetrievalConfig)
    triggers: TriggerConfig = field(default_factory=TriggerConfig)
    write_policy: WritePolicyConfig = field(default_factory=WritePolicyConfig)
    working_dir: str = field(default_factory=lambda: resolve_dir("./data"))
    language: str = "Chinese"
    workspace: str = ""
    max_upload_mb: int = 50


def load_config() -> Config:
    return Config(
        llm=LLMConfig(
            provider=_env("GKB_LLM_PROVIDER", "anthropic"),
            model=_env("GKB_LLM_MODEL", "deepseek-v4-flash"),
            base_url=_env("GKB_LLM_BASE_URL", ""),
            api_key=_env("GKB_LLM_API_KEY", ""),
            max_tokens=int(_env("GKB_LLM_MAX_TOKENS", "8192")),
            disable_thinking=_bool(_env("GKB_LLM_DISABLE_THINKING", "false")),
            num_ctx=int(_env("GKB_LLM_NUM_CTX", "8192")),
            timeout_s=float(_env("GKB_LLM_TIMEOUT_S", "1800")),
        ),
        embedding=EmbeddingConfig(
            provider=_env("GKB_EMBEDDING_PROVIDER", "ollama"),
            model=_env("GKB_EMBEDDING_MODEL", "bge-m3"),
            base_url=_env("GKB_EMBEDDING_BASE_URL", "http://localhost:11434"),
            api_key=_env("GKB_EMBEDDING_API_KEY", ""),
            dim=int(_env("GKB_EMBEDDING_DIM", "1024")),
            max_token_size=int(_env("GKB_EMBEDDING_MAX_TOKEN_SIZE", "8192")),
        ),
        retrieval=RetrievalConfig(
            hit_top_k=int(_env("GKB_HIT_TOP_K", "5")),
            max_hops=int(_env("GKB_MAX_HOPS", "4")),
            max_paths=int(_env("GKB_MAX_PATHS", "6")),
        ),
        triggers=TriggerConfig(
            autonomous_limit=int(_env("GKB_TRIGGER_K", "5")),
            shadow=_bool(_env("GKB_TRIGGER_SHADOW", "false")),
            log_path=_env("GKB_TRIGGER_LOG", ""),
        ),
        write_policy=WritePolicyConfig(mode=_env("GKB_WRITE_POLICY", "enforce").strip().lower()),
        working_dir=resolve_dir(_env("GKB_WORKING_DIR", "./data")),
        language=_env("GKB_LANGUAGE", "Chinese"),
        workspace=_env("GKB_WORKSPACE", ""),
        max_upload_mb=int(_env("GKB_MAX_UPLOAD_MB", "50")),
    )

"""本地 Ollama provider（LLM + embedding）。"""

from __future__ import annotations

import httpx
import numpy as np
from lightrag.utils import EmbeddingFunc

from ..config import EmbeddingConfig, LLMConfig


def make_ollama_llm(cfg: LLMConfig):
    base_url = cfg.base_url.rstrip("/")
    model = cfg.model
    # num_ctx 必须显式给：Ollama 的默认窗口（2048/4096）比 LightRAG 的实体抽取
    # prompt 短，超了不会报错，只会**静默截断**——表现是「实体抽得又少又乱」，
    # 排查时极难往窗口上想。默认 8192 与 EmbeddingConfig.max_token_size 对齐。
    options = {"num_ctx": int(getattr(cfg, "num_ctx", 8192) or 8192)}
    if cfg.max_tokens:
        options["num_predict"] = int(cfg.max_tokens)

    async def llm_func(
        prompt,
        system_prompt=None,
        history_messages=None,
        keyword_extraction=False,
        **kwargs,
    ) -> str:
        messages = []
        for m in history_messages or []:
            messages.append({"role": m.get("role", "user"), "content": m.get("content", "")})
        if system_prompt:
            messages.append({"role": "system", "content": system_prompt})
        messages.append({"role": "user", "content": prompt})

        payload = {"model": model, "messages": messages, "stream": False, "options": options}
        # 本地 CPU 推理比云端慢一个量级：读超时按「整段生成」放宽，别用 300s 卡死长文档。
        timeout = httpx.Timeout(float(getattr(cfg, "timeout_s", 0) or 1800.0), connect=30.0)
        async with httpx.AsyncClient(timeout=timeout) as client:
            resp = await client.post(f"{base_url}/api/chat", json=payload)
            resp.raise_for_status()
            data = resp.json()
        return data["message"]["content"]

    return llm_func


def make_ollama_embedding(cfg: EmbeddingConfig):
    base_url = cfg.base_url.rstrip("/")
    model = cfg.model

    async def _embed(texts: list[str]) -> np.ndarray:
        payload = {"model": model, "input": list(texts)}
        async with httpx.AsyncClient(timeout=httpx.Timeout(120.0, connect=30.0)) as client:
            resp = await client.post(f"{base_url}/api/embed", json=payload)
            resp.raise_for_status()
            data = resp.json()
        return np.array(data["embeddings"], dtype=np.float32)

    return EmbeddingFunc(
        embedding_dim=cfg.dim,
        max_token_size=cfg.max_token_size,
        func=_embed,
        model_name=model,
    )

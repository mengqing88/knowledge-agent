import argparse
import json
import sys
from pathlib import Path
from typing import Literal

from pydantic import BaseModel
from sqlalchemy import text

from app.core.config import get_settings
from app.core.db import Session
from app.core.errors import DomainError, ProviderError
from app.integrations.providers import ModelProvider
from app.knowledge.vector_store import MilvusVectorStore


class Probe(BaseModel):
    status: Literal["ok"]


def doctor(output: str | None):
    settings = get_settings()
    provider = ModelProvider(settings)
    result = {"chat_model": settings.model, "embedding_model": settings.embedding_model}
    try:
        _, usage = provider.structured("connection_probe", "连接测试。仅返回 {\"status\":\"ok\"}。", {}, Probe)
        result["chat"] = {"status": "ok", **usage}
    except ProviderError as exc:
        result["chat"] = {"status": "failed", "error": str(exc)}
    try:
        vector = provider.embed(["Connection probe: paper evidence retrieval."])[0]
        result["embedding"] = {"status": "ok", "dimensions": len(vector)}
    except ProviderError as exc:
        result["embedding"] = {"status": "failed", "error": str(exc)}
    try:
        with Session() as db:
            db.execute(text("SELECT 1"))
            result["database"] = {"status": "ok", "backend": db.bind.dialect.name}
    except Exception:
        result["database"] = {"status": "failed", "error": "业务数据库不可用"}
    store = None
    try:
        store = MilvusVectorStore(settings)
        result["vector_store"] = store.health()
    except ProviderError as exc:
        result["vector_store"] = {"status": "failed", "error": str(exc)}
    finally:
        if store is not None:
            store.close()
    encoded = json.dumps(result, ensure_ascii=False, indent=2)
    print(encoded)
    if output:
        path = Path(output)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(encoded, encoding="utf-8")
    return 0 if all(result[k]["status"] == "ok" for k in
                    ("chat", "embedding", "database", "vector_store")) else 1


def preflight(output: str | None = None):
    """First-run self check that costs nothing and calls no model.

    Each check returns a state and, when it fails, the next concrete step. The
    command exits non-zero if a required item is missing.
    """
    import os
    import socket
    from urllib.parse import urlparse

    settings = get_settings()
    checks = {}

    def record(name, ok, detail, next_step=None, required=True):
        checks[name] = {"status": "ok" if ok else ("failed" if required else "warn"),
                        "detail": detail, **({"next": next_step} if not ok and next_step else {})}

    env_file = Path(__file__).resolve().parents[2] / ".env"
    record("env_file", env_file.is_file(), str(env_file) if env_file.is_file() else ".env 不存在",
           "复制 .env.example 为 .env 并填入模型与存储配置")

    for key, value in (("chat", settings.chat_api_key), ("embedding", settings.embedding_api_key)):
        record(f"{key}_key", bool(value), "已配置" if value else "未配置",
               "在 .env 填写对应 API Key" if not value else None, required=False)
    record("model_names", bool(settings.model and settings.embedding_model),
           f"{settings.model} / {settings.embedding_model}", "在 .env 指定模型名称")

    try:
        with Session() as db:
            db.execute(text("SELECT 1"))
            record("database", True, db.bind.dialect.name)
    except Exception:
        record("database", False, "业务数据库不可用", "启动 PostgreSQL（docker compose up -d db）后执行 migrate")

    for name, url, required in (("milvus", settings.milvus_uri, settings.vector_store == "milvus"),
                                ("redis", settings.provider_quota_redis_url, settings.provider_quota_enabled)):
        parsed = urlparse(url if "://" in url else f"http://{url}")
        host, port = parsed.hostname or "127.0.0.1", parsed.port or 80
        try:
            with socket.create_connection((host, port), timeout=1.5):
                record(name, True, f"{host}:{port} 可连接")
        except OSError:
            record(name, False, f"{host}:{port} 不可连接",
                   "启动对应服务或把该能力关掉后重试" if required else None, required=required)

    python_ok = Path(settings.local_reranker_python).is_file()
    model_ok = (Path(settings.local_reranker_model) / "download-manifest.json").is_file()
    record("local_reranker", python_ok and model_ok,
           f"python={python_ok} model={model_ok}",
           "准备隔离环境与 BGE 模型，或把 RETRIEVAL_STRATEGY 设为 legacy", required=False)

    storage = Path(settings.storage_dir)
    try:
        storage.mkdir(parents=True, exist_ok=True)
        probe = storage / ".preflight-write-test"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink()
        record("storage", True, str(storage))
    except OSError:
        record("storage", False, f"{storage} 不可写", "检查目录权限或修改 STORAGE_DIR")

    record("task_backend", settings.task_backend in ("celery", "inline", "thread"),
           settings.task_backend, "把 TASK_BACKEND 设为 celery 或 inline")
    checks["python"] = {"status": "ok", "detail": f"{sys.version.split()[0]} / {os.name}"}

    failed = [name for name, item in checks.items() if item["status"] == "failed"]
    payload = {"ok": not failed, "failed": failed, "checks": checks,
               "next": "全部必需项通过后执行 scripts/start.ps1；有失败项时按每条 next 处理"}
    encoded = json.dumps(payload, ensure_ascii=False, indent=2)
    print(encoded)
    if output:
        Path(output).write_text(encoded, encoding="utf-8")
    return 0 if not failed else 1


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description="Paper QA maintenance commands")
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser("doctor", help="Check real chat, embedding, database and Milvus connections; never prints keys")
    check.add_argument("--output")
    ready = sub.add_parser("preflight", help="First-run self check: no model calls, no cost")
    ready.add_argument("--output")
    transfer = sub.add_parser("migrate-vectors", help="Copy and verify legacy PostgreSQL vectors in Milvus")
    transfer.add_argument("--index-id", action="append")
    transfer.add_argument("--batch-size", type=int, default=128)
    cleanup = sub.add_parser("cleanup-vectors", help="Preview or clean unpublished Milvus collections")
    cleanup.add_argument("--apply", action="store_true", help="Delete eligible collections in the configured Milvus database")
    cleanup.add_argument("--limit", type=int, default=20)
    args = parser.parse_args()
    if args.command == "doctor":
        return doctor(args.output)
    if args.command == "preflight":
        return preflight(args.output)
    if args.command in ("migrate-vectors", "cleanup-vectors"):
        from app.knowledge.vector_cleanup import cleanup_vector_collections
        from app.knowledge.vector_migration import migrate_vectors

        with Session() as db:
            if db.bind.dialect.name != "postgresql":
                parser.error(f"{args.command} 只操作 PostgreSQL；SQLite 演示数据请保留原状")
        cleaning = args.command == "cleanup-vectors"
        if cleaning and not 1 <= args.limit <= 100:
            parser.error("--limit 必须在 1–100 之间")
        store = None
        try:
            settings = get_settings()
            if not cleaning or args.apply:
                store = MilvusVectorStore(settings)
            if cleaning:
                result = cleanup_vector_collections(Session, settings, store, limit=args.limit)
            else:
                result = migrate_vectors(Session, settings, store, index_ids=args.index_id,
                                         batch_size=args.batch_size)
            print(json.dumps(result, ensure_ascii=False, indent=2))
            return 1 if result.get("failed") else 0
        except (DomainError, ProviderError) as exc:
            print(json.dumps({"status": "failed", "error": str(exc)}, ensure_ascii=False))
            return 1
        finally:
            if store is not None:
                store.close()


if __name__ == "__main__":
    raise SystemExit(main())

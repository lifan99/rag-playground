"""Inspect or rebuild the local index while the service is stopped."""
import argparse
import fcntl
import json
import os
import sqlite3
from pathlib import Path

from .documents.records import Store, document_id
from .errors import ServiceError
from .retrieval.index import rebuild, status


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True, help="Local data directory")
    parser.add_argument("operation", choices=("rebuild", "status"))
    parser.add_argument("--document", action="append", help="Rebuild only this document UUID; repeat for more")
    parser.add_argument("--lexical", choices=("legacy_unique", "tf", "tf_technical"),
                        help="Defaults to the active mode (initially tf); changing modes requires a full rebuild")
    parser.add_argument("--vectors", action="store_true", help="Explicitly encode vectors with a verified local model")
    parser.add_argument("--model-dir", type=Path, help="Required with --vectors; never downloads a model")
    parser.add_argument("--token-split", action="store_true", help="Use 256-token chunks instead of 900/120 characters")
    args = parser.parse_args(argv)
    if args.vectors != (args.model_dir is not None):
        parser.error("--vectors and --model-dir must be provided together")
    if args.operation == "status" and (args.document or args.vectors or args.token_split):
        parser.error("--document, --vectors, and --token-split apply only to rebuild")

    # 阶段与提示来自固定文案；异常本身可能包含本地路径，不能直接打印。
    stage, failure_hint = 'validate_document_ids', '检查 --document 是否为有效 UUID。'
    try:
        ids = [document_id(value) for value in args.document] if args.document else None
        stage, failure_hint = 'open_data_directory', '检查数据目录是否可创建和访问。'
        args.root.mkdir(parents=True, exist_ok=True)
        # Share run_local.py's process lock: an offline command cannot race a service.
        stage, failure_hint = 'acquire_process_lock', '先停止本项目服务，并检查锁文件是否可访问。'
        with (args.root / ".local-service.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise ServiceError(409, "LOCAL_SERVICE_RUNNING", "Stop the local service before using this command.") from None
            stage, failure_hint = 'initialize_store', '检查数据目录权限及现有数据库结构。'
            store = Store(args.root)
            store.initialize()
            if args.operation == "status":
                stage, failure_hint = 'read_index_status', '检查现有索引元数据是否可读取。'
                result = status(store)
            else:
                encoder = None
                if args.vectors:
                    stage, failure_hint = 'load_embedding_model', '检查 --model-dir 的本地模型文件和已有编码依赖。'
                    os.environ.update(HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", HF_HUB_DISABLE_TELEMETRY="1")
                    from .retrieval.embedding import BGEEmbedder
                    encoder = BGEEmbedder(args.model_dir)
                splitter = None
                if args.token_split:
                    stage, failure_hint = 'load_splitter', '检查公开 tokenizer 文件及已有切分依赖。'
                    from .retrieval.splitting import RecursivePageSplitter
                    tokenizer = Path(__file__).resolve().parent.parent / "evaluation/assets/bge-tokenizer.json"
                    splitter = RecursivePageSplitter(tokenizer)
                stage, failure_hint = 'rebuild_index', '按错误码检查文档、切分或编码输入；修复后可手动重试。'
                result = rebuild(store, ids, encoder=encoder, splitter=splitter, lexical=args.lexical)
        print(json.dumps(result, ensure_ascii=False))
        return 0
    except (ServiceError, sqlite3.Error, OSError, ImportError, ValueError, RuntimeError, MemoryError) as error:
        print(json.dumps({"status": "failed", "error_code": getattr(error, "code", type(error).__name__),
                          "stage": stage, "message": failure_hint}, ensure_ascii=False))
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

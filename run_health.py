"""Run the local medical knowledge assistant. The developer workbench is run_local.py."""
import argparse
import fcntl
from getpass import getpass
import os
from pathlib import Path

import uvicorn
from pydantic import ValidationError

from rag_app.config import validate_model_proxy
from rag_app.errors import ServiceError
from rag_app.medical.app import create_app, data_root, deepseek, local_model
from rag_app.medical.catalog import prepare


def main():
    parser = argparse.ArgumentParser(description="rag-demo · Health 本地医疗知识助手")
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / "health-data")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--model-proxy", help="仅支持本机 HTTP 代理，默认直连")
    parser.add_argument("--embedding-model-dir", type=Path, help="可选，本机已核验的 BGE 模型目录，用于辅助检索")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--prepare", action="store_true", help="只校验并导入本地资料，无需密钥")
    mode.add_argument("--ask-key", action="store_true", help="在终端安全输入本次运行的 DeepSeek 密钥")
    mode.add_argument("--local", action="store_true", help="使用本机 Ollama 已安装的 qwen3.5:4b，无需密钥")
    args = parser.parse_args()
    if args.local and args.model_proxy:
        parser.error("本机模式不使用外部模型代理。")
    os.umask(0o077)
    root = data_root(args.data_dir, local=args.local)
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".local-service.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("该目录已有医疗版服务在运行。") from None
        if args.prepare:
            catalog = prepare(root, embedding_model_dir=args.embedding_model_dir)
            print(f"已核对 {len(catalog.readings)} 份本地科普摘编。")
            return
        try:
            proxy = validate_model_proxy(args.model_proxy)
        except ValueError as error:
            parser.error(str(error))
        try:
            if args.local:
                config = local_model()
            else:
                key = getpass("DeepSeek API key: ") if args.ask_key else os.environ.get("DEEPSEEK_API_KEY")
                config = deepseek(key)
        except (ValidationError, ServiceError):
            parser.error("密钥配置无效，请重新输入。")
        if not config:
            print("未配置模型。常规问答暂不可用，可使用 --ask-key 重新启动。")
        uvicorn.run(create_app(args.data_dir, config=config, model_proxy=proxy,
                               embedding_model_dir=args.embedding_model_dir),
                    host="127.0.0.1", port=args.port, access_log=False, proxy_headers=False)


if __name__ == "__main__":
    main()

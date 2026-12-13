"""Milvus 连通性与集合自检。

用法（在 ``backend`` 下）：

    .\\.venv\\Scripts\\python.exe -m scripts.milvus_probe

输出四段：连接信息、集合列表、知识库集合的字段/索引、数据量与维度校验。
任何一步失败都以非零码退出，并把 pymilvus 的原始报错打出来 —— 排查
「连不上 Milvus」「集合没建」「维度对不上」时先跑这个，比看接口 500 快。
"""

from __future__ import annotations

import argparse
import json
import sys

from pymilvus import DataType, MilvusClient

from app.config import get_settings

_TYPE_NAMES = {value.name: name for name, value in vars(DataType).items() if isinstance(value, DataType)}


def _type_name(raw: object) -> str:
    if isinstance(raw, DataType):
        return raw.name
    try:
        return _TYPE_NAMES.get(str(raw), str(raw))
    except Exception:  # pragma: no cover - 只影响显示
        return str(raw)


def _print_fields(client: MilvusClient, collection: str) -> dict[str, object]:
    """打印字段与索引，返回 {字段名: 维度}（只有向量字段有维度）。

    注意：Milvus 把 schema 参数一律序列化成字符串返回 —— ``enable_analyzer``
    是 ``"true"``、``analyzer_params`` 是 ``'{"type":"chinese"}'`` 这样的
    JSON 文本，所以这里只做展示，不做类型判断。
    """
    description = client.describe_collection(collection_name=collection)
    dims: dict[str, object] = {}
    print("  字段：")
    for field in description.get("fields", []):
        params = field.get("params") or {}
        extra = []
        if "dim" in params:
            dims[field["name"]] = params["dim"]
            extra.append(f"dim={params['dim']}")
        if "max_length" in params:
            extra.append(f"max_length={params['max_length']}")
        if str(params.get("enable_analyzer", "")).lower() == "true":
            analyzer = params.get("analyzer_params") or "{}"
            try:
                analyzer = json.loads(analyzer).get("type", analyzer)
            except (TypeError, ValueError):
                pass
            extra.append(f"analyzer={analyzer}")
        if field.get("is_primary"):
            extra.append("primary")
        suffix = f"  ({', '.join(extra)})" if extra else ""
        print(f"    - {field['name']:16s} {_type_name(field.get('type'))}{suffix}")

    functions = description.get("functions") or []
    print(f"  函数：{len(functions)} 个（BM25 稀疏向量由它们自动生成）")
    for function in functions:
        print(
            f"    - {function.get('name')}: "
            f"{function.get('input_field_names')} -> {function.get('output_field_names')}"
        )

    print("  索引：")
    for index in client.list_indexes(collection_name=collection):
        info = client.describe_index(collection_name=collection, index_name=index)
        print(
            f"    - {index:28s} field={info.get('field_name')} "
            f"type={info.get('index_type')} metric={info.get('metric_type')} "
            f"state={info.get('state')} params={info.get('params', info)}"
        )
    return dims


def run(uri: str | None, token: str | None) -> int:
    settings = get_settings()
    target = uri or settings.milvus_uri
    cred = token if token is not None else (settings.milvus_token or None)
    print(f"连接 {target}{'（带 token）' if cred else ''}")

    try:
        client = MilvusClient(uri=target, token=cred)
    except Exception as exc:
        print(f"[失败] 创建客户端失败：{type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    try:
        try:
            print(f"服务端版本：{client.get_server_version()}")
        except Exception as exc:  # pragma: no cover - 老版本没有这个方法
            print(f"服务端版本：未知（{type(exc).__name__}: {exc}）")

        collections = client.list_collections()
        print(f"集合 {len(collections)} 个：{', '.join(collections) or '（空）'}")

        if settings.kb_collection not in collections:
            print(
                f"[警告] 知识库集合 {settings.kb_collection} 不存在，先运行 "
                f"python -m scripts.build_kb",
                file=sys.stderr,
            )
            return 3

        print(f"知识库集合 {settings.kb_collection}：")
        dims = _print_fields(client, settings.kb_collection)
        dense_dim = dims.get("dense")
        rows = client.query(collection_name=settings.kb_collection, filter="", output_fields=["count(*)"])
        print(f"  数据量：{rows[0]['count(*)'] if rows else 0} 块")
        try:
            print(f"  加载状态：{client.get_load_state(collection_name=settings.kb_collection)}")
        except Exception as exc:  # pragma: no cover - 只影响诊断信息
            print(f"  加载状态：未知（{type(exc).__name__}: {exc}）")

        if dense_dim is not None and int(dense_dim) != settings.kb_embedding_dim:  # type: ignore[arg-type]
            print(
                f"[失败] 集合 dense 维度 {dense_dim} 与 kb_embedding_dim "
                f"{settings.kb_embedding_dim} 不一致，需要重建集合",
                file=sys.stderr,
            )
            return 4
        print(f"  维度校验：dense={dense_dim} 与 kb_embedding_dim={settings.kb_embedding_dim} 一致")
        print("[成功] Milvus 连通，知识库集合就绪")
        return 0
    except Exception as exc:
        print(f"[失败] {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Milvus 连通性与知识库集合自检")
    parser.add_argument("--uri", default=None, help="覆盖 MILVUS_URI，如 http://192.168.150.102:19530")
    parser.add_argument("--token", default=None, help="覆盖 MILVUS_TOKEN（自建无鉴权时留空）")
    args = parser.parse_args()
    raise SystemExit(run(args.uri, args.token))


if __name__ == "__main__":
    main()

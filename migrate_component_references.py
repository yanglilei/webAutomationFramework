"""Preview or apply the local node and pending-batch component migration."""
import argparse
import json
from pathlib import Path
import re
import sqlite3
import sys

from PyQt5.QtCore import QSharedMemory

from src.frame.common.exceptions import BusinessException
from src.frame.services.component_migration import migrate_references
from src.frame.services.template_package import LOCAL_ARCHIVE_RULES


def main(argv=None):
    parser = argparse.ArgumentParser(description="将小怪兽本地旧组件引用迁移到组件存档。默认只预览。")
    parser.add_argument("--root", type=Path, required=True, help="目标小怪兽目录，包含 data/frame_config.db")
    parser.add_argument("--mapping", type=Path, help="可选 JSON，预览中的 source_key 对应组件编号@版本")
    parser.add_argument("--apply", metavar="PLAN_ID", help="用预览给出的 plan_id 执行停机迁移")
    parser.add_argument("--allow-local-rule", choices=sorted(LOCAL_ARCHIVE_RULES), action="append", default=[],
                        help="放行一项校验并限制对应版本仅在本机使用，可重复指定")
    args = parser.parse_args(argv)

    try:
        mapping = {}
        if args.mapping:
            mapping = json.loads(args.mapping.read_text(encoding="utf-8-sig"))
            if not isinstance(mapping, dict) or not all(
                re.fullmatch(r"[a-f0-9]{64}", key) and isinstance(value, str)
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9_.-]{0,63}@[0-9]{1,5}\.[0-9]{1,5}\.[0-9]{1,5}", value)
                for key, value in mapping.items()
            ):
                raise ValueError("映射文件须为 source_key 到 组件编号@版本 的 JSON 对象")
        if args.apply:
            if not re.fullmatch(r"[a-f0-9]{64}", args.apply):
                raise ValueError("请使用预览输出的 plan_id")
            guard = QSharedMemory("com.ptzhs.xgs2026")
            if not guard.create(1):
                raise ValueError("无法取得小怪兽停机锁，请关闭桌面程序及其他迁移进程后重试")
        result = migrate_references(args.root, expected_plan=args.apply, mapping=mapping,
                                    local_rules=args.allow_local_rule)
    except (BusinessException, ValueError, sqlite3.Error, OSError) as exc:
        print(f"迁移失败：{exc}", file=sys.stderr)
        return 2
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(bool(result["issues"]))


if __name__ == "__main__":
    sys.exit(main())

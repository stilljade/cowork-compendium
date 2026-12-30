#!/usr/bin/env python3

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import decision_pilot
import delivery_pilot


def _sync_delivery(root: Path) -> dict[str, Any]:
    records = root / "tasks" / "delivery-pilot" / "records.json"
    try:
        if not records.is_file():
            return {"ok": False, "action": "sync", "error": "试点尚未 start：请先冻结历史基线与开始时间"}
        store = delivery_pilot._load_store(records)
        if delivery_pilot._parse_aware_ts(store.get("started_at")) is None:
            return {"ok": False, "action": "sync", "error": "试点尚未 start：请先冻结历史基线与开始时间"}
        return delivery_pilot._cmd_sync(SimpleNamespace(root=str(root)))
    except (ValueError, OSError, json.JSONDecodeError, ImportError) as exc:
        return {"ok": False, "action": "sync", "error": str(exc)}


def sync_all(root_arg: str | Path | None, started_at: str) -> dict[str, Any]:
    root = decision_pilot._resolve_root(str(root_arg) if root_arg is not None else None)
    if decision_pilot._parse_aware_ts(started_at) is None:
        raise ValueError("--started-at 必须是含时区的 ISO 时间")
    try:
        decision_result = decision_pilot.sync_tasks(root, started_at)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        decision_result = {"ok": False, "action": "sync", "error": str(exc)}
    delivery_result = _sync_delivery(root)
    ok = bool(decision_result.get("ok")) and bool(delivery_result.get("ok"))
    return {
        "ok": ok,
        "decision": decision_result,
        "delivery": delivery_result,
        "results": {"decision": decision_result, "delivery": delivery_result},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="同步决策试点与交付试点实际任务")
    parser.add_argument("--root", help="数据根目录（默认当前仓库）")
    parser.add_argument("--started-at", "--since", "--decision-started-at", dest="started_at", required=True)
    args = parser.parse_args(argv)
    try:
        result = sync_all(args.root, args.started_at)
    except (ValueError, OSError, json.JSONDecodeError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

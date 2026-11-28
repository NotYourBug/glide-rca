"""Local CLI. Evaluation imports never enter the diagnostic core."""

import argparse
import json
import os
import uuid
from pathlib import Path

from pydantic import ValidationError


def main(argv=None):
    parser = argparse.ArgumentParser(prog="glide")
    sub = parser.add_subparsers(dest="command", required=True)
    for name in ("verify", "diagnose"):
        p = sub.add_parser(name)
        p.add_argument("--snapshot", required=True, type=Path)
        if name == "diagnose":
            p.add_argument("--output", required=True, type=Path)
    p = sub.add_parser("collect")
    p.add_argument("--config", required=True, type=Path)
    p.add_argument("--incident", required=True, type=Path)
    p.add_argument("--data-root", required=True, type=Path)
    p = sub.add_parser("prepare-rcaeval")
    for option in ("catalog", "quarantine-root", "blind-root", "score-root"):
        p.add_argument("--" + option, required=True, type=Path)
    p = sub.add_parser("score")
    for option in ("reports", "labels", "output"):
        p.add_argument("--" + option, required=True, type=Path)
    local_commands = ("init", "serve", "worker", "alert-poller", "register-snapshot")
    for name in local_commands:
        p = sub.add_parser(name)
        p.add_argument("--config", required=True, type=Path)
        if name == "register-snapshot":
            p.add_argument("--snapshot", required=True, type=Path)
    try:
        args = parser.parse_args(argv)
        if args.command in local_commands:
            return _local(args)
        if args.command == "verify":
            from .snapshot import load_snapshot
            data = load_snapshot(args.snapshot)
            print(json.dumps({"snapshot_id": data["snapshot_id"], "verified": True,
                              "content_digest": data["content_digest"]}))
        elif args.command == "diagnose":
            from .report import diagnose_snapshot
            path = diagnose_snapshot(args.snapshot, args.output)
            report = json.loads(path.read_bytes())
            print(json.dumps({"report": str(path), "status": report["status"]}))
            return int(any(row.get("status") in ("partial", "error") for row in report["quality"]))
        elif args.command == "collect":
            from .collect import collect_snapshot, load_config
            from .snapshot import load_snapshot
            result = collect_snapshot(load_config(args.config), json.loads(args.incident.read_bytes()), args.data_root)
            print(json.dumps({"snapshot": str(result)}))
            return int(any(q.get("status") in ("partial", "error") for q in load_snapshot(result)["quality"]))
        elif args.command == "prepare-rcaeval":
            from .evaluation.prepare import prepare_cases
            result = prepare_cases(args.catalog, args.quarantine_root, args.blind_root, args.score_root)
            print(json.dumps(result, default=str))
            return int(any(row.get("import_status") != "ok" for row in result["cases"]))
        else:
            from .evaluation.score import score_reports
            from .snapshot import _safe_path
            output = _safe_path(args.output)
            if output.exists():
                raise FileExistsError("score directory already exists")
            output.parent.mkdir(parents=True, exist_ok=True)
            pending = output.with_name(".pending-" + uuid.uuid4().hex)
            pending.mkdir()
            score_reports(args.reports, args.labels, pending / "scores.json")
            os.rename(pending, output)
            print(json.dumps({"scores": str(output / "scores.json")}))
        return 0
    except KeyboardInterrupt:
        print(json.dumps({"error": "interrupted"}))
        return 130
    except ValidationError:
        print(json.dumps({"error": "Input or snapshot violates the declared data contract", "kind": "validation"}))
        return 2
    except (ValueError, FileExistsError, FileNotFoundError) as exc:
        print(json.dumps({"error": str(exc), "kind": "contract_or_input"}))
        return 2
    except (OSError, TimeoutError, RuntimeError) as exc:
        print(json.dumps({"error": str(exc), "kind": "execution"}))
        return 3


def _local(args):
    from sqlalchemy.exc import SQLAlchemyError

    from .app_config import load
    from .storage.db import Database, configure_log

    try:
        config = load(args.config)
        db = Database(config)
        if args.command == "init":
            db.initialize()
            print(json.dumps({"initialized": True, "environment_id": config.environment_id}))
        else:
            db.record_config()
            configure_log(config, args.command)
            if args.command == "serve":
                import uvicorn
                from .api.app import create_app

                uvicorn.run(create_app(config, db), host="127.0.0.1", port=config.port,
                            proxy_headers=False, access_log=False, log_level="warning")
            elif args.command == "worker":
                from .jobs.worker import run

                run(config, db)
            elif args.command == "alert-poller":
                from .alerts.poller import run

                run(config, db)
            else:
                from .artifacts import register

                print(json.dumps(register(config, db, args.snapshot)))
    except (ValueError, OSError, RuntimeError, SQLAlchemyError) as exc:
        allowed = {"database_not_initialized", "incompatible_database_schema", "storage_limit",
                   "snapshot_id_conflict", "execution_slot_busy", "config_unavailable"}
        print(json.dumps({"error": str(exc) if str(exc) in allowed else "local_operation_failed",
                          "kind": type(exc).__name__}))
        return 3
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

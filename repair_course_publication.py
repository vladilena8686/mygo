"""可回溯地纠正历史课程发布状态。默认只检查，--apply 才备份并更新。"""

import argparse
import json
import sqlite3
from datetime import datetime
from pathlib import Path

from llmboard.coach_store import CoachStore, now_ts
from llmboard.course_store import CourseLibrary


def repair(root, apply=False):
    root = Path(root).resolve()
    runtime = root / ".llmboard"
    database = runtime / "coach.db"
    if not database.is_file():
        raise FileNotFoundError(database)
    # SQLite backup API 包含 WAL 中已提交的数据；备份在任何 schema/status 修改前完成。
    backup = None
    if apply:
        backup = runtime / "backups" / ("course-correction-" +
                 datetime.now().strftime("%Y%m%d-%H%M%S-%f"))
        backup.mkdir(parents=True)
        # sqlite3 的 with 只管事务, 不关连接; 必须显式关闭, 否则 Windows 上文件被锁住。
        source = sqlite3.connect(str(database))
        target = sqlite3.connect(str(backup / "coach.db"))
        try:
            source.backup(target)
        finally:
            target.close()
            source.close()
    store = CoachStore(root)
    try:
        library = CourseLibrary(root, store)
        rows = []
        for cid, version in library.versions():
            bundle = library.bundle(cid, version)
            current = store.course_version(cid, version)
            state = library.publication(cid, version)
            linked = [a.get("producer_run_id") for a in store.artifacts()
                      if a.get("kind") == "course-generation-report" and
                      (a.get("meta") or {}).get("course_id") == cid and
                      (a.get("meta") or {}).get("version") == version]
            rows.append({"course_id": cid, "version": version,
                         "previous_status": (current or {}).get("status"),
                         "status": state["status"], "provenance": state["provenance"],
                         "legacy_run_ids": linked,
                         "manifest_hash": bundle.manifest.get("manifest_hash")})
        if apply:
            with store.transaction() as conn:
                for row in rows:
                    if row["previous_status"] != row["status"]:
                        conn.execute("UPDATE course_versions SET status=?, updated_at=? "
                                     "WHERE course_id=? AND version=?",
                                     (row["status"], now_ts(), row["course_id"], row["version"]))
            for row in rows:
                artifact_id = f"course-publication-audit:{row['course_id']}:{row['version']}"
                if not store.artifacts(artifact_id):
                    store.save_artifact(artifact_id, 1, kind="course-publication-audit",
                                        path=f"courses/{row['course_id']}/v{row['version']}",
                                        content_hash=row["manifest_hash"] or "", meta=row)
        report = {"applied": apply, "backup": str(backup) if backup else None,
                  "changed": sum(r["previous_status"] != r["status"] for r in rows),
                  "courses": rows}
        if backup:
            (backup / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2),
                                               encoding="utf-8")
        return report
    finally:
        store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent))
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    print(json.dumps(repair(args.root, args.apply), ensure_ascii=False, indent=2))

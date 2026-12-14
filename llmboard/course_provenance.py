"""课程作者来源与发布资格。棋盘验证通过不等于由内置 Coach 生成。"""


def course_provenance(bundle, store=None):
    manifest = bundle.manifest
    generation = manifest.get("generation") or {}
    source = generation.get("source")
    run_id = generation.get("run_id") or ""
    if source == "fixture" or str(manifest.get("model_version") or "").startswith("seed-authored"):
        return {"source": "fixture", "label": "开发演示样例",
                "detail": "用于演示与测试，未作为内置 Coach 生成成果发布。", "run_id": run_id}
    if source == "builtin-coach" and generation.get("model") and run_id:
        run = store.run(run_id) if store else None
        model_id = generation["model"].partition(":")[2] or generation["model"]
        calls = store.events(run_id) if run else []
        recorded_call = any(event.get("type") == "model.completed" and
                            (event.get("payload") or {}).get("model") == model_id and
                            (event.get("payload") or {}).get("output_hash") and
                            (event.get("payload") or {}).get("finish_reason") == "stop"
                            for event in calls)
        if run and run.get("role") == "author" and (
                run.get("model_config") or {}).get("model") == generation["model"] and recorded_call:
            return {"source": "builtin-coach", "label": "内置 Coach 生成",
                    "detail": generation["model"], "run_id": run_id}
    # 旧 model-authored 字样不能证明实际调用了哪个模型。保留原件，等待核实。
    return {"source": "legacy-unverified", "label": "历史课程 · 来源待核实",
            "detail": "缺少可核对的模型与生成任务记录，暂不作为正式课程发布。",
            "run_id": run_id}


def publication(bundle, store=None):
    provenance = course_provenance(bundle, store)
    row = store.course_version(bundle.course_id, bundle.version) if store else None
    verification_status = (bundle.verification or {}).get("status") or "draft"
    status = (row or {}).get("status") or verification_status
    if store is not None and row is None:
        # 两阶段发布: 文件已改名进版本目录但数据库事务未提交时, verification.json
        # 里的 ready 不能单独构成发布 (精炼 §3.3 故障窗口)。
        status = "needs_review"
    # 数据库撤回状态优先；文件校验失败也不能被数据库中的 ready 覆盖。
    if status == "ready" and verification_status != "ready":
        status = verification_status
    if status == "ready" and provenance["source"] == "fixture":
        status = "demo"
    elif status == "ready" and provenance["source"] != "builtin-coach":
        status = "needs_review"
    return {"status": status, "provenance": provenance}

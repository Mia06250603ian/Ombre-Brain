import asyncio
import hmac


def register_admin_ops_routes(
    *,
    mcp,
    require_auth,
    is_authenticated,
    is_setup_needed,
    get_embedding_engine,
    get_bucket_mgr,
    get_backup_exporter,
    get_backup_trigger_token,
    logger,
):
    @mcp.custom_route("/api/rebuild-embeddings", methods=["POST"])
    async def api_rebuild_embeddings(request):
        """Rebuild embeddings for buckets missing vectors (or all if force=true)."""
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err

        embedding_engine = get_embedding_engine()
        if not embedding_engine.enabled:
            return JSONResponse(
                {"error": "Embedding engine not enabled — check OMBRE_EMBEDDING_API_KEY"},
                status_code=503,
            )

        try:
            body = await request.json()
        except Exception:
            body = {}

        force = bool(body.get("force", False))
        batch_size = max(1, min(int(body.get("batch_size", 20)), 50))

        all_buckets = await get_bucket_mgr().list_all(include_archive=True)

        to_process = []
        skipped_empty = 0
        already_have = 0
        for b in all_buckets:
            content = b.get("content", "")
            if not content or not content.strip():
                skipped_empty += 1
                continue
            if not force:
                existing = await embedding_engine.get_embedding(b["id"])
                if existing is not None:
                    already_have += 1
                    continue
            to_process.append(b)

        total = len(to_process)
        success = 0
        failed = 0

        for i in range(0, total, batch_size):
            batch = to_process[i : i + batch_size]
            for b in batch:
                try:
                    ok = await embedding_engine.generate_and_store(b["id"], b.get("content", ""))
                    if ok:
                        success += 1
                    else:
                        failed += 1
                except Exception:
                    failed += 1
            if i + batch_size < total:
                await asyncio.sleep(2)

        return JSONResponse({
            "total_buckets": len(all_buckets),
            "already_have_embedding": already_have,
            "skipped_empty_content": skipped_empty,
            "processed": total,
            "success": success,
            "failed": failed,
            "force": force,
            "embedding_model": embedding_engine.model,
            "embedding_mode": embedding_engine.mode,
            "embedding_base_url": embedding_engine.base_url,
            "last_error": embedding_engine.last_error or None,
            "last_error_details": embedding_engine.last_error_details or None,
        })

    @mcp.custom_route("/api/export-backup", methods=["POST"])
    async def api_export_backup(request):
        """Export all buckets to JSON and push to the private backup GitHub repo."""
        from starlette.responses import JSONResponse

        trigger_token = request.headers.get("X-Backup-Token", "")
        expected_token = get_backup_trigger_token()
        if trigger_token:
            if not expected_token:
                return JSONResponse({"error": "Backup trigger token not configured on server"}, status_code=403)
            if not hmac.compare_digest(trigger_token, expected_token):
                return JSONResponse({"error": "Invalid backup trigger token"}, status_code=401)
        elif not is_authenticated(request):
            return JSONResponse(
                {"error": "Unauthorized", "setup_needed": is_setup_needed()},
                status_code=401,
            )

        backup_exporter = get_backup_exporter()
        if not backup_exporter.enabled:
            return JSONResponse(
                {"error": "Backup not configured — set OMBRE_BACKUP_REPO_URL and OMBRE_BACKUP_TOKEN"},
                status_code=503,
            )

        try:
            await backup_exporter.ensure_started()
            result = await backup_exporter.run_backup()
            return JSONResponse(result)
        except Exception as e:
            logger.error(f"Backup export failed: {e}")
            return JSONResponse({"error": str(e)}, status_code=500)

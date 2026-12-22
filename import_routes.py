import asyncio
import os


def register_import_routes(*, mcp, require_auth, get_import_engine, get_bucket_mgr, logger):
    @mcp.custom_route("/api/import/upload", methods=["POST"])
    async def api_import_upload(request):
        """Upload a conversation file and start import."""
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err

        import_engine = get_import_engine()
        if import_engine.is_running:
            return JSONResponse({"error": "Import already running"}, status_code=409)

        content_type = request.headers.get("content-type", "")
        filename = ""

        try:
            if "multipart/form-data" in content_type:
                form = await request.form()
                file_field = form.get("file")
                if not file_field:
                    return JSONResponse({"error": "No file field"}, status_code=400)
                raw_bytes = await file_field.read()
                filename = getattr(file_field, "filename", "upload")
                raw_content = raw_bytes.decode("utf-8", errors="replace")
            else:
                body = await request.body()
                raw_content = body.decode("utf-8", errors="replace")
                filename = request.query_params.get("filename", "upload")

            if not raw_content.strip():
                return JSONResponse({"error": "Empty file"}, status_code=400)

            preserve_raw = request.query_params.get("preserve_raw", "").lower() in ("1", "true")
            resume = request.query_params.get("resume", "").lower() in ("1", "true")

        except Exception as e:
            return JSONResponse({"error": f"Failed to read upload: {e}"}, status_code=400)

        async def _run_import():
            try:
                await import_engine.start(raw_content, filename, preserve_raw, resume)
            except Exception as e:
                logger.error(f"Import failed: {e}")

        asyncio.create_task(_run_import())

        return JSONResponse({
            "status": "started",
            "filename": filename,
            "size_bytes": len(raw_content.encode()),
        })

    @mcp.custom_route("/api/import/status", methods=["GET"])
    async def api_import_status(request):
        """Get current import progress."""
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err
        return JSONResponse(get_import_engine().get_status())

    @mcp.custom_route("/api/import/pause", methods=["POST"])
    async def api_import_pause(request):
        """Pause the running import."""
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err
        import_engine = get_import_engine()
        if not import_engine.is_running:
            return JSONResponse({"error": "No import running"}, status_code=400)
        import_engine.pause()
        return JSONResponse({"status": "pause_requested"})

    @mcp.custom_route("/api/import/patterns", methods=["GET"])
    async def api_import_patterns(request):
        """Detect high-frequency patterns after import."""
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err
        try:
            patterns = await get_import_engine().detect_patterns()
            return JSONResponse({"patterns": patterns})
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    @mcp.custom_route("/api/import/results", methods=["GET"])
    async def api_import_results(request):
        """List recently imported/created buckets for review."""
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err
        try:
            limit = int(request.query_params.get("limit", "50"))
            all_buckets = await get_bucket_mgr().list_all(include_archive=False)
            all_buckets.sort(key=lambda b: b["metadata"].get("created", ""), reverse=True)
            results = []
            for b in all_buckets[:limit]:
                results.append({
                    "id": b["id"],
                    "name": b["metadata"].get("name", ""),
                    "content": b["content"][:300],
                    "type": b["metadata"].get("type", ""),
                    "domain": b["metadata"].get("domain", []),
                    "tags": b["metadata"].get("tags", []),
                    "importance": b["metadata"].get("importance", 5),
                    "created": b["metadata"].get("created", ""),
                })
            return JSONResponse({"buckets": results, "total": len(all_buckets)})
        except Exception as e:
            return JSONResponse({"error": str(e)}, status_code=500)

    @mcp.custom_route("/api/import/review", methods=["POST"])
    async def api_import_review(request):
        """Apply review decisions: mark buckets as important/noise/pinned."""
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "Invalid JSON"}, status_code=400)

        decisions = body.get("decisions", [])
        if not decisions:
            return JSONResponse({"error": "No decisions provided"}, status_code=400)

        bucket_mgr = get_bucket_mgr()
        applied = 0
        errors = 0
        for d in decisions:
            bid = d.get("bucket_id", "")
            action = d.get("action", "")
            if not bid or not action:
                continue
            try:
                if action == "important":
                    await bucket_mgr.update(bid, importance=9)
                elif action == "pin":
                    await bucket_mgr.update(bid, pinned=True)
                elif action == "noise":
                    await bucket_mgr.update(bid, resolved=True, importance=1)
                elif action == "delete":
                    file_path = bucket_mgr._find_bucket_file(bid)
                    if file_path:
                        os.remove(file_path)
                applied += 1
            except Exception as e:
                logger.warning(f"Review action failed for {bid}: {e}")
                errors += 1

        return JSONResponse({"applied": applied, "errors": errors})

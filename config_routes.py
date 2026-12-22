import os


def register_config_routes(
    *, mcp, require_auth, get_config, get_dehydrator, get_embedding_engine, base_dir: str
):
    @mcp.custom_route("/api/config", methods=["GET"])
    async def api_config_get(request):
        """Get current runtime config (safe fields only, API key masked)."""
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err
        config = get_config()
        dehy = config.get("dehydration", {})
        emb = config.get("embedding", {})
        api_key = dehy.get("api_key", "")
        masked_key = f"{api_key[:4]}...{api_key[-4:]}" if len(api_key) > 8 else ("***" if api_key else "")
        return JSONResponse({
            "dehydration": {
                "model": dehy.get("model", ""),
                "base_url": dehy.get("base_url", ""),
                "api_key_masked": masked_key,
                "max_tokens": dehy.get("max_tokens", 1024),
                "temperature": dehy.get("temperature", 0.1),
            },
            "embedding": {
                "enabled": emb.get("enabled", False),
                "model": emb.get("model", ""),
            },
            "merge_threshold": config.get("merge_threshold", 75),
            "transport": config.get("transport", "stdio"),
            "buckets_dir": config.get("buckets_dir", ""),
        })

    @mcp.custom_route("/api/config", methods=["POST"])
    async def api_config_update(request):
        """Hot-update runtime config. Optionally persist to config.yaml."""
        from starlette.responses import JSONResponse
        import yaml
        err = require_auth(request)
        if err:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)

        config = get_config()
        dehydrator = get_dehydrator()
        embedding_engine = get_embedding_engine()
        updated = []

        # --- Dehydration config ---
        if "dehydration" in body:
            d = body["dehydration"]
            dehy = config.setdefault("dehydration", {})
            for key in ("model", "base_url", "max_tokens", "temperature"):
                if key in d:
                    dehy[key] = d[key]
                    updated.append(f"dehydration.{key}")
            if "api_key" in d and d["api_key"]:
                dehy["api_key"] = d["api_key"]
                updated.append("dehydration.api_key")
            dehydrator.model = dehy.get("model", "deepseek-chat")
            dehydrator.base_url = dehy.get("base_url", "")
            dehydrator.api_key = dehy.get("api_key", "")
            if hasattr(dehydrator, "client") and dehydrator.api_key:
                from openai import AsyncOpenAI
                dehydrator.client = AsyncOpenAI(
                    api_key=dehydrator.api_key,
                    base_url=dehydrator.base_url,
                )

        # --- Embedding config ---
        if "embedding" in body:
            e = body["embedding"]
            emb = config.setdefault("embedding", {})
            if "enabled" in e:
                emb["enabled"] = bool(e["enabled"])
                embedding_engine.enabled = emb["enabled"]
                updated.append("embedding.enabled")
            if "model" in e:
                emb["model"] = e["model"]
                embedding_engine.model = emb["model"]
                updated.append("embedding.model")

        # --- Merge threshold ---
        if "merge_threshold" in body:
            config["merge_threshold"] = int(body["merge_threshold"])
            updated.append("merge_threshold")

        # --- Persist to config.yaml if requested ---
        if body.get("persist", False):
            config_path = os.path.join(base_dir, "config.yaml")
            try:
                save_config = {}
                if os.path.exists(config_path):
                    with open(config_path, "r", encoding="utf-8") as f:
                        save_config = yaml.safe_load(f) or {}

                if "dehydration" in body:
                    sc_dehy = save_config.setdefault("dehydration", {})
                    for key in ("model", "base_url", "max_tokens", "temperature"):
                        if key in body["dehydration"]:
                            sc_dehy[key] = body["dehydration"][key]

                if "embedding" in body:
                    sc_emb = save_config.setdefault("embedding", {})
                    for key in ("enabled", "model"):
                        if key in body["embedding"]:
                            sc_emb[key] = body["embedding"][key]

                if "merge_threshold" in body:
                    save_config["merge_threshold"] = int(body["merge_threshold"])

                tmp_path = config_path + ".tmp"
                try:
                    with open(tmp_path, "w", encoding="utf-8") as f:
                        yaml.dump(save_config, f, default_flow_style=False, allow_unicode=True)
                        f.flush()
                        os.fsync(f.fileno())
                    os.replace(tmp_path, config_path)
                except Exception:
                    try:
                        if os.path.exists(tmp_path):
                            os.remove(tmp_path)
                    except OSError:
                        pass
                    raise
                updated.append("persisted_to_yaml")
            except Exception as e:
                return JSONResponse({"error": f"persist failed: {e}", "updated": updated}, status_code=500)

        return JSONResponse({"updated": updated, "ok": True})

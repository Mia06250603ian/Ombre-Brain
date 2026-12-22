import os


def register_host_vault_routes(*, mcp, require_auth, base_dir: str):
    def _project_env_path() -> str:
        return os.path.join(base_dir, ".env")

    def _read_env_var(name: str) -> str:
        """Return current value of `name` from process env first, then .env file (best-effort)."""
        val = os.environ.get(name, "").strip()
        if val:
            return val
        env_path = _project_env_path()
        if not os.path.exists(env_path):
            return ""
        try:
            with open(env_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line or line.startswith("#") or "=" not in line:
                        continue
                    k, _, v = line.partition("=")
                    if k.strip() == name:
                        return v.strip().strip('"').strip("'")
        except Exception:
            pass
        return ""

    def _write_env_var(name: str, value: str) -> None:
        """
        Idempotent atomic upsert of `NAME=value` in project .env. Creates the file if missing.
        Preserves other entries verbatim. Quotes values containing spaces.
        """
        env_path = _project_env_path()
        quoted = f'"{value}"' if value and (" " in value or "#" in value) else value
        new_line = f"{name}={quoted}\n"

        lines: list[str] = []
        if os.path.exists(env_path):
            with open(env_path, "r", encoding="utf-8") as f:
                lines = f.readlines()

        replaced = False
        for i, raw in enumerate(lines):
            stripped = raw.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            k, _, _v = stripped.partition("=")
            if k.strip() == name:
                lines[i] = new_line
                replaced = True
                break
        if not replaced:
            if lines and not lines[-1].endswith("\n"):
                lines[-1] += "\n"
            lines.append(new_line)

        tmp_path = env_path + ".tmp"
        try:
            with open(tmp_path, "w", encoding="utf-8") as f:
                f.writelines(lines)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, env_path)
        except Exception:
            try:
                if os.path.exists(tmp_path):
                    os.remove(tmp_path)
            except OSError:
                pass
            raise

    @mcp.custom_route("/api/host-vault", methods=["GET"])
    async def api_host_vault_get(request):
        """Read the current OMBRE_HOST_VAULT_DIR (process env > project .env)."""
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err
        value = _read_env_var("OMBRE_HOST_VAULT_DIR")
        return JSONResponse({
            "value": value,
            "source": "env" if os.environ.get("OMBRE_HOST_VAULT_DIR", "").strip() else ("file" if value else ""),
            "env_file": _project_env_path(),
        })

    @mcp.custom_route("/api/host-vault", methods=["POST"])
    async def api_host_vault_set(request):
        """
        Persist OMBRE_HOST_VAULT_DIR to the project .env file.
        Body: {"value": "/path/to/vault"}  (empty string clears the entry)
        """
        from starlette.responses import JSONResponse
        err = require_auth(request)
        if err:
            return err
        try:
            body = await request.json()
        except Exception:
            return JSONResponse({"error": "invalid JSON"}, status_code=400)

        raw = body.get("value", "")
        if not isinstance(raw, str):
            return JSONResponse({"error": "value must be a string"}, status_code=400)
        value = raw.strip()

        if "\n" in value or "\r" in value or '"' in value or "'" in value:
            return JSONResponse({"error": "value must not contain quotes or newlines"}, status_code=400)

        try:
            _write_env_var("OMBRE_HOST_VAULT_DIR", value)
        except Exception as e:
            return JSONResponse({"error": f"failed to write .env: {e}"}, status_code=500)

        return JSONResponse({
            "ok": True,
            "value": value,
            "env_file": _project_env_path(),
            "note": "已写入 .env；需在宿主机执行 `docker compose down && docker compose up -d` 让新挂载生效。",
        })

    return _project_env_path, _read_env_var, _write_env_var

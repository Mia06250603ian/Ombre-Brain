import os


def register_static_page_routes(*, mcp, base_dir: str, logger):
    @mcp.custom_route("/dashboard", methods=["GET"])
    async def dashboard(request):
        """Serve the dashboard HTML page."""
        from starlette.responses import HTMLResponse
        dashboard_path = os.path.join(base_dir, "dashboard.html")
        try:
            with open(dashboard_path, "r", encoding="utf-8") as f:
                return HTMLResponse(f.read())
        except FileNotFoundError:
            return HTMLResponse("<h1>dashboard.html not found</h1>", status_code=404)

    @mcp.custom_route("/apple-touch-icon.png", methods=["GET"])
    @mcp.custom_route("/apple-touch-icon-precomposed.png", methods=["GET"])
    @mcp.custom_route("/favicon.png", methods=["GET"])
    async def apple_touch_icon(request):
        """
        主屏/标签页图标。**不需要登录** —— iOS 抓这张图时不带 cookie,加了鉴权就永远拿不到。
        它只是一张 13KB 的静态图,不含任何数据。
        ⚠️ `apple-touch-icon-precomposed.png` 那条别删:老一点的 iOS 会先要这个名字。
        ⚠️ 文件要在 `Dockerfile` 里 COPY,不然线上 404 而本地正常(同 galaxy.html 那个坑)。
        """
        from starlette.responses import Response
        icon_path = os.path.join(base_dir, "apple-touch-icon.png")
        try:
            with open(icon_path, "rb") as f:
                return Response(
                    f.read(),
                    media_type="image/png",
                    headers={"Cache-Control": "public, max-age=86400"},
                )
        except FileNotFoundError:
            return Response(status_code=404)
        except Exception as e:
            logger.warning("icon failed: %s", e)
            return Response(status_code=500)

    @mcp.custom_route("/galaxy", methods=["GET"])
    async def galaxy(request):
        """Serve the memory galaxy page (read-only star map of buckets)."""
        from starlette.responses import HTMLResponse
        galaxy_path = os.path.join(base_dir, "galaxy.html")
        try:
            with open(galaxy_path, "r", encoding="utf-8") as f:
                return HTMLResponse(f.read())
        except FileNotFoundError:
            return HTMLResponse("<h1>galaxy.html not found</h1>", status_code=404)
        except Exception as e:
            logger.warning("galaxy page failed: %s", e)
            return HTMLResponse("<h1>星图暂时打不开</h1>", status_code=500)

    @mcp.custom_route("/turbulence", methods=["GET"])
    async def turbulence(request):
        """Serve the memory drift page (read-only glyph field of buckets)."""
        from starlette.responses import HTMLResponse
        page_path = os.path.join(base_dir, "turbulence.html")
        try:
            with open(page_path, "r", encoding="utf-8") as f:
                return HTMLResponse(f.read())
        except FileNotFoundError:
            return HTMLResponse("<h1>turbulence.html not found</h1>", status_code=404)
        except Exception as e:
            logger.warning("turbulence page failed: %s", e)
            return HTMLResponse("<h1>记忆乱流暂时打不开</h1>", status_code=500)

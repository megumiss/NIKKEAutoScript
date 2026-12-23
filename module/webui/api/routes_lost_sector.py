"""迷失地区扩展资源的动态静态文件托管。

资源随 NIKKEAutoScriptResource 按需同步到 `data/resources/lost-sector/`，
启动时该目录可能尚未创建，同步期间也可能被原子替换，因此不能使用启动时固定的 StaticFiles 挂载，
改为按请求实时校验安全路径并返回 FileResponse。
"""

from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse

from module.campaign.world.catalog import DEFAULT_LOST_SECTOR_ROOT


async def asset(request: Request):
    """读取 `data/resources/lost-sector/` 下的单个静态文件，越界路径或资源未安装时返回 404。"""
    rel_path = str(request.path_params.get('path') or '').lstrip('/')
    if not rel_path or '\\' in rel_path or '\x00' in rel_path:
        return JSONResponse({'error': 'Invalid resource path.'}, status_code=400)
    try:
        root = DEFAULT_LOST_SECTOR_ROOT.resolve()
        if not root.is_dir():
            return JSONResponse({'error': 'Lost Sector resources not installed.'}, status_code=404)
        target = (root / rel_path).resolve()
        if not target.is_relative_to(root) or not target.is_file():
            return JSONResponse({'error': 'Lost Sector asset not found.'}, status_code=404)
        return FileResponse(target, headers={'Cache-Control': 'no-cache'})
    except OSError:
        return JSONResponse({'error': 'Lost Sector asset unavailable.'}, status_code=404)

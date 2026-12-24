"""实例章节观测及共享章节底图。"""

import asyncio
from pathlib import Path

from markdown_it import MarkdownIt

from starlette.responses import JSONResponse, Response

from module.campaign.collectible_store import CollectibleStore
from module.campaign.world.canvas import render_chapter_map_png
from module.logger import logger
from module.webui.process_manager import ProcessManager
from .deps import InstanceNotFound, validate_instance


NOTICE_DIRECTORY = Path(__file__).resolve().parents[2] / 'campaign' / 'notice'
NOTICE_LANGUAGES = ('zh-CN', 'en-US', 'ja-JP')


def read_notice(language='zh-CN'):
    """读取独立的主线注意事项 Markdown，并拆分标题、摘要和安全渲染的详细正文。

    只允许固定语言文件，未知语言及缺失翻译回退中文，不接受任意路径。开头的一级标题和
    首个摘要段落均可省略，余下 Markdown 作为展开正文；缺项返回空字符串，不丢弃正文。
    无标题时开头段落作为摘要，列表等其他块直接作为正文；每次请求重新读盘，不缓存文案。
    使用现有 markdown-it 依赖，禁用原始 HTML 和图片，避免执行脚本或自动加载远端图片。
    文件错误及完全空白的内容向路由报错，由路由隐藏提示而不影响推图配置或任务控制。
    """
    language = language if language in NOTICE_LANGUAGES else 'zh-CN'
    path = NOTICE_DIRECTORY / f'{language}.md'
    if not path.is_file() and language != 'zh-CN':
        path = NOTICE_DIRECTORY / 'zh-CN.md'
    content = path.read_text(encoding='utf-8-sig')
    renderer = MarkdownIt('commonmark', {'html': False}).disable('image')
    tokens = renderer.parse(content)
    title, summary = '', ''
    if len(tokens) >= 3 and tokens[0].type == 'heading_open' and tokens[0].tag == 'h1':
        title = tokens[1].content.strip()
        tokens = tokens[3:]
    if len(tokens) >= 3 and tokens[0].type == 'paragraph_open':
        summary = ''.join(' ' if token.type in ('softbreak', 'hardbreak') else token.content
                          for token in tokens[1].children
                          if token.type in ('text', 'code_inline', 'softbreak', 'hardbreak')).strip()
        tokens = tokens[3:]
    details_html = renderer.renderer.render(tokens, renderer.options, {})
    if not title and not summary and not details_html.strip():
        raise ValueError('注意事项内容为空。')
    return dict(title=title, summary=summary, details_html=details_html)


async def notice(request):
    """下发按界面语言读取的主线注意事项，编辑 Markdown 后刷新页面即可生效。

    文件读取与 Markdown 渲染放在线程中，响应禁止缓存；缺失或空白文案只关闭提示栏，
    不影响同页设置和启动按钮。语言严格映射至仓库自带文件，不暴露任意文件读取。
    """
    try:
        content = await asyncio.to_thread(read_notice, request.query_params.get('language', 'zh-CN'))
    except (OSError, UnicodeError, ValueError) as exc:
        logger.warning(f'自动主线注意事项不可用，隐藏提示栏：{exc}')
        content = None
    return JSONResponse({'notice': content}, headers={'Cache-Control': 'no-store'})


async def campaign(request):
    """返回指定实例最新的章节观测快照。

    快照由任务进程推送、进程管理器持有，实例没在跑时只有 running 为假而快照仍是上一次的值，
    界面据此区分「没有数据」和「数据已停更」。禁用缓存，避免轮询拿到旧快照。
    """
    name = request.path_params['name']
    try:
        validate_instance(name)
    except InstanceNotFound as exc:
        return JSONResponse({'error': str(exc)}, status_code=404)
    manager = ProcessManager._processes.get(name)
    snapshot = manager.latest_campaign if manager else None
    running = bool(manager and manager.alive)
    return JSONResponse(dict(snapshot=snapshot, running=running),
                        headers={'Cache-Control': 'no-store'})


async def map_image(request):
    """按章节实时渲染 3D bg_navi 正射底图 PNG（带内存 LRU 缓存），供界面叠加小队、敌人与目标点。

    普通与困难共用同一份 bg_navi 几何与朝向，全 51 章即开即用，无需静态 map.png。
    """
    try:
        validate_instance(request.path_params['name'])
        chapter = int(request.path_params['chapter'])
        png_bytes, digest, _ = await asyncio.to_thread(render_chapter_map_png, chapter)
    except InstanceNotFound as exc:
        return JSONResponse({'error': str(exc)}, status_code=404)
    except (OSError, ValueError, KeyError):
        return JSONResponse({'error': 'Chapter map unavailable.'}, status_code=404)
    return Response(
        content=png_bytes,
        media_type='image/png',
        headers={'Cache-Control': 'no-cache', 'ETag': digest},
    )


async def collectibles_overview(request):
    """返回指定实例全 51 章主线收集品总览（各章列表 OCR 进度与五态汇总）。"""
    name = request.path_params['name']
    try:
        validate_instance(name)
    except InstanceNotFound as exc:
        return JSONResponse({'error': str(exc)}, status_code=404)
    difficulty = request.query_params.get('difficulty', 'normal').lower()
    if difficulty not in ('normal', 'hard'):
        return JSONResponse({'error': 'Invalid difficulty.'}, status_code=400)
    try:
        payload = await asyncio.to_thread(lambda: CollectibleStore(name).build_overview(difficulty))
    except (OSError, ValueError, KeyError) as exc:
        return JSONResponse({'error': str(exc)}, status_code=503)
    return JSONResponse(payload, headers={'Cache-Control': 'no-store'})


async def collectibles_chapter(request):
    """返回指定章节的补漏地图数据（收集品 2D 点位/五态/原因、EX 与设施标注）。"""
    name = request.path_params['name']
    try:
        validate_instance(name)
        chapter = int(request.path_params['chapter'])
    except InstanceNotFound as exc:
        return JSONResponse({'error': str(exc)}, status_code=404)
    except ValueError:
        return JSONResponse({'error': 'Invalid chapter.'}, status_code=400)
    difficulty = request.query_params.get('difficulty', 'normal').lower()
    if difficulty not in ('normal', 'hard'):
        return JSONResponse({'error': 'Invalid difficulty.'}, status_code=400)
    try:
        payload = await asyncio.to_thread(lambda: CollectibleStore(name).build_chapter_detail(difficulty, chapter))
    except (OSError, ValueError, KeyError) as exc:
        return JSONResponse({'error': str(exc)}, status_code=404)
    return JSONResponse(payload, headers={'Cache-Control': 'no-store'})


async def collectibles_update_item(request):
    """手动更新单个收集品状态（confirmed / uncollected 等），方便用户补漏后同步。"""
    name = request.path_params['name']
    try:
        validate_instance(name)
        chapter = int(request.path_params['chapter'])
        body = await request.json()
    except InstanceNotFound as exc:
        return JSONResponse({'error': str(exc)}, status_code=404)
    except (ValueError, TypeError):
        return JSONResponse({'error': 'Invalid request payload.'}, status_code=400)
    difficulty = str(body.get('difficulty', 'normal')).lower()
    item_id = str(body.get('item_id', '')).strip()
    status = str(body.get('status', 'uncollected')).strip()
    if difficulty not in ('normal', 'hard') or not item_id:
        return JSONResponse({'error': 'Invalid difficulty or item_id.'}, status_code=400)
    try:
        def _update():
            store = CollectibleStore(name)
            store.set_item_manual(difficulty, chapter, item_id, status)
            return store.build_chapter_detail(difficulty, chapter)

        detail = await asyncio.to_thread(_update)
    except (OSError, ValueError, KeyError) as exc:
        return JSONResponse({'error': str(exc)}, status_code=400)
    return JSONResponse(detail, headers={'Cache-Control': 'no-store'})


async def collectibles_reset_chapter(request):
    """清空指定章节的单点收集记录，便于下次运行重新扫描补漏。"""
    name = request.path_params['name']
    try:
        validate_instance(name)
        chapter = int(request.path_params['chapter'])
        body = await request.json()
    except InstanceNotFound as exc:
        return JSONResponse({'error': str(exc)}, status_code=404)
    except (ValueError, TypeError):
        body = {}
    difficulty = str(body.get('difficulty', 'normal')).lower()
    clear_list = bool(body.get('clear_list_progress', False))
    if difficulty not in ('normal', 'hard'):
        return JSONResponse({'error': 'Invalid difficulty.'}, status_code=400)
    try:
        def _reset():
            store = CollectibleStore(name)
            store.reset_chapter(difficulty, chapter, clear_list_progress=clear_list)
            return store.build_chapter_detail(difficulty, chapter)

        detail = await asyncio.to_thread(_reset)
    except (OSError, ValueError, KeyError) as exc:
        return JSONResponse({'error': str(exc)}, status_code=400)
    return JSONResponse(detail, headers={'Cache-Control': 'no-store'})

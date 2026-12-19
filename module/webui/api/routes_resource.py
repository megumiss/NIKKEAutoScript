"""资源仓库的状态查询、全局仓库配置、按模块同步与卸载接口。"""

import asyncio
import json

from starlette.requests import Request
from starlette.responses import JSONResponse

from module.config.config_generated import GeneratedConfig
from module.config.deep import deep_get
from module.webui.api.deps import InstanceNotFound, validate_instance
from module.webui.resource import resource_manager
from module.webui.setting import State


def _repository(request: Request):
    """解析本次请求使用的资源仓库地址；优先使用全局配置，缺失时回退到实例或默认配置。"""
    name = request.path_params.get('name')
    fallback = GeneratedConfig.CampaignSettings_ResourceRepository
    if name:
        validate_instance(name)
        config = State.config_updater.read_file(name)
        fallback = deep_get(
            config,
            'AutoMainStory.CampaignSettings.ResourceRepository',
            default=fallback,
        )
    return resource_manager.configured_repository(fallback=fallback)


async def _read_json_body(request: Request) -> dict:
    """读取可选 JSON 请求体；空请求体返回空字典，格式非法时抛 ValueError。"""
    raw = await request.body()
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw.decode('utf-8'))
    except (UnicodeDecodeError, ValueError) as exc:
        raise ValueError(f'请求体 JSON 无效：{exc}') from None
    if not isinstance(data, dict):
        raise ValueError('请求体必须是 JSON 对象。')
    return data


async def status(request: Request):
    """查询扩展资源的本地安装状态、远端版本与后台同步进度。"""
    # check=0 只读本地与缓存的远端信息，供同步过程中的轮询使用，避免每次都访问远端。
    check = request.query_params.get('check', '1') != '0'
    try:
        repository = _repository(request)
    except InstanceNotFound as exc:
        return JSONResponse({'error': str(exc)}, status_code=404)
    result = await asyncio.to_thread(resource_manager.status, check, repository)
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


async def sync(request: Request):
    """触发一次后台资源同步，立即返回而不等待完成。

    可选 JSON 参数：
    - modules: 指定模块键列表（Git 模式下按需同步；Mirror酱模式忽略并走全量/增量统一同步）
    - mode: 'add'（默认，在已装模块基础上追加）或 'set'（精确同步给定集合）
    - repository: 本次同时保存并使用的全局资源仓库地址
    """
    try:
        repository = _repository(request)
        body = await _read_json_body(request)
    except InstanceNotFound as exc:
        return JSONResponse({'error': str(exc)}, status_code=404)
    except ValueError as exc:
        return JSONResponse({'status': 'error', 'message': str(exc)}, status_code=400)

    if body.get('repository'):
        try:
            repository = resource_manager.set_repository(body['repository'])
        except ValueError as exc:
            return JSONResponse({'status': 'error', 'message': str(exc)}, status_code=400)

    modules = body.get('modules')
    mode = body.get('mode', 'add')
    try:
        started = resource_manager.start_sync(repository=repository, modules=modules, mode=mode)
    except ValueError as exc:
        return JSONResponse({'status': 'error', 'message': str(exc)}, status_code=400)

    if not started:
        return JSONResponse({'status': 'error', 'message': '资源同步正在进行。'}, status_code=409)
    return JSONResponse({'status': 'success'})


async def uninstall(request: Request):
    """卸载指定资源模块并返回更新后的本地状态，同步进行中时返回 409。"""
    try:
        body = await _read_json_body(request)
    except ValueError as exc:
        return JSONResponse({'status': 'error', 'message': str(exc)}, status_code=400)
    modules = body.get('modules')
    try:
        result = await asyncio.to_thread(resource_manager.uninstall_modules, modules)
    except ValueError as exc:
        code = 409 if '正在进行' in str(exc) else 400
        return JSONResponse({'status': 'error', 'message': str(exc)}, status_code=code)
    except OSError as exc:
        return JSONResponse({'status': 'error', 'message': f'卸载资源失败：{exc}'}, status_code=500)
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})


async def update_config(request: Request):
    """保存全局资源仓库地址并立即返回重新检查后的资源状态。"""
    try:
        body = await _read_json_body(request)
        repository = resource_manager.set_repository(body.get('repository'))
    except ValueError as exc:
        return JSONResponse({'status': 'error', 'message': str(exc)}, status_code=400)
    result = await asyncio.to_thread(resource_manager.status, True, repository)
    return JSONResponse(result, headers={'Cache-Control': 'no-store'})

"""Route registration and static SPA mount."""

from pathlib import Path

from starlette.responses import HTMLResponse
from starlette.routing import Mount, Route, WebSocketRoute
from starlette.staticfiles import StaticFiles

from module.logger import logger
from module.webui.security_entry import entry_info, regenerate_entry
from . import routes_migration
from . import (routes_bla, routes_calendar, routes_campaign, routes_config, routes_console, routes_cookie_sync,
               routes_deploy, routes_device,
               routes_instances, routes_logs, routes_lost_sector, routes_maintenance, routes_notify, routes_preview,
               routes_proxy, routes_resource,
               routes_schedule, routes_search, routes_serial, routes_stats, routes_system, routes_tasks, routes_tools, ws)


def create_spa_mount():
    dist = Path(__file__).resolve().parents[3] / 'webui' / 'dist'
    if dist.is_dir() and (dist / 'index.html').is_file():
        return Mount('/app', app=StaticFiles(directory=str(dist), html=True), name='spa')
    logger.warning(f'SPA build output not found: {dist}')
    async def missing(_):
        return HTMLResponse('<h1>NKAS UI is not built</h1><p>Please update the application completely.</p>', status_code=503)
    return Route('/app/{path:path}', missing)


def mount_api(app):
    app.add_middleware(routes_migration.MigrationMiddleware)
    routes = [
        Route('/api/security/entry', entry_info, methods=['GET']),
        Route('/api/security/entry/regenerate', regenerate_entry, methods=['POST']),
        Route('/api/campaign/notice', routes_campaign.notice, methods=['GET']),
        Route('/api/resource', routes_resource.status, methods=['GET']),
        Route('/api/resource/sync', routes_resource.sync, methods=['POST']),
        Route('/api/resource/uninstall', routes_resource.uninstall, methods=['POST']),
        Route('/api/resource/config', routes_resource.update_config, methods=['PATCH']),
        Route('/api/lost-sector/assets/{path:path}', routes_lost_sector.asset, methods=['GET']),
        Route('/api/instances', routes_instances.instances, methods=['GET']),
        Route('/api/instances', routes_instances.create, methods=['POST']),
        Route('/api/avatars', routes_instances.avatar_list, methods=['GET']),
        Route('/api/instances/migrate', routes_migration.migrate, methods=['POST']),
        Route('/api/instances/import', routes_instances.import_config, methods=['POST']),
        Route('/api/instances/order', routes_instances.reorder, methods=['POST']),
        Route('/api/instances/{name:str}/rename', routes_instances.rename, methods=['POST']),
        Route('/api/calendar', routes_calendar.calendar, methods=['GET']),
        Route('/api/cookie-sync/request', routes_cookie_sync.request_sync, methods=['POST']),
        Route('/api/cookie-sync/request', routes_cookie_sync.options, methods=['OPTIONS']),
        Route('/api/cookie-sync/pending', routes_cookie_sync.pending_requests, methods=['GET']),
        Route('/api/cookie-sync/status/{request_id:str}', routes_cookie_sync.status, methods=['GET']),
        Route('/api/cookie-sync/status/{request_id:str}', routes_cookie_sync.options, methods=['OPTIONS']),
        Route('/api/cookie-sync/{request_id:str}/confirm', routes_cookie_sync.confirm, methods=['POST']),
        Route('/api/cookie-sync/{request_id:str}/reject', routes_cookie_sync.reject, methods=['POST']),
        Route('/api/maintenance', routes_maintenance.maintenance, methods=['GET']),
        Route('/api/restart', routes_system.restart, methods=['POST']),
        Route('/api/update', routes_system.update, methods=['POST']),
        Route('/api/update/check', routes_system.check_update, methods=['POST']),
        Route('/api/rotate', routes_system.rotate, methods=['POST']),
        Route('/api/system/status', routes_system.status, methods=['GET']),
        Route('/api/system/update', routes_system.update_status, methods=['GET']),
        Route('/api/system/remote', routes_system.remote_status, methods=['GET']),
        Route('/api/system/notices', routes_system.notices, methods=['GET']),
        Route('/api/system/notices/read', routes_system.read_announcements, methods=['POST']),
        Route('/api/system/notices/{key:str}/dismiss', routes_system.dismiss_notice, methods=['POST']),
        Route('/api/system/monitors', routes_system.monitors, methods=['GET']),
        Route('/api/system/vdd/status', routes_system.vdd_status, methods=['GET']),
        Route('/api/system/vdd/{action:str}', routes_system.vdd_set, methods=['POST']),
        Route('/api/system/pick-path', routes_system.pick_path, methods=['POST']),
        Route('/api/system/language', routes_system.set_language, methods=['POST']),
        Route('/api/system/theme', routes_system.set_theme, methods=['POST']),
        Route('/api/system/deploy', routes_deploy.deploy_schema, methods=['GET']),
        Route('/api/system/deploy', routes_deploy.deploy_patch, methods=['PATCH']),
        Route('/api/system/deploy/reset', routes_deploy.deploy_reset, methods=['POST']),
        Route('/api/serial/state', routes_serial.state, methods=['GET']),
        Route('/api/serial/reset', routes_serial.reset, methods=['POST']),
        Route('/api/adb/devices', routes_device.devices, methods=['GET']),
        Route('/api/system/logs/files', routes_logs.log_files, methods=['GET']),
        Route('/api/system/logs/download', routes_logs.log_download, methods=['GET']),
        Route('/api/system/logs', routes_logs.log_query, methods=['GET']),
        Route('/api/proxy/links', routes_proxy.proxy_links, methods=['GET']),
        Route('/api/proxy', routes_proxy.proxy, methods=['GET']),
        Route('/api/search', routes_search.search, methods=['GET']),
        Route('/api/tools/hosts', routes_tools.hosts_state, methods=['GET']),
        Route('/api/tools/hosts', routes_tools.hosts_update, methods=['POST']),
        Route('/api/tools/shortcuts', routes_tools.shortcuts_state, methods=['GET']),
        Route('/api/tools/shortcuts', routes_tools.shortcuts_update, methods=['POST']),
        Route('/api/tools/game_world', routes_tools.game_world_state, methods=['GET']),
        Route('/api/tools/game_world', routes_tools.game_world_update, methods=['POST']),
        Route('/api/tools/game_clone', routes_tools.game_clone_info, methods=['GET']),
        Route('/api/tools/game_clone', routes_tools.game_clone_start, methods=['POST']),
        Route('/api/tools/game_clone/cancel', routes_tools.game_clone_cancel, methods=['POST']),
        Route('/api/tools/game_clone/delete', routes_tools.game_clone_delete, methods=['POST']),
        Route('/api/tools/game_clone/repair', routes_tools.game_clone_repair, methods=['POST']),
        Route('/api/tools/virtual_mouse_driver', routes_tools.virtual_mouse_driver_state, methods=['GET']),
        Route('/api/tools/virtual_mouse_driver', routes_tools.virtual_mouse_driver_update, methods=['POST']),
        Route('/api/{name:str}/start', routes_instances.start, methods=['POST']),
        Route('/api/{name:str}/stop', routes_instances.stop, methods=['POST']),
        Route('/api/{name:str}/remark', routes_instances.remark, methods=['POST']),
        Route('/api/{name:str}/avatar', routes_instances.set_avatar, methods=['POST']),
        Route('/api/{name:str}/export', routes_instances.export, methods=['GET']),
        Route('/api/{name:str}/schema', routes_config.schema, methods=['GET']),
        Route('/api/{name:str}/event-info', routes_config.event_info, methods=['GET']),
        Route('/api/{name:str}/config', routes_config.config, methods=['GET']),
        Route('/api/{name:str}/config', routes_config.patch_config, methods=['PATCH', 'POST']),
        Route('/api/{name:str}/queue', routes_tasks.queue, methods=['GET']),
        Route('/api/{name:str}/schedule', routes_schedule.schedule, methods=['GET']),
        Route('/api/{name:str}/schedule/save', routes_schedule.save_schedule, methods=['POST']),
        Route('/api/{name:str}/schedule/reset', routes_schedule.reset_schedule, methods=['POST']),
        Route('/api/{name:str}/schedule/reset-next-run', routes_schedule.reset_next_run, methods=['POST']),
        Route('/api/{name:str}/warehouse', routes_stats.warehouse, methods=['GET']),
        Route('/api/{name:str}/interception/stats', routes_stats.interception_stats, methods=['GET', 'PATCH']),
        Route('/api/{name:str}/interception/import', routes_stats.import_interception, methods=['POST']),
        Route('/api/{name:str}/notify/test', routes_notify.test_notify, methods=['POST']),
        Route('/api/{name:str}/notify/providers', routes_notify.providers, methods=['GET']),
        Route('/api/{name:str}/notify/config', routes_notify.save_config, methods=['POST']),
        Route('/api/{name:str}/physical_device/resolution', routes_device.resolution, methods=['POST']),
        Route('/api/{name:str}/bla/login', routes_bla.login_start, methods=['POST']),
        Route('/api/{name:str}/bla/login/status', routes_bla.login_status, methods=['GET']),
        Route('/api/{name:str}/bla/login/shot', routes_bla.login_shot, methods=['GET']),
        Route('/api/{name:str}/bla/login/drag', routes_bla.login_drag, methods=['POST']),
        Route('/api/{name:str}/bla/login/cancel', routes_bla.login_cancel, methods=['POST']),
        Route('/api/{name:str}/bla/bind', routes_bla.bind_to_bot, methods=['POST']),
        Route('/api/{name:str}/screenshot', routes_preview.screenshot, methods=['GET']),
        Route('/api/{name:str}/campaign', routes_campaign.campaign, methods=['GET']),
        Route('/api/{name:str}/campaign/map/{chapter:int}', routes_campaign.map_image, methods=['GET']),
        Route('/api/{name:str}/campaign/collectibles', routes_campaign.collectibles_overview, methods=['GET']),
        Route('/api/{name:str}/campaign/collectibles/{chapter:int}', routes_campaign.collectibles_chapter, methods=['GET']),
        Route('/api/{name:str}/campaign/collectibles/{chapter:int}/item', routes_campaign.collectibles_update_item, methods=['POST']),
        Route('/api/{name:str}/campaign/collectibles/{chapter:int}/reset', routes_campaign.collectibles_reset_chapter, methods=['POST']),
        Route('/api/{name:str}/scrcpy', routes_preview.scrcpy, methods=['GET']),
        Route('/api/{name:str}/virtual-display', routes_preview.virtual_display, methods=['GET']),
        Route('/api/{name:str}/task/{task:str}/run', routes_tasks.run_task, methods=['POST']),
        Route('/api/{name:str}/tool/{task:str}/start', routes_tasks.start_tool, methods=['POST']),
        Route('/api/{name:str}', routes_instances.delete, methods=['DELETE']),
        WebSocketRoute('/ws/console', routes_console.console_socket),
        WebSocketRoute('/ws/state', ws.state_socket),
        WebSocketRoute('/ws/{name:str}/scrcpy', routes_preview.scrcpy_socket),
        WebSocketRoute('/ws/{name:str}/log', ws.log_socket),
        WebSocketRoute('/ws/{name:str}/queue', ws.queue_socket),
        Mount('/avatars', app=StaticFiles(directory='./assets/gui/avatars'), name='avatars'),
        create_spa_mount(),
    ]
    app.router.routes.extend(routes)

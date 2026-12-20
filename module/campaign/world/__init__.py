"""3D 章节世界模型、NavMesh 寻路与 WebUI 正射底图渲染包。"""

from module.campaign.world.canvas import ChapterCanvas, get_chapter_canvas, render_chapter_map_png
from module.campaign.world.catalog import (
    CHAPTER_NAMES_FILE,
    DEFAULT_CAMPAIGN_DATA_ROOT,
    DEFAULT_CAMPAIGN_MODELS_ROOT,
    DEFAULT_LOST_SECTOR_ROOT,
    RESOURCE_ROOT,
    available_chapters,
    load_chapter_world,
    load_manifest,
    verify_package,
)
from module.campaign.world.navmesh import NavMesh, NavPath, NavSegment
from module.campaign.world.schema import (
    CameraSpec,
    ChapterWorld,
    DoorObj,
    ItemObj,
    MinimapCameraSpec,
    PortalObj,
    PortalPair,
    StageNode,
    TriggerObj,
)

__all__ = [
    'CHAPTER_NAMES_FILE',
    'CameraSpec',
    'ChapterCanvas',
    'ChapterWorld',
    'DEFAULT_CAMPAIGN_DATA_ROOT',
    'DEFAULT_CAMPAIGN_MODELS_ROOT',
    'DEFAULT_LOST_SECTOR_ROOT',
    'DoorObj',
    'ItemObj',
    'MinimapCameraSpec',
    'NavMesh',
    'NavPath',
    'NavSegment',
    'PortalObj',
    'PortalPair',
    'RESOURCE_ROOT',
    'StageNode',
    'TriggerObj',
    'available_chapters',
    'get_chapter_canvas',
    'load_chapter_world',
    'load_manifest',
    'render_chapter_map_png',
    'verify_package',
]

"""运行地图与本地采集、诊断数据使用分离的目录。

正式推图按这里的常量找章节地图包和模型包；采集、重建、诊断的本地数据在另一棵目录下，不随主项目提交。
路径按本文件位置回推仓库根（parents[3] 是仓库根），移动本文件要同步改层数。
"""

from pathlib import Path


CHAPTER_NAMES_FILE = Path(__file__).with_name('chapter_names.json')
MAPS_ROOT = Path(__file__).resolve().parents[3] / 'data' / 'chapter_maps'
# 运行资源来自独立仓库；data/resources 是本地同步副本，不随主项目提交。
# maps/ 为章节地图，models/campaign/ 为推图模型及元数据，lost-sector/ 为迷失地区攻略与地图资源。
RESOURCE_ROOT = MAPS_ROOT.parent / 'resources'
RESOURCE_CONFIG_FILE = MAPS_ROOT.parent / 'resource_config.json'
DEFAULT_MAPS_ROOT = RESOURCE_ROOT / 'maps'
DEFAULT_MODELS_ROOT = RESOURCE_ROOT / 'models' / 'campaign'
DEFAULT_LOST_SECTOR_ROOT = RESOURCE_ROOT / 'lost-sector'
LOCAL_MAPS_ROOT = MAPS_ROOT / 'local'
DEFAULT_CAPTURE_ROOT = LOCAL_MAPS_ROOT / 'captures'


def local_package_dir(package):
    """将分发地图的辅助输出放到本地目录，显式指定的其他地图包保持原有行为。"""
    package = Path(package).resolve()
    if package.is_relative_to(DEFAULT_MAPS_ROOT.resolve()):
        return LOCAL_MAPS_ROOT / 'packages' / package.relative_to(DEFAULT_MAPS_ROOT.resolve())
    return package

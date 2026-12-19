"""把本地迷失地区地图查看器的游戏渲染资产转换为 SPA 静态资源。

数据源为工作区级 `lost-sector-map` 目录：`data/maps.js` 提供透视相机、世界坐标、
对象类型与动态图层所需字段，`assets/maps` 与 `assets/props` 提供地形和静态模型
透明图层，`previews/maps` 提供带完整光效的目录缩略图。脚本只做格式压缩和裁剪：
地图主体转成带透明通道的 WebP，目录图缩放为轻量 WebP，并把浏览器需要的场景字段
拆成逐关 JSON，避免首屏一次加载近 1 MB 的全局脚本。

用法：
    python dev_tools/lost_sector/prepare_visual_assets.py
    python dev_tools/lost_sector/prepare_visual_assets.py --source <lost-sector-map目录>
"""

from __future__ import annotations

import argparse
import json
import shutil
from pathlib import Path
from typing import Any

from PIL import Image

DEFAULT_SOURCE = Path(__file__).resolve().parents[3] / 'lost-sector-map'
DEFAULT_OUTPUT = Path(__file__).resolve().parents[2] / 'data' / 'resources' / 'lost-sector'
SCENE_GROUPS = (
    'plates', 'doors', 'portals', 'terminals', 'rockClusters', 'hardRocks', 'bridges',
    'raptureClusters', 'carryBoxes', 'hackBoxes', 'bombBoxes', 'capacityPads', 'goals', 'actors',
)
SCENE_FIELDS = ('id', 'version', 'width', 'height', 'base', 'ground', 'camera', 'miniGrid', 'members', 'squads', 'extra', 'links', 'portalSets')

def load_maps(source: Path) -> list[dict[str, Any]]:
    """解析 `window.MAPS=[...];` 脚本并返回全部 48 张地图的场景对象。"""
    text = (source / 'data' / 'maps.js').read_text(encoding='utf-8-sig').strip()
    start, end = text.find('['), text.rfind(']')
    if start < 0 or end < start:
        raise ValueError('maps.js 中未找到地图数组')
    return json.loads(text[start:end + 1])


def compact_scene(raw: dict[str, Any]) -> dict[str, Any]:
    """裁剪场景元数据，只保留透视投影、缩略图和动态图层需要的字段。"""
    result = {key: raw.get(key) for key in SCENE_FIELDS if key in raw}
    for group in SCENE_GROUPS:
        result[group] = raw.get(group, []) if isinstance(raw.get(group), list) else []
    return result


def convert_image(src: Path, dst: Path, *, size: tuple[int, int] | None = None, quality: int = 88) -> None:
    """把 PNG 转成 WebP；指定尺寸时使用等比缩放并保留透明通道。"""
    dst.parent.mkdir(parents=True, exist_ok=True)
    with Image.open(src) as opened:
        image = opened.convert('RGBA' if opened.mode in ('RGBA', 'LA', 'P') else 'RGB')
        if size is not None:
            image.thumbnail(size, Image.Resampling.LANCZOS)
        image.save(dst, 'WEBP', quality=quality, method=6)


def make_preview(source: Path, map_id: str, dst: Path) -> None:
    """优先压缩带灯光效果的 2000×1375 地图预览；缺失时以地形与道具叠出缩略图。"""
    rendered = source / 'previews' / 'maps' / f'{map_id}.png'
    if rendered.exists():
        convert_image(rendered, dst, size=(600, 412), quality=84)
        return
    width, height = 600, 412
    canvas = Image.new('RGBA', (width, height), (10, 24, 32, 255))
    for part in ('maps', 'props'):
        path = source / 'assets' / part / f'{map_id}.png'
        if path.exists():
            with Image.open(path) as opened:
                layer = opened.convert('RGBA')
                layer.thumbnail((width, height), Image.Resampling.LANCZOS)
                canvas.alpha_composite(layer, ((width - layer.width) // 2, (height - layer.height) // 2))
    dst.parent.mkdir(parents=True, exist_ok=True)
    canvas.convert('RGB').save(dst, 'WEBP', quality=84, method=6)


def prepare(source: Path, output: Path) -> None:
    """执行全部地图主体、道具层、预览图和场景元数据转换。"""
    maps = load_maps(source)
    scene_dir = output / 'scenes'
    map_dir = output / 'maps'
    prop_dir = output / 'props'
    preview_dir = output / 'previews'
    icon_dir = output / 'icons'
    for directory in (scene_dir, map_dir, prop_dir, preview_dir, icon_dir):
        directory.mkdir(parents=True, exist_ok=True)

    for raw in maps:
        map_id = str(raw['id'])
        (scene_dir / f'{map_id}.json').write_text(
            json.dumps(compact_scene(raw), ensure_ascii=False, separators=(',', ':')),
            encoding='utf-8',
        )
        convert_image(source / 'assets' / 'maps' / f'{map_id}.png', map_dir / f'{map_id}.webp', quality=90)
        convert_image(source / 'assets' / 'props' / f'{map_id}.png', prop_dir / f'{map_id}.webp', quality=90)
        make_preview(source, map_id, preview_dir / f'{map_id}.webp')

    icon_sources = sorted((source / 'assets' / 'icons').glob('*.png'))
    for src in icon_sources:
        shutil.copy2(src, icon_dir / src.name)
    print(f'已生成 {len(maps)} 张地图 WebP、道具层、目录预览、{len(icon_sources)} 个图标和场景 JSON。')


def main() -> int:
    """解析命令行参数并执行资源转换。"""
    parser = argparse.ArgumentParser(description='准备迷失地区游戏地图渲染资产')
    parser.add_argument('--source', type=Path, default=DEFAULT_SOURCE)
    parser.add_argument('--output', type=Path, default=DEFAULT_OUTPUT)
    args = parser.parse_args()
    prepare(args.source, args.output)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

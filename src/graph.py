"""关系图渲染：把「谁抽到了谁」画成一张静态 PNG。

布局用纯 Python 手写的 Fruchterman-Reingold 风格力导向模拟（斥力 1/d²、
引力线性、向心力、降温），不使用 networkx，也不使用随机数——同一份输入
永远得到同一张图，调用方可以放心缓存。

任何一步失败（没装 Pillow、找不到中文字体、参数异常、绘制异常）都返回
``None``，由调用方回退到文字版，绝不抛异常。
"""

from __future__ import annotations

import io
import logging
import math
import os
import urllib.request
from concurrent.futures import ThreadPoolExecutor

try:  # AstrBot 运行时用框架 logger；脱离框架（单测/脚本）退回标准 logging
    from astrbot.api import logger
except Exception:  # pragma: no cover - 仅在框架外触发
    logger = logging.getLogger("astrbot-plugin-identity.graph")

try:
    from PIL import Image, ImageColor, ImageDraw, ImageFont

    _PIL_AVAILABLE = True
except ImportError:  # pragma: no cover - 依赖缺失时整条链路回退文字版
    _PIL_AVAILABLE = False

# ---------------------------------------------------------------- 常量（可调）

# 画布 / 排版
BACKGROUND_COLOR = "#FFFFFF"
TEXT_COLOR = "#333333"
SUBTLE_TEXT_COLOR = "#666666"
NODE_STROKE_COLOR = "#D0D4DA"
NODE_FILL_COLORS = ("#EAF2FF", "#E9F7EF", "#FFF3E0", "#F3E9FF", "#E8F6F8", "#FDECEF")
NODE_INITIAL_COLOR = "#4A5568"

SUPERSAMPLE = 2  # 超采样倍数，画完再缩小以获得抗锯齿
PADDING = 56  # 画布四周留白
EDGE_MARGIN = 48  # 给向外弯曲的连线预留的包围盒余量
TITLE_HEIGHT = 72  # 顶部标题区高度
TITLE_FONT_SIZE = 30
LEGEND_FONT_SIZE = 18
LEGEND_SWATCH = 18
LEGEND_ITEM_GAP = 28
LEGEND_LINE_HEIGHT = 34
LEGEND_TOP_GAP = 26

# 节点
NODE_RADIUS = 32
NODE_GAP = 46  # 两节点圆心最小间距 = 2*半径 + 该间隙（名字不互相压住）
NAME_CLEARANCE = 26  # 两个名字横向至少留出的间距
NAME_FONT_SIZE = 18
NAME_MAX_CHARS = 8
NAME_TOP_GAP = 8
NAME_STROKE = 2  # 名字白色描边宽度，线条穿过时保证可读
INITIAL_FONT_SIZE = 26

# 连线
EDGE_WIDTH = 2
EDGE_LABEL_FONT_SIZE = 16
EDGE_LABEL_PADDING = 6
ARROW_SIZE = 12
ARROW_GAP = 3  # 箭头尖端离目标圆周的距离
BEND_RATIO = 0.22  # 弯曲幅度 = 弦长 * 该比例
CURVE_SEGMENTS = 28

# 绕开第三方节点：候选弯曲倍数（0 = 直线），两侧都试，取穿圆最少且 |弯曲| 最小者
BEND_CANDIDATES = tuple(
    [0.0] + [sign * step * 0.5 for step in range(1, 13) for sign in (1.0, -1.0)]
)  # 0、±0.5、±1 … ±6，按 |弯曲| 升序；第一个零穿圆的就是最优解
NODE_AVOID_MARGIN = 6  # 判定「弦/曲线穿过节点圆」时在半径外再加的余量
BEND_MAX_STEPS = 6  # 候选里最大弯曲倍数（与 BEND_CANDIDATES 对应）

# 密集场景降噪
DENSE_EDGE_THRESHOLD = 40  # 边数超过该值：线宽降为 1px、线上标签全部关闭
DENSE_EDGE_WIDTH = 1
EDGE_ALPHA = 0.65  # 短边透明度，重叠处仍能分辨走向
EDGE_ALPHA_LONG = 0.18  # 长边透明度：横穿图心的长边调淡，局部关系才清楚
LONG_EDGE_RATIO = 0.55  # 弦长超过图对角线该比例算长边（长边朝外弯 + 调淡）
BUNDLE_GAP = 5  # 同一对节点的多条边并排成束时的间距（px）
DENSITY_SCALE_MAX = 2.2  # 按密度放大斥力/理想长度的上限
DENSITY_EDGE_PER_NODE = 2.0  # 平均每个节点的边数超过该值后开始放大
DENSITY_SCALE_STEP = 0.3  # 平均边数每多 1，放大系数增加多少
SELF_LOOP_RATIO = 0.6  # 自环半径 = 节点半径 * 该比例
SELF_LOOP_SEGMENTS = 24
SELF_LOOP_START = -35.0  # 自环起止角（度，数学坐标系，逆时针）
SELF_LOOP_END = 215.0

# 连通分量排布
COMPONENT_GAP = 20  # 不同分量包围盒之间的间隙（越小越紧凑）
COMPONENT_MARGIN = 24  # 跨分量最小圆心距超出「分量内部最大圆心距」的安全余量
COMPONENT_MAX_DIAMETER = 460.0  # 多分量场景下单分量内部最大圆心距上限（超出则等比压缩）
COMPONENT_MAX_PER_ROW = 4  # 分量网格排布时每行最多几个

# 力导向参数
REPULSION = 60000.0  # 斥力系数：位移 = REPULSION / d²
ATTRACTION = 0.04  # 引力系数：位移 = ATTRACTION * (d - IDEAL_LENGTH)
IDEAL_LENGTH = 230.0  # 边的自然长度
CENTER_FORCE = 0.012  # 向心力系数：位移 = CENTER_FORCE * 到中心距离
INITIAL_TEMP = 60.0  # 初始温度 = 单轮位移上限
MIN_DIST = 1.0
COLLISION_PASSES = 300  # 收敛后再做几轮纯碰撞修正，保证圆绝不重叠

# 头像
AVATAR_TIMEOUT = 3
AVATAR_MAX_BYTES = 4 * 1024 * 1024
AVATAR_WORKERS = 8  # 头像并发下载线程数

FONT_CANDIDATES = (
    "/System/Library/Fonts/STHeiti Light.ttc",
    "/System/Library/Fonts/PingFang.ttc",
    "/System/Library/Fonts/Hiragino Sans GB.ttc",
    "/Library/Fonts/Arial Unicode.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJKsc-Regular.otf",
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc",
    "/usr/share/fonts/truetype/droid/DroidSansFallbackFull.ttf",
    "C:/Windows/Fonts/msyh.ttc",
    "C:/Windows/Fonts/msyh.ttf",
    "C:/Windows/Fonts/simhei.ttf",
)


# ---------------------------------------------------------------- 工具函数


def _find_font(font_path: str = ""):
    """按候选列表找一个可用的中文字体，找不到返回 None。"""
    if not _PIL_AVAILABLE:
        return None
    candidates = []
    if font_path:
        candidates.append(str(font_path))
    candidates.extend(FONT_CANDIDATES)
    for path in candidates:
        try:
            if not path or not os.path.exists(path):
                continue
            ImageFont.truetype(path, NAME_FONT_SIZE)
            return path
        except Exception:
            continue
    return None


def _parse_color(value, fallback=(150, 150, 150)):
    try:
        rgb = ImageColor.getrgb(str(value or ""))
        if len(rgb) == 4:
            rgb = rgb[:3]
        return tuple(int(c) for c in rgb)
    except Exception:
        return fallback


def _truncate(text: str, max_chars: int) -> str:
    text = str(text or "").strip()
    if len(text) <= max_chars:
        return text
    return text[: max(1, max_chars - 1)] + "…"


def _text_size(font, text: str):
    try:
        bbox = font.getbbox(text)
        return bbox[2] - bbox[0], bbox[3] - bbox[1]
    except Exception:
        return int(len(text) * font.size * 0.6), int(font.size * 1.2)


# ---------------------------------------------------------------- 布局


def _initial_positions(order: list, count: int) -> dict:
    """确定性初始位置：按给定顺序均匀放在一个圆上（仅作为模拟起点）。"""
    if count == 1:
        return {order[0]: (0.0, 0.0)}
    radius = IDEAL_LENGTH * max(1.0, count / 6.0)
    positions = {}
    for index, node_id in enumerate(order):
        angle = 2.0 * math.pi * index / count
        positions[node_id] = (radius * math.cos(angle), radius * math.sin(angle))
    return positions


def _resolve_collisions(pos: list, radius: float, half_widths: list = None) -> bool:
    """硬约束：圆心距不得小于 2*半径 + 间隙。返回是否发生过修正。"""
    count = len(pos)
    base_min = 2.0 * radius + NODE_GAP
    moved = False
    for i in range(count):
        xi, yi = pos[i]
        for j in range(i + 1, count):
            xj, yj = pos[j]
            dx = xi - xj
            dy = yi - yj
            dist = math.hypot(dx, dy)
            min_dist = base_min
            if half_widths is not None:
                # 名字写在圆的下方，横向也要给名字留出位置
                min_dist = max(min_dist, half_widths[i] + half_widths[j] + NAME_CLEARANCE)
            if dist >= min_dist - 1e-6:
                continue
            moved = True
            if dist < MIN_DIST:
                # 完全重合时用确定性的方向拆开（不引入随机数）
                dx, dy, dist = 1.0, 0.0, 1.0
            push = (min_dist - dist) / 2.0
            ux = dx / dist
            uy = dy / dist
            xi += ux * push
            yi += uy * push
            pos[j] = (xj - ux * push, yj - uy * push)
        pos[i] = (xi, yi)
    return moved


def _components(node_ids: list, edges: list) -> list:
    """按无向连通性把节点拆成分量，返回 [[node_id, ...], ...]（确定性顺序）。"""
    parent = {nid: nid for nid in node_ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for edge in edges:
        a, b = find(edge["source"]), find(edge["target"])
        if a != b:
            # 按 id 大小定向合并，保证结果与边的处理顺序无关
            if a < b:
                parent[b] = a
            else:
                parent[a] = b

    groups = {}
    for nid in node_ids:
        groups.setdefault(find(nid), []).append(nid)
    order_index = {nid: i for i, nid in enumerate(node_ids)}
    result = []
    for members in groups.values():
        members.sort(key=lambda nid: order_index[nid])
        result.append(members)
    # 分量之间也按最小 id 排序，保证确定性
    result.sort(key=lambda members: members[0])
    return result


def _component_bbox(members: list, positions: dict, half_widths: dict) -> tuple:
    """分量的包围盒 (min_x, min_y, max_x, max_y)，含圆、名字与连线余量。"""
    pad = NODE_RADIUS + EDGE_MARGIN
    name_h = NAME_TOP_GAP + NAME_FONT_SIZE * 1.4
    min_x = min(
        positions[nid][0] - max(NODE_RADIUS, half_widths.get(nid, 0.0)) for nid in members
    )
    max_x = max(
        positions[nid][0] + max(NODE_RADIUS, half_widths.get(nid, 0.0)) for nid in members
    )
    min_y = min(positions[nid][1] - NODE_RADIUS for nid in members)
    max_y = max(positions[nid][1] + NODE_RADIUS + name_h for nid in members)
    return min_x - pad, min_y - pad, max_x + pad, max_y + pad


def _component_span(members: list, positions: dict) -> float:
    """分量内部的最大圆心距（直径）。"""
    span = 0.0
    for i in range(len(members)):
        xi, yi = positions[members[i]]
        for j in range(i + 1, len(members)):
            xj, yj = positions[members[j]]
            span = max(span, math.hypot(xi - xj, yi - yj))
    return span


def _force_layout(node_ids: list, edges: list, iterations: int, half_widths: list = None) -> dict:
    """连通分量各自做力导向模拟，再排开；返回 {id: (x, y)}。

    排布规则（保证「跨分量最小圆心距 > 任一分量内部最大圆心距」且包围盒不相交）：

    1. 每个分量单独模拟，过大的分量等比压缩到 COMPONENT_MAX_DIAMETER 以内，
       压缩后重跑碰撞修正，保证圆不重叠；
    2. 以质心为圆心算每个分量的外接圆半径（含节点圆、名字与连线余量）；
    3. 任意两个分量的质心距 >= max(全局最大内部圆心距 + 两者外接半径,
       两者外接半径 + 余量) + COMPONENT_MARGIN，于是跨分量最小圆心距
       > 全局最大内部圆心距，两个外接圆也必然不相交。

    单分量时行为与「直接对全体节点模拟」完全一致（不退化）。
    """
    half_widths = half_widths or [0.0] * len(node_ids)
    half_of = {nid: half_widths[i] for i, nid in enumerate(node_ids)}
    groups = _components(node_ids, edges)
    if len(groups) <= 1:
        return _simulate(node_ids, edges, iterations, half_widths)

    name_block = NODE_RADIUS + NAME_TOP_GAP + NAME_FONT_SIZE * 1.4
    locals_ = []
    for members in groups:
        member_set = set(members)
        local_edges = [
            e for e in edges if e["source"] in member_set and e["target"] in member_set
        ]
        local_half = [half_of[nid] for nid in members]
        local = _simulate(members, local_edges, iterations, local_half)
        span = _component_span(members, local)
        if span > COMPONENT_MAX_DIAMETER:
            factor = COMPONENT_MAX_DIAMETER / span
            cx = sum(local[nid][0] for nid in members) / len(members)
            cy = sum(local[nid][1] for nid in members) / len(members)
            pos = [
                ((local[nid][0] - cx) * factor, (local[nid][1] - cy) * factor)
                for nid in members
            ]
            for _ in range(COLLISION_PASSES):
                if not _resolve_collisions(pos, NODE_RADIUS, local_half):
                    break
            local = {nid: pos[i] for i, nid in enumerate(members)}
        locals_.append((members, local))

    # 每个分量的质心、节点到质心的最远距离（reach）、带留白的外接圆半径（padded）
    circles = []
    for members, local in locals_:
        cx = sum(local[nid][0] for nid in members) / len(members)
        cy = sum(local[nid][1] for nid in members) / len(members)
        reach = 0.0
        padded = 0.0
        for nid in members:
            dist = math.hypot(local[nid][0] - cx, local[nid][1] - cy)
            reach = max(reach, dist)
            padded = max(
                padded,
                dist + max(NODE_RADIUS, half_of.get(nid, 0.0)) + EDGE_MARGIN,
                dist + name_block + EDGE_MARGIN,
            )
        circles.append((members, local, (cx, cy), reach, padded))

    # 每个分量的紧凑包围盒（只含节点圆与名字，不含连线余量），用于紧贴排布
    boxes = []
    for members, local, (cx, cy), reach, padded in circles:
        min_x = min(
            local[nid][0] - max(NODE_RADIUS, half_of.get(nid, 0.0)) for nid in members
        )
        max_x = max(
            local[nid][0] + max(NODE_RADIUS, half_of.get(nid, 0.0)) for nid in members
        )
        min_y = min(local[nid][1] - NODE_RADIUS for nid in members)
        max_y = max(local[nid][1] + name_block for nid in members)
        boxes.append((members, local, min_x, min_y, max_x, max_y))

    # 按分量规模从大到小排，再按宽度预算做货架式排布：
    # 宽分量自然独占一行，小分量在后面的行里填满，避免「一行里既有大分量又有
    # 小组」被大分量撑高、留出大片空白。
    boxes.sort(key=lambda item: (-(item[4] - item[2]), -(item[5] - item[3]), item[0][0]))

    widths = [item[4] - item[2] for item in boxes]
    total_width = sum(widths) + COMPONENT_GAP * max(0, len(boxes) - 1)
    row_count = max(1, int(math.ceil(math.sqrt(len(boxes)))))
    budget = max(max(widths), total_width / row_count)

    rows: list[list] = [[]]
    row_width = 0.0
    for item in boxes:
        width = item[4] - item[2]
        needed = width if not rows[-1] else row_width + COMPONENT_GAP + width
        if rows[-1] and needed > budget:
            rows.append([])
            row_width = 0.0
            needed = width
        rows[-1].append(item)
        row_width = needed

    placed = {}
    y = 0.0
    for row in rows:
        row_height = max(item[5] - item[3] for item in row)
        x = 0.0
        for members, local, min_x, min_y, max_x, max_y in row:
            # 把该分量的包围盒左上角对齐到 (x, y)，分量之间只留 COMPONENT_GAP
            offset_x = x - min_x
            offset_y = y - min_y
            for nid in members:
                placed[nid] = (local[nid][0] + offset_x, local[nid][1] + offset_y)
            x += (max_x - min_x) + COMPONENT_GAP
        y += row_height + COMPONENT_GAP
    return placed

def _simulate(node_ids: list, edges: list, iterations: int, half_widths: list = None) -> dict:
    """单个分量的 Fruchterman-Reingold 风格力导向模拟，返回 {id: (x, y)}。"""
    count = len(node_ids)
    index_of = {node_id: i for i, node_id in enumerate(node_ids)}
    degree = {node_id: 0 for node_id in node_ids}
    for edge in edges:
        degree[edge["source"]] = degree.get(edge["source"], 0) + 1
        degree[edge["target"]] = degree.get(edge["target"], 0) + 1
    order = sorted(node_ids, key=lambda nid: (-degree.get(nid, 0), nid))
    initial = _initial_positions(order, count)
    pos = [initial[nid] for nid in node_ids]

    edge_pairs = [
        (index_of[e["source"]], index_of[e["target"]])
        for e in edges
        if e["source"] != e["target"]
    ]

    # 越密越松散：平均每个节点的边数超过 DENSITY_EDGE_PER_NODE 后放大斥力与理想长度
    density = len(edge_pairs) / float(count) if count else 0.0
    spread = min(
        DENSITY_SCALE_MAX,
        1.0 + max(0.0, density - DENSITY_EDGE_PER_NODE) * DENSITY_SCALE_STEP,
    )
    repulsion = REPULSION * spread
    ideal_length = IDEAL_LENGTH * spread

    if count > 2:
        for step in range(iterations):
            temp = INITIAL_TEMP * (1.0 - step / float(iterations))
            if temp <= 0:
                break
            disp = [[0.0, 0.0] for _ in range(count)]
            # 斥力：1/d²
            for i in range(count):
                xi, yi = pos[i]
                di = disp[i]
                for j in range(i + 1, count):
                    xj, yj = pos[j]
                    dx = xi - xj
                    dy = yi - yj
                    dist = math.hypot(dx, dy)
                    if dist < MIN_DIST:
                        dx, dy, dist = 1.0, 0.0, 1.0
                    force = repulsion / (dist * dist)
                    ux = dx / dist
                    uy = dy / dist
                    di[0] += ux * force
                    di[1] += uy * force
                    dj = disp[j]
                    dj[0] -= ux * force
                    dj[1] -= uy * force
            # 引力：线性弹簧
            for a, b in edge_pairs:
                xa, ya = pos[a]
                xb, yb = pos[b]
                dx = xb - xa
                dy = yb - ya
                dist = math.hypot(dx, dy)
                if dist < MIN_DIST:
                    continue
                force = ATTRACTION * (dist - ideal_length)
                ux = dx / dist
                uy = dy / dist
                disp[a][0] += ux * force
                disp[a][1] += uy * force
                disp[b][0] -= ux * force
                disp[b][1] -= uy * force
            # 向心力
            for i in range(count):
                xi, yi = pos[i]
                disp[i][0] -= CENTER_FORCE * xi
                disp[i][1] -= CENTER_FORCE * yi
            # 位移 + 降温限幅
            for i in range(count):
                dx, dy = disp[i]
                length = math.hypot(dx, dy)
                if length < 1e-9:
                    continue
                scale = min(length, temp) / length
                px, py = pos[i]
                pos[i] = (px + dx * scale, py + dy * scale)
            _resolve_collisions(pos, NODE_RADIUS, half_widths)

    for _ in range(COLLISION_PASSES):
        if not _resolve_collisions(pos, NODE_RADIUS, half_widths):
            break

    return {nid: pos[i] for i, nid in enumerate(node_ids)}


# ---------------------------------------------------------------- 绘制


def _fetch_avatar(url: str, size: int):
    """下载头像并裁成圆形，失败返回 None。"""
    try:
        request = urllib.request.Request(str(url), headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(request, timeout=AVATAR_TIMEOUT) as response:
            raw = response.read(AVATAR_MAX_BYTES)
        image = Image.open(io.BytesIO(raw))
        if image.width * image.height > 25_000_000:
            return None
        image = image.convert("RGB").resize((size, size), Image.LANCZOS)
        mask = Image.new("L", (size, size), 0)
        ImageDraw.Draw(mask).ellipse((0, 0, size - 1, size - 1), fill=255)
        out = Image.new("RGBA", (size, size), (255, 255, 255, 0))
        out.paste(image, (0, 0), mask)
        return out
    except Exception:
        return None


def _curve_points(p0, p1, ctrl, segments: int):
    points = []
    for i in range(segments + 1):
        t = i / float(segments)
        mt = 1.0 - t
        x = mt * mt * p0[0] + 2 * mt * t * ctrl[0] + t * t * p1[0]
        y = mt * mt * p0[1] + 2 * mt * t * ctrl[1] + t * t * p1[1]
        points.append((x, y))
    return points


def _edge_shape(source, target, ctrl, scale: float = 1.0):
    """给定控制点，算出 (线起点, 线终点, 箭头尖端)，两端都退到圆周外。"""
    sx, sy = source
    tx, ty = target

    def unit(fx, fy, tx_, ty_):
        vx, vy = tx_ - fx, ty_ - fy
        norm = math.hypot(vx, vy) or 1.0
        return vx / norm, vy / norm

    ux, uy = unit(sx, sy, ctrl[0], ctrl[1])
    start = (sx + ux * (NODE_RADIUS + 2) * scale, sy + uy * (NODE_RADIUS + 2) * scale)
    vx, vy = unit(tx, ty, ctrl[0], ctrl[1])
    tip = (
        tx + vx * (NODE_RADIUS + ARROW_GAP) * scale,
        ty + vy * (NODE_RADIUS + ARROW_GAP) * scale,
    )
    # 线在箭头底边处收笔，箭头尖端正好停在圆周外
    wxx, wyy = unit(ctrl[0], ctrl[1], tip[0], tip[1])
    end = (tip[0] - wxx * ARROW_SIZE * scale, tip[1] - wyy * ARROW_SIZE * scale)
    return start, end, tip


def _offset_polyline(points: list, offset: float) -> list:
    """把折线沿法线整体平移 offset（用于把同一对节点的多条边并排成束）。"""
    if abs(offset) < 1e-6 or len(points) < 2:
        return list(points)
    out = []
    last = len(points) - 1
    for i, (x, y) in enumerate(points):
        if i == 0:
            dx, dy = points[1][0] - x, points[1][1] - y
        elif i == last:
            dx, dy = x - points[i - 1][0], y - points[i - 1][1]
        else:
            dx, dy = points[i + 1][0] - points[i - 1][0], points[i + 1][1] - points[i - 1][1]
        norm = math.hypot(dx, dy) or 1.0
        out.append((x - dy / norm * offset, y + dx / norm * offset))
    return out


def _count_node_hits(points: list, obstacles: list, limit: float) -> int:
    """曲线采样点压到多少个第三方节点的圆内（同一节点只算一次）。"""
    limit_sq = limit * limit
    hits = 0
    for ox, oy in obstacles:
        for px_, py_ in points:
            dx = px_ - ox
            dy = py_ - oy
            if dx * dx + dy * dy < limit_sq:
                hits += 1
                break
    return hits


def _edge_geometry(
    source,
    target,
    center,
    slot: int = 0,
    scale: float = 1.0,
    canon_source=None,
    canon_target=None,
    obstacles=None,
    used_bends=None,
    prefer_outward: bool = False,
):
    """返回 (线起点, 线终点, 箭头尖端, 控制点, 弯曲倍数)；无法连线时返回 None。

    * 法线按「规范化方向」（canon_source → canon_target）计算，A→B 与 B→A 才会
      弯向同一侧；默认朝画布中心一侧弯曲。
    * obstacles 为第三方节点圆心（画布坐标）：在 BEND_CANDIDATES 里逐个尝试，
      用**实际曲线采样点**重新判定穿圆数，取「穿圆最少、其次 |弯曲| 最小」者；
      候选里没有零穿圆时就接受穿圆最少的那个，不为了零穿圆把线弯成夸张的弧。
    * used_bends 为同一对节点已用掉的弯曲倍数，保证多条边（含双向边）互不重合。
    * prefer_outward 为 True 时改为朝远离画布中心一侧弯曲（长边用）。
    """
    sx, sy = source
    tx, ty = target
    dx = tx - sx
    dy = ty - sy
    length = math.hypot(dx, dy)
    if length < 1e-6:
        return None
    mx = (sx + tx) / 2.0
    my = (sy + ty) / 2.0
    # 法线必须按「规范化方向」算，否则 A→B 与 B→A 的法线正好相反，
    # 再叠加弯曲倍数的正负号会互相抵消，两条边又弯到同一侧。
    cs = canon_source if canon_source is not None else source
    ct = canon_target if canon_target is not None else target
    cdx = ct[0] - cs[0]
    cdy = ct[1] - cs[1]
    clen = math.hypot(cdx, cdy) or 1.0
    px = -cdy / clen
    py = cdx / clen
    if px * (center[0] - mx) + py * (center[1] - my) < 0:
        px, py = -px, -py  # 默认朝画布中心一侧弯曲
    if prefer_outward:
        # 长边横穿图心最乱：改成朝外弯，绕开中心密集区
        px, py = -px, -py

    limit = (NODE_RADIUS + NODE_AVOID_MARGIN) * scale
    near = []
    if obstacles:
        # 曲线偏离弦线最多 offset/2，先用包围盒把不可能碰到的节点筛掉
        reach = length * BEND_RATIO * BEND_MAX_STEPS * 0.5 + limit
        lo_x = min(sx, tx) - reach
        hi_x = max(sx, tx) + reach
        lo_y = min(sy, ty) - reach
        hi_y = max(sy, ty) + reach
        near = [
            (ox, oy)
            for ox, oy in obstacles
            if lo_x <= ox <= hi_x and lo_y <= oy <= hi_y
        ]

    used = used_bends or set()
    available = [m for m in BEND_CANDIDATES if m not in used]
    if not available:  # 同一对节点的边多过候选数时不再强行分离
        available = list(BEND_CANDIDATES)

    best = None
    for mult in available:
        offset = length * BEND_RATIO * mult
        ctrl = (mx + px * offset, my + py * offset)
        start, end, tip = _edge_shape(source, target, ctrl, scale)
        hits = 0
        if near:
            hits = _count_node_hits(
                _curve_points(start, end, ctrl, CURVE_SEGMENTS), near, limit
            )
        # 穿圆最少优先，其次 |弯曲| 最小，再次优先朝中心一侧
        key = (hits, abs(mult), 0 if mult >= 0 else 1)
        if best is None or key < best[0]:
            best = (key, start, end, tip, ctrl, mult)
        if hits == 0:
            # 候选按 |弯曲| 升序排列，第一个零穿圆的就是最优解
            break

    _, start, end, tip, ctrl, mult = best
    return start, end, tip, ctrl, mult

def _label_anchor(points: list, obstacles: list, need: float):
    """沿曲线采样，挑离所有节点圆心最远的点；都不够远时返回 None（该标签不画）。

    标签自身有宽高，所以按「到最近节点圆心的距离」排序而不是只看纵向。
    """
    if not points:
        return None
    best_point = None
    best_clear = -1.0
    for px_, py_ in points:
        if not obstacles:
            clear = float("inf")
        else:
            clear = min(math.hypot(px_ - ox, py_ - oy) for ox, oy in obstacles)
        if clear > best_clear + 1e-9:
            best_clear = clear
            best_point = (px_, py_)
    if best_point is None or best_clear < need:
        return None
    return best_point


def _draw_arrow(draw, tip, base, color) -> None:
    dx = tip[0] - base[0]
    dy = tip[1] - base[1]
    length = math.hypot(dx, dy) or 1.0
    ux, uy = dx / length, dy / length
    px, py = -uy, ux
    half = length * 0.45
    left = (base[0] + px * half, base[1] + py * half)
    right = (base[0] - px * half, base[1] - py * half)
    draw.polygon([tip, left, right], fill=color)


def _draw_legend(draw, font, entries, width: float, top: float, scale: float) -> None:
    """在底部画「色块 + 身份名」图例。"""
    if not entries:
        return
    swatch = LEGEND_SWATCH * scale
    line_height = LEGEND_LINE_HEIGHT * scale
    gap = LEGEND_ITEM_GAP * scale
    max_width = width - 2 * PADDING * scale
    rows = [[]]
    row_width = 0.0
    for label, color in entries:
        text_w, _ = _text_size(font, label)
        item_w = swatch + 8 * scale + text_w
        if rows[-1] and row_width + item_w + gap > max_width:
            rows.append([])
            row_width = 0.0
        rows[-1].append((label, color, item_w))
        row_width += item_w + gap
    y = top
    for row in rows:
        total = sum(item[2] for item in row) + gap * (len(row) - 1)
        x = max(PADDING * scale, (width - total) / 2.0)
        for label, color, item_w in row:
            draw.rounded_rectangle(
                (x, y, x + swatch, y + swatch),
                radius=4 * scale,
                fill=color,
            )
            draw.text(
                (x + swatch + 8 * scale, y + swatch / 2.0),
                label,
                font=font,
                fill=_parse_color(TEXT_COLOR),
                anchor="lm",
            )
            x += item_w + gap
        y += line_height


def render_relation_graph(
    *,
    title: str,
    nodes: list,
    edges: list,
    font_path: str = "",
    show_avatar: bool = True,
    max_nodes: int = 40,
    max_labels: int = 60,
    iterations: int = 300,
) -> "bytes | None":
    """渲染「谁抽到了谁」的关系图，返回 PNG bytes；任何失败都返回 None。"""
    try:
        if not _PIL_AVAILABLE:
            logger.warning("未安装 Pillow，关系图回退文字版")
            return None
        if not isinstance(nodes, list) or not isinstance(edges, list):
            logger.warning("关系图参数异常：nodes/edges 必须是 list")
            return None
        try:
            max_nodes = int(max_nodes)
            max_labels = int(max_labels)
            iterations = int(iterations)
        except Exception:
            logger.warning("关系图参数异常：max_nodes/max_labels/iterations 必须是整数")
            return None
        if max_nodes <= 0 or iterations <= 0 or max_labels < 0:
            logger.warning("关系图参数异常：max_nodes/iterations 必须为正")
            return None

        resolved_font = _find_font(font_path)
        if not resolved_font:
            logger.warning("未找到可用的中文字体，关系图回退文字版")
            return None

        # ---- 归一化输入 ----
        clean_nodes = []
        seen = set()
        for item in nodes:
            if not isinstance(item, dict):
                continue
            node_id = str(item.get("id", "") or "")
            if not node_id or node_id in seen:
                continue
            seen.add(node_id)
            clean_nodes.append(
                {
                    "id": node_id,
                    "name": str(item.get("name", "") or node_id),
                    "avatar": str(item.get("avatar", "") or ""),
                }
            )
        if not clean_nodes:
            logger.warning("关系图无有效节点，回退文字版")
            return None

        clean_edges = []
        for item in edges:
            if not isinstance(item, dict):
                continue
            source = str(item.get("source", "") or "")
            target = str(item.get("target", "") or "")
            if source not in seen or target not in seen:
                continue
            clean_edges.append(
                {
                    "source": source,
                    "target": target,
                    "label": str(item.get("label", "") or ""),
                    "color": str(item.get("color", "") or "#888888"),
                }
            )

        # ---- 按总度数截断 ----
        if len(clean_nodes) > max_nodes:
            degree = {node["id"]: 0 for node in clean_nodes}
            for edge in clean_edges:
                degree[edge["source"]] += 1
                degree[edge["target"]] += 1
            clean_nodes.sort(key=lambda n: (-degree[n["id"]], n["id"]))
            dropped_nodes = len(clean_nodes) - max_nodes
            clean_nodes = clean_nodes[:max_nodes]
            kept = {node["id"] for node in clean_nodes}
            before = len(clean_edges)
            clean_edges = [
                e for e in clean_edges if e["source"] in kept and e["target"] in kept
            ]
            logger.warning(
                f"关系图节点过多：丢弃 {dropped_nodes} 个节点、{before - len(clean_edges)} 条边"
            )

        node_ids = [node["id"] for node in clean_nodes]
        # 名字宽度要参与碰撞，先按保守字号估算（不依赖字体也能算）
        half_widths = [
            min(NAME_MAX_CHARS, len(node["name"].strip()) or 1) * NAME_FONT_SIZE * 0.5
            for node in clean_nodes
        ]
        positions = _force_layout(node_ids, clean_edges, iterations, half_widths)

        scale = float(SUPERSAMPLE)
        title_font = ImageFont.truetype(resolved_font, int(TITLE_FONT_SIZE * scale))
        name_font = ImageFont.truetype(resolved_font, int(NAME_FONT_SIZE * scale))
        initial_font = ImageFont.truetype(resolved_font, int(INITIAL_FONT_SIZE * scale))
        legend_font = ImageFont.truetype(resolved_font, int(LEGEND_FONT_SIZE * scale))
        edge_label_font = ImageFont.truetype(
            resolved_font, int(EDGE_LABEL_FONT_SIZE * scale)
        )

        # ---- 名字截断与尺寸 ----
        display_names = {}
        name_widths = {}
        for node in clean_nodes:
            text = _truncate(node["name"], NAME_MAX_CHARS)
            display_names[node["id"]] = text
            name_widths[node["id"]] = _text_size(name_font, text)[0] / scale

        # ---- 包围盒 → 画布尺寸 ----
        radius = NODE_RADIUS
        half_name = max(name_widths.values()) if name_widths else 0.0
        min_x = min(positions[nid][0] - max(radius, half_name) for nid in node_ids)
        max_x = max(positions[nid][0] + max(radius, half_name) for nid in node_ids)
        has_self_loop = any(e["source"] == e["target"] for e in clean_edges)
        top_extra = (radius * SELF_LOOP_RATIO * 2.2 + EDGE_LABEL_FONT_SIZE * 2.2) if has_self_loop else 0.0
        min_y = min(positions[nid][1] - radius for nid in node_ids) - top_extra
        max_y = max(
            positions[nid][1] + radius + NAME_TOP_GAP + NAME_FONT_SIZE * 1.4
            for nid in node_ids
        )
        min_x -= EDGE_MARGIN
        max_x += EDGE_MARGIN
        min_y -= EDGE_MARGIN
        max_y += EDGE_MARGIN

        title_text = str(title or "")
        title_w = _text_size(title_font, title_text)[0] / scale if title_text else 0.0

        graph_width = max_x - min_x
        graph_height = max_y - min_y
        content_width = max(graph_width, title_w, 360.0)

        legend_entries = []
        legend_seen = set()
        for edge in clean_edges:
            key = (edge["label"], edge["color"])
            if edge["label"] and key not in legend_seen:
                legend_seen.add(key)
                legend_entries.append((edge["label"], _parse_color(edge["color"])))

        legend_rows = 1
        if legend_entries:
            used = 0.0
            legend_rows = 1
            for label, _ in legend_entries:
                item_w = LEGEND_SWATCH + 8 + _text_size(legend_font, label)[0] / scale
                if used and used + item_w + LEGEND_ITEM_GAP > content_width:
                    legend_rows += 1
                    used = 0.0
                used += item_w + LEGEND_ITEM_GAP

        canvas_width = int(math.ceil(content_width + 2 * PADDING))
        canvas_height = int(
            math.ceil(
                PADDING
                + (TITLE_HEIGHT if title_text else 0)
                + graph_height
                + (LEGEND_TOP_GAP + legend_rows * LEGEND_LINE_HEIGHT if legend_entries else 0)
                + PADDING
            )
        )

        image = Image.new(
            "RGB",
            (int(canvas_width * scale), int(canvas_height * scale)),
            _parse_color(BACKGROUND_COLOR, (255, 255, 255)),
        )
        draw = ImageDraw.Draw(image)

        offset_x = PADDING + (content_width - graph_width) / 2.0 - min_x
        offset_y = PADDING + (TITLE_HEIGHT if title_text else 0) - min_y

        def to_canvas(point):
            return ((point[0] + offset_x) * scale, (point[1] + offset_y) * scale)

        # ---- 标题 ----
        if title_text:
            draw.text(
                (canvas_width * scale / 2.0, (PADDING + TITLE_HEIGHT / 2.0) * scale),
                title_text,
                font=title_font,
                fill=_parse_color(TEXT_COLOR),
                anchor="mm",
            )

        center = to_canvas(
            (
                sum(positions[nid][0] for nid in node_ids) / len(node_ids),
                sum(positions[nid][1] for nid in node_ids) / len(node_ids),
            )
        )

        # ---- 连线几何（先算，不画）----
        dense = len(clean_edges) > DENSE_EDGE_THRESHOLD
        edge_width = DENSE_EDGE_WIDTH if dense else EDGE_WIDTH
        show_edge_labels = len(clean_edges) <= max_labels
        r_px = NODE_RADIUS * scale
        node_centers = [to_canvas(positions[nid]) for nid in node_ids]
        # 图的对角线：用来判定「长边」（横穿图心、最容易糊的一批）
        xs = [c[0] for c in node_centers] or [0.0]
        ys = [c[1] for c in node_centers] or [0.0]
        diagonal = math.hypot(max(xs) - min(xs), max(ys) - min(ys)) or 1.0
        long_threshold = diagonal * LONG_EDGE_RATIO

        # 同一对节点的多条边并排成束：共用一条弯曲路径，只沿法线错开 BUNDLE_GAP，
        # 不再各自弯成不同的弧（那样会把线散得满图都是）。
        pair_edges: dict = {}
        pair_order: list = []
        for edge in clean_edges:
            if edge["source"] == edge["target"]:
                continue
            pair = tuple(sorted((edge["source"], edge["target"])))
            if pair not in pair_edges:
                pair_edges[pair] = []
                pair_order.append(pair)
            pair_edges[pair].append(edge)

        drawn_edges = []
        for pair in pair_order:
            group = pair_edges[pair]
            src_c = to_canvas(positions[pair[0]])
            dst_c = to_canvas(positions[pair[1]])
            chord = math.hypot(dst_c[0] - src_c[0], dst_c[1] - src_c[1])
            # 只在密集图里判长边：小图的边本身就是整张图，调淡没有意义
            is_long = dense and chord >= long_threshold
            obstacles = [
                c for nid, c in zip(node_ids, node_centers) if nid not in pair
            ]
            # 先按规范方向算一次，选定这一对节点共用的弯曲倍数
            base = _edge_geometry(
                src_c,
                dst_c,
                center,
                0,
                scale,
                canon_source=src_c,
                canon_target=dst_c,
                obstacles=obstacles,
                prefer_outward=is_long,
            )
            if base is None:
                continue
            chosen = base[4]
            # 后续每条边都被迫用同一个弯曲倍数（available 只剩这一个候选）
            forced = set(BEND_CANDIDATES) - {chosen}
            alpha = int(round((EDGE_ALPHA_LONG if is_long else EDGE_ALPHA) * 255))
            count = len(group)
            for index, edge in enumerate(group):
                geometry = _edge_geometry(
                    to_canvas(positions[edge["source"]]),
                    to_canvas(positions[edge["target"]]),
                    center,
                    0,
                    scale,
                    canon_source=src_c,
                    canon_target=dst_c,
                    obstacles=obstacles,
                    used_bends=forced,
                    prefer_outward=is_long,
                )
                if geometry is None:
                    continue
                start, end, tip, ctrl, _mult = geometry
                points = _curve_points(start, end, ctrl, CURVE_SEGMENTS)
                offset = (index - (count - 1) / 2.0) * BUNDLE_GAP * scale
                if offset:
                    points = _offset_polyline(points, offset)
                    tip = _offset_polyline([points[-1], tip], offset)[1]
                drawn_edges.append((edge, points, tip, alpha, chord))

        # 自环：单独画在节点顶部
        for edge in clean_edges:
            if edge["source"] != edge["target"]:
                continue
            cx, cy = to_canvas(positions[edge["source"]])
            loop_r = r_px * SELF_LOOP_RATIO
            center_loop = (cx, cy - r_px - loop_r * 0.5)
            points = []
            for step in range(SELF_LOOP_SEGMENTS + 1):
                angle = math.radians(
                    SELF_LOOP_START
                    + (SELF_LOOP_END - SELF_LOOP_START) * step / SELF_LOOP_SEGMENTS
                )
                points.append(
                    (
                        center_loop[0] + loop_r * math.cos(angle),
                        center_loop[1] - loop_r * math.sin(angle),
                    )
                )
            drawn_edges.append((edge, points, None, int(round(EDGE_ALPHA * 255)), 0.0))

        # ---- 1) 连线：画在透明图层上再合成，重叠处仍能分辨走向 ----
        # 长边先画（淡），短边后画（浓）：局部关系压在长边上面，才看得清
        overlay = Image.new("RGBA", image.size, (255, 255, 255, 0))
        overlay_draw = ImageDraw.Draw(overlay)
        for edge, points, tip, alpha, _chord in sorted(
            drawn_edges, key=lambda item: -item[4]
        ):
            color = _parse_color(edge["color"])
            rgba = (color[0], color[1], color[2], alpha)
            overlay_draw.line(
                points, fill=rgba, width=max(1, int(edge_width * scale)), joint="curve"
            )
            if tip is None:
                _draw_arrow(overlay_draw, points[-1], points[-2], rgba)
            else:
                # 箭头底边 = 曲线终点
                _draw_arrow(overlay_draw, tip, points[-1], rgba)
        image.paste(overlay, (0, 0), overlay)
        draw = ImageDraw.Draw(image)

        # ---- 2) 节点圆 + 3) 名字：不透明填充，永远压在线上 ----
        # 头像先并发预取（每个最多 3 秒），粘贴仍按节点顺序，结果确定
        avatar_cache = {}
        if show_avatar:
            urls = []
            for node in clean_nodes:
                url = node["avatar"]
                if url.lower().startswith(("http://", "https://")) and url not in urls:
                    urls.append(url)
            if urls:
                try:
                    with ThreadPoolExecutor(max_workers=AVATAR_WORKERS) as pool:
                        fetched = list(
                            pool.map(lambda u: _fetch_avatar(u, int(r_px * 2)), urls)
                        )
                    for url, avatar in zip(urls, fetched):
                        avatar_cache[url] = avatar
                except Exception as exc:
                    logger.debug(f"头像预取失败，改用首字头像: {exc}")
        for index, node in enumerate(clean_nodes):
            cx, cy = to_canvas(positions[node["id"]])
            box = (cx - r_px, cy - r_px, cx + r_px, cy + r_px)
            avatar = avatar_cache.get(node["avatar"])
            if avatar is not None:
                image.paste(avatar, (int(cx - r_px), int(cy - r_px)), avatar)
            else:
                fill = _parse_color(NODE_FILL_COLORS[index % len(NODE_FILL_COLORS)])
                draw.ellipse(box, fill=fill)
                initial = (node["name"] or node["id"])[:1]
                draw.text(
                    (cx, cy),
                    initial,
                    font=initial_font,
                    fill=_parse_color(NODE_INITIAL_COLOR),
                    anchor="mm",
                )
            draw.ellipse(
                box,
                outline=_parse_color(NODE_STROKE_COLOR),
                width=max(1, int(scale)),
            )
            draw.text(
                (cx, cy + r_px + (NAME_TOP_GAP + NAME_FONT_SIZE * 0.6) * scale),
                display_names[node["id"]],
                font=name_font,
                fill=_parse_color(TEXT_COLOR),
                anchor="mm",
                stroke_width=int(NAME_STROKE * scale),
                stroke_fill=_parse_color(BACKGROUND_COLOR, (255, 255, 255)),
            )

        # ---- 4) 线上身份名：最后画，且只放在离节点够远的位置 ----
        if show_edge_labels:
            need = r_px + EDGE_LABEL_FONT_SIZE * scale
            for edge, points, _tip, _alpha, _chord in drawn_edges:
                if not points or not edge["label"]:
                    continue
                text_w, text_h = _text_size(edge_label_font, edge["label"])
                if edge["source"] == edge["target"]:
                    # 自环的身份名放到环的上方
                    anchor = (
                        points[len(points) // 2][0],
                        min(pt[1] for pt in points) - EDGE_LABEL_FONT_SIZE * scale,
                    )
                    if min(math.hypot(anchor[0] - ox, anchor[1] - oy) for ox, oy in node_centers) < need:
                        continue
                else:
                    # 沿曲线采样，挑离所有节点圆心最远的点；不够远就不画（靠图例表达）
                    anchor = _label_anchor(points, node_centers, need)
                    if anchor is None:
                        continue
                pad = EDGE_LABEL_PADDING * scale
                draw.rounded_rectangle(
                    (
                        anchor[0] - text_w / 2.0 - pad,
                        anchor[1] - text_h / 2.0 - pad,
                        anchor[0] + text_w / 2.0 + pad,
                        anchor[1] + text_h / 2.0 + pad,
                    ),
                    radius=6 * scale,
                    fill=_parse_color(BACKGROUND_COLOR, (255, 255, 255)),
                )
                draw.text(
                    anchor,
                    edge["label"],
                    font=edge_label_font,
                    fill=_parse_color(SUBTLE_TEXT_COLOR),
                    anchor="mm",
                )
        # ---- 图例（两种情况都画）----
        if legend_entries:
            legend_top = (
                PADDING
                + (TITLE_HEIGHT if title_text else 0)
                + graph_height
                + LEGEND_TOP_GAP
            )
            _draw_legend(
                draw,
                legend_font,
                legend_entries,
                canvas_width * scale,
                legend_top * scale,
                scale,
            )

        if SUPERSAMPLE != 1:
            image = image.resize((canvas_width, canvas_height), Image.LANCZOS)
        buffer = io.BytesIO()
        image.save(buffer, format="PNG", optimize=False)
        return buffer.getvalue()
    except Exception as exc:  # pragma: no cover - 兜底，绝不向上抛
        logger.warning(f"关系图渲染失败，回退文字版: {exc}")
        return None


__all__ = ["render_relation_graph"]

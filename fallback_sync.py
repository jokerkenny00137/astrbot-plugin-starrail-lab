"""同步「简版面板」需要的角色成长数据。

`starrail_damage_cal` 不收录的角色算不出面板，角色卡也就出不来。
这里从 StarRailRes 拉两张表，配合米游社原始数据自己算一份简版面板：

    character_promotions  —— 每个晋阶段的 Base / 每级成长，算基础属性用
    character_skill_trees —— 行迹每个节点的属性加成，算行迹用

只保留用得上的字段，落盘文件很小。

属性公式和 starrail_damage_cal 一致：
    基础属性 = Base(当前晋阶) + Add × (等级 - 1)
80 级结果与该库、Fribbels 的数值完全对得上。
"""

from __future__ import annotations

import hashlib
import json
import time

from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from astrbot.api import logger

try:  # AstrBot 以包的形式加载插件
    from .guide_store import get_user_dir
except ImportError:  # 以普通脚本方式被导入时
    from guide_store import get_user_dir

try:
    import aiohttp
except Exception:  # 极简环境没有 aiohttp 时同步不可用
    aiohttp = None  # type: ignore[assignment]

# GitHub raw 优先（jsDelivr 对这两个文件偶发 403），失败再退回 CDN
SR_BASES = (
    "https://raw.githubusercontent.com/Mar-7th/StarRailRes/master/index_min/cn/",
    "https://cdn.jsdelivr.net/gh/Mar-7th/StarRailRes@master/index_min/cn/",
)
SR_FILES = (
    "character_promotions.json",
    "character_skill_trees.json",
    "characters.json",
)

HEADERS = {"User-Agent": "astrbot-plugin-starrail-lab"}
HTTP_TIMEOUT = 40.0
FILE_NAME = "panel_growth.json"

# mtime -> {"promotions": ..., "traits": ...}
_CACHE: Tuple[float, Dict[str, Any]] = (0.0, {})
_EMPTY: Dict[str, Any] = {"promotions": {}, "traits": {}, "characters": {}}


def _file_path() -> Path:
    return get_user_dir().parent / FILE_NAME


def _slim_promotions(raw: Any) -> Dict[str, List[Dict[str, Any]]]:
    """只留 hp/atk/def/spd 的 base+step，以及暴击率、暴击伤害。"""
    out: Dict[str, List[Dict[str, Any]]] = {}
    if not isinstance(raw, dict):
        return out

    for avatar_id, item in raw.items():
        if not isinstance(item, dict):
            continue
        rows: List[Dict[str, Any]] = []
        for cell in item.get("values") or []:
            if not isinstance(cell, dict):
                continue
            row: Dict[str, Any] = {}
            for key in ("hp", "atk", "def", "spd"):
                stat = cell.get(key) or {}
                try:
                    base = float(stat.get("base") or 0)
                    step = float(stat.get("step") or 0)
                except (TypeError, ValueError):
                    base = step = 0.0
                row[key] = [round(base, 4), round(step, 4)]
            for key, out_key, default in (
                ("crit_rate", "cr", 0.05),
                ("crit_dmg", "cd", 0.5),
            ):
                stat = cell.get(key) or {}
                try:
                    row[out_key] = round(float(stat.get("base") or default), 4)
                except (TypeError, ValueError):
                    row[out_key] = default
            rows.append(row)
        if rows:
            out[str(avatar_id)] = rows
    return out


def _slim_characters(raw: Any) -> Dict[str, Dict[str, Any]]:
    """只留名字、稀有度、元素，卡片和文本要用。"""
    out: Dict[str, Dict[str, Any]] = {}
    if not isinstance(raw, dict):
        return out
    for avatar_id, item in raw.items():
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        try:
            rarity = int(item.get("rarity") or 5)
        except (TypeError, ValueError):
            rarity = 5
        out[str(avatar_id)] = {
            "name": name,
            "rarity": rarity,
            "element": str(item.get("element") or ""),
        }
    return out


def _slim_traits(raw: Any, avatar_ids: set[str]) -> Dict[str, Dict[str, List[Any]]]:
    """把行迹节点压成「节点 -> 每级的属性列表」。

    节点 ID 是「角色 ID + 3 位序号」，例如 1511001 属于角色 1511。
    """
    out: Dict[str, Dict[str, List[Any]]] = {}
    if not isinstance(raw, dict):
        return out

    for node_id, node in raw.items():
        if not isinstance(node, dict):
            continue
        avatar_id = str(node_id)[:4]
        if avatar_ids and avatar_id not in avatar_ids:
            continue

        levels: List[List[List[Any]]] = []
        has_props = False
        for level in node.get("levels") or []:
            if not isinstance(level, dict):
                levels.append([])
                continue
            props: List[List[Any]] = []
            for prop in level.get("properties") or []:
                if not isinstance(prop, dict):
                    continue
                name = str(prop.get("type") or "")
                if not name:
                    continue
                try:
                    value = round(float(prop.get("value") or 0), 6)
                except (TypeError, ValueError):
                    continue
                props.append([name, value])
            if props:
                has_props = True
            levels.append(props)
        if has_props:
            out.setdefault(avatar_id, {})[str(node_id)] = levels
    return out


def _load() -> Dict[str, Any]:
    """按 mtime 缓存读取，手工改文件也能立即生效。"""
    global _CACHE

    path = _file_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return _EMPTY
    if _CACHE[0] == mtime:
        return _CACHE[1]

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return _EMPTY
    if not isinstance(data, dict):
        return _EMPTY

    result = {
        "promotions": data.get("promotions") or {},
        "traits": data.get("traits") or {},
        "characters": data.get("characters") or {},
    }
    _CACHE = (mtime, result)
    return result


def get_promotions(avatar_id: Any) -> List[Dict[str, Any]]:
    """某个角色各晋阶段的基础属性表，没有资料返回空列表。"""
    key = str(avatar_id or "").strip()
    if not key:
        return []
    rows = (_load().get("promotions") or {}).get(key)
    return rows if isinstance(rows, list) else []


def get_trait_properties(
    avatar_id: Any, point_id: Any, level: int
) -> List[Tuple[str, float]]:
    """某个行迹节点在指定等级下的属性加成。"""
    nodes = (_load().get("traits") or {}).get(str(avatar_id or "").strip())
    if not isinstance(nodes, dict):
        return []
    levels = nodes.get(str(point_id or "").strip())
    if not isinstance(levels, list) or not levels:
        return []
    try:
        index = max(1, int(level or 1)) - 1
    except (TypeError, ValueError):
        index = 0
    if index >= len(levels):
        index = len(levels) - 1
    cell = levels[index]
    if not isinstance(cell, list):
        return []
    return [(str(item[0]), float(item[1])) for item in cell if isinstance(item, list)]


def get_character_info(avatar_id: Any) -> Dict[str, Any]:
    """角色名、稀有度、元素（英文）。解析库不认识时，卡片靠它填基本信息。"""
    key = str(avatar_id or "").strip()
    if not key:
        return {}
    item = (_load().get("characters") or {}).get(key)
    return item if isinstance(item, dict) else {}


def count_characters() -> int:
    return len(_load().get("promotions") or {})


def read_synced_at() -> float:
    try:
        data = json.loads(_file_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return 0.0
    if not isinstance(data, dict):
        return 0.0
    try:
        return float(data.get("_synced_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def _read_version() -> str:
    try:
        data = json.loads(_file_path().read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    return str(data.get("_version") or "")


async def _get_json(session: Any, url: str) -> Optional[Any]:
    try:
        async with session.get(
            url, timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT)
        ) as resp:
            if resp.status != 200:
                logger.debug(f"[星铁面板] 简版面板数据下载失败：{url} -> HTTP {resp.status}")
                return None
            return await resp.json(content_type=None)
    except Exception as exc:
        logger.debug(
            f"[星铁面板] 简版面板数据下载异常：{url} -> {type(exc).__name__}: {exc}"
        )
        return None


async def _fetch(session: Any) -> Optional[Dict[str, Any]]:
    """两个文件都拿到才算成功，避免写出半套资料。"""
    for base in SR_BASES:
        payloads = {}
        for name in SR_FILES:
            data = await _get_json(session, base + name)
            if data is None:
                payloads = {}
                break
            payloads[name] = data
        if len(payloads) == len(SR_FILES):
            return payloads
    return None


async def sync_panel_data(force: bool = False) -> Dict[str, Any]:
    """拉取成长表与行迹节点。内容没变就不写盘。"""
    if aiohttp is None:
        return {"ok": False, "error": "缺少 aiohttp，无法联网同步", "count": 0}

    path = _file_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return {"ok": False, "error": f"创建目录失败：{exc}", "count": 0}

    started = time.time()
    try:
        async with aiohttp.ClientSession(headers=HEADERS) as session:
            payloads = await _fetch(session)
    except Exception as exc:
        logger.warning(f"[星铁面板] 同步简版面板数据失败：{type(exc).__name__}: {exc}")
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}", "count": 0}

    if not payloads:
        return {"ok": False, "error": "所有下载地址都不可用", "count": 0}

    promotions_raw = payloads.get("character_promotions.json")
    traits_raw = payloads.get("character_skill_trees.json")
    characters_raw = payloads.get("characters.json")
    if not (
        isinstance(promotions_raw, dict)
        and isinstance(traits_raw, dict)
        and isinstance(characters_raw, dict)
    ):
        return {"ok": False, "error": "上游数据结构异常", "count": 0}

    try:
        signature = hashlib.sha256(
            json.dumps(promotions_raw, sort_keys=True).encode("utf-8")
            + json.dumps(traits_raw, sort_keys=True).encode("utf-8")
            + json.dumps(characters_raw, sort_keys=True).encode("utf-8")
        ).hexdigest()
    except (TypeError, ValueError):
        signature = ""

    existing = count_characters()
    if not force and signature and _read_version() == signature and existing:
        return {
            "ok": True,
            "skipped": True,
            "version": signature,
            "count": existing,
            "elapsed": round(time.time() - started, 1),
        }

    promotions = _slim_promotions(promotions_raw)
    traits = _slim_traits(traits_raw, set(promotions))
    characters = _slim_characters(characters_raw)
    if not promotions:
        return {"ok": False, "error": "没有解析出任何角色成长数据", "count": 0}

    payload = {
        "_version": signature,
        "_synced_at": int(time.time()),
        "characters": characters,
        "promotions": promotions,
        "traits": traits,
    }
    try:
        path.write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
    except OSError as exc:
        return {"ok": False, "error": f"写入失败：{exc}", "count": 0}

    elapsed = round(time.time() - started, 1)
    logger.info(
        f"[星铁面板] 简版面板数据同步完成：{len(promotions)} 个角色、"
        f"{sum(len(v) for v in traits.values())} 个行迹节点，耗时 {elapsed}s"
    )
    return {
        "ok": True,
        "version": signature,
        "count": len(promotions),
        "elapsed": elapsed,
    }

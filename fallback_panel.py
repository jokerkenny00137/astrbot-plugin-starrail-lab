"""给解析库没收录的角色算一份「简版面板」。

背景：`starrail_damage_cal` 的角色表更新慢于游戏，新角色查不出面板，
连角色卡都出不来。这里用 StarRailRes 的成长表 + 米游社原始数据自己算：

    基础属性  = Base(当前晋阶) + Add × (等级 - 1)     （与库、Fribbels 一致）
    光锥白值  = 库的 EquipmentPromotionConfig
    光锥叠影  = 库的 EquipmentID2AbilityProperty
    行迹加成  = StarRailRes 行迹节点（fallback_sync 已同步）
    遗器      = 库的 cal_relic_main_affix / cal_relic_sub_affix
    套装      = 库的 RelicSetSkill（只算 2 件 / 4 件的静态属性）

算不出来的地方（新光锥、套装条件效果）直接跳过，并在返回值里标注，
调用方需要明确告诉用户这是估算值。
"""

from __future__ import annotations

from collections import Counter
from typing import Any, Dict, List, Optional

from astrbot.api import logger

try:  # AstrBot 以包的形式加载插件
    from .fallback_sync import get_character_info, get_promotions, get_trait_properties
except ImportError:  # 以普通脚本方式被导入时
    from fallback_sync import (  # type: ignore[no-redef]
        get_character_info,
        get_promotions,
        get_trait_properties,
    )

try:
    from starrail_damage_cal.excel.model import EquipmentPromotionConfig
    from starrail_damage_cal.map.SR_MAP_PATH import (
        EquipmentID2AbilityProperty,
        Property2Name,
        RelicId2SetId,
        RelicSetSkill,
        SetId2Name,
    )
    from starrail_damage_cal.to_data import cal_relic_main_affix, cal_relic_sub_affix

    TABLES_AVAILABLE = True
except Exception:  # 库版本差异：没有这些表就用不了简版面板
    TABLES_AVAILABLE = False

# 与 player_panel 保持一致（不能反向导入，那是循环依赖）
ELEMENT_CN = {
    "Physical": "物理",
    "Fire": "火",
    "Ice": "冰",
    "Thunder": "雷",
    "Lightning": "雷",
    "Wind": "风",
    "Quantum": "量子",
    "Imaginary": "虚数",
}

RELIC_SLOT_CN = {
    1: "头冠",
    2: "手部",
    3: "躯干",
    4: "脚部",
    5: "位面球",
    6: "连结绳",
}


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(value or default)
    except (TypeError, ValueError, AttributeError):
        return default


def _prop_name(prop: str, fallback: str = "") -> str:
    try:
        return str(Property2Name.get(prop) or fallback or prop)
    except Exception:
        return fallback or prop


def _relic_rarity(relic_id: Any) -> int:
    try:
        return max(3, min(5, int(str(relic_id)[0]) - 1))
    except (TypeError, ValueError, IndexError):
        return 5


def _equipment_base(equip: Any) -> Dict[str, float]:
    """光锥白值：库里的晋阶表，键与角色基础属性同名。"""
    if equip is None or not TABLES_AVAILABLE:
        return {}
    try:
        tid = int(getattr(equip, "tid", 0) or 0)
        promotion = int(getattr(equip, "promotion", 0) or 0)
        level = max(1, int(getattr(equip, "level", 1) or 1))
    except (TypeError, ValueError):
        return {}
    if not tid:
        return {}

    for row in EquipmentPromotionConfig:
        if getattr(row, "EquipmentID", None) != tid:
            continue
        if int(getattr(row, "Promotion", 0) or 0) != promotion:
            continue
        out = {}
        for key, base_field, add_field in (
            ("hp", "BaseHP", "BaseHPAdd"),
            ("attack", "BaseAttack", "BaseAttackAdd"),
            ("defence", "BaseDefence", "BaseDefenceAdd"),
        ):
            base = getattr(getattr(row, base_field, None), "Value", 0) or 0
            add = getattr(getattr(row, add_field, None), "Value", 0) or 0
            out[key] = _num(base) + _num(add) * (level - 1)
        return out
    return {}


def _equipment_rank_props(equip: Any) -> List[tuple[str, float]]:
    """光锥叠影的静态属性加成。"""
    if equip is None or not TABLES_AVAILABLE:
        return []
    try:
        tid = str(getattr(equip, "tid", 0) or 0)
        rank = str(getattr(equip, "rank", 1) or 1)
    except Exception:
        return []
    if not tid or tid == "0":
        return []

    try:
        rows = (EquipmentID2AbilityProperty.get(tid) or {}).get(rank) or []
    except Exception:
        return []

    out: List[tuple[str, float]] = []
    for item in rows:
        prop = str(getattr(item, "PropertyType", "") or "")
        value = _num(getattr(getattr(item, "Value", None), "Value", 0))
        if prop and value:
            out.append((prop, value))
    return out


def _set_bonus(set_id: str, count: int) -> List[tuple[str, float]]:
    """套装 2 件 / 4 件的静态属性加成。"""
    if not TABLES_AVAILABLE:
        return []
    out: List[tuple[str, float]] = []
    try:
        bonuses = RelicSetSkill.get(str(set_id)) or {}
    except Exception:
        return []
    for want, need in (("2", 2), ("4", 4)):
        if count < need:
            continue
        try:
            entry = bonuses.get(want)
        except AttributeError:
            entry = None
        if not entry:
            continue
        prop = str(getattr(entry, "Property", "") or getattr(entry, "property", "") or "")
        value = _num(getattr(entry, "Value", 0) or getattr(entry, "value", 0))
        if prop and value:
            out.append((prop, value))
    return out


async def _build_relics(relic_list: Any) -> tuple[List[Dict[str, Any]], List[str]]:
    """把原始遗器整理成面板结构，同时返回套装 id 列表。"""
    relics: List[Dict[str, Any]] = []
    set_ids: List[str] = []

    for relic in relic_list or []:
        try:
            relic_id = int(getattr(relic, "tid", 0) or 0)
            relic_type = int(getattr(relic, "type_", 0) or 0)
            main_affix_id = int(getattr(relic, "mainAffixId", 0) or 0)
            level = int(getattr(relic, "level", 0) or 0)
        except (TypeError, ValueError):
            continue
        if not relic_id:
            continue

        set_id = ""
        try:
            set_id = str(RelicId2SetId.get(str(relic_id)) or "")
        except Exception:
            set_id = ""
        set_name = ""
        try:
            set_name = str(SetId2Name.get(set_id) or "")
        except Exception:
            set_name = ""

        main_property = ""
        main_value = 0.0
        try:
            main_property, main_value = await cal_relic_main_affix(
                relic_id=relic_id,
                set_id=set_id,
                affix_id=main_affix_id,
                relic_type=relic_type,
                relic_level=level,
            )
            main_value = _num(main_value)
        except Exception as exc:
            logger.debug(f"[星铁面板] 简版面板主词条计算失败：{type(exc).__name__}: {exc}")

        subs: List[Dict[str, Any]] = []
        for sub in getattr(relic, "subAffixList", None) or []:
            try:
                affix_id = int(getattr(sub, "affixId", 0) or 0)
                cnt = int(getattr(sub, "cnt", 0) or 0)
                step = int(getattr(sub, "step", 0) or 0)
            except (TypeError, ValueError):
                continue
            try:
                prop, value = await cal_relic_sub_affix(
                    relic_id=relic_id, affix_id=affix_id, cnt=cnt, step=step
                )
                value = _num(value)
            except Exception:
                continue
            if not prop:
                continue
            subs.append(
                {
                    "name": _prop_name(prop),
                    "property": prop,
                    "value": value,
                    "is_percent": not str(prop).endswith("Delta"),
                }
            )

        if set_id:
            set_ids.append(set_id)

        relics.append(
            {
                "id": relic_id,
                "set_id": set_id,
                "rarity": _relic_rarity(relic_id),
                "slot": RELIC_SLOT_CN.get(relic_type, ""),
                "name": _prop_name(main_property),
                "set_name": set_name,
                "level": level,
                "main_name": _prop_name(main_property),
                "main_value": main_value,
                "main_property": main_property,
                "main_is_percent": not str(main_property).endswith("Delta"),
                "subs": subs,
            }
        )

    return relics, set_ids


async def build_simple_panel(avatar: Any) -> Optional[Dict[str, Any]]:
    """用原始数据算一份简版面板，资料不全时返回 None。

    返回结构尽量与 `player_panel.build_character_panel` 对齐，
    并额外带上 `simplified=True`，让调用方知道数值是估算的。
    """
    if not TABLES_AVAILABLE:
        return None

    avatar_id = str(getattr(avatar, "avatarId", "") or "")
    if not avatar_id:
        return None

    promotions = get_promotions(avatar_id)
    if not promotions:
        return None

    info = get_character_info(avatar_id)
    element_en = str(info.get("element") or "")
    name = str(info.get("name") or "") or f"角色{avatar_id}"
    rarity = int(info.get("rarity") or 5)

    try:
        level = max(1, int(getattr(avatar, "level", 1) or 1))
        promotion = max(0, int(getattr(avatar, "promotion", 0) or 0))
    except (TypeError, ValueError):
        level, promotion = 1, 0
    row = promotions[min(promotion, len(promotions) - 1)]

    def stat(key: str) -> tuple[float, float]:
        cell = row.get(key) or [0.0, 0.0]
        try:
            return float(cell[0]), float(cell[1])
        except (TypeError, ValueError, IndexError):
            return 0.0, 0.0

    hp_base, hp_add = stat("hp")
    atk_base, atk_add = stat("atk")
    def_base, def_add = stat("def")
    spd_base, _ = stat("spd")
    base = {
        "hp": hp_base + hp_add * (level - 1),
        "attack": atk_base + atk_add * (level - 1),
        "defence": def_base + def_add * (level - 1),
        "speed": spd_base,
    }
    crit_rate = _num(row.get("cr"), 0.05)
    crit_dmg = _num(row.get("cd"), 0.5)

    add_attr: Dict[str, float] = {}

    def accumulate(items: List[tuple[str, float]]) -> None:
        for prop, value in items:
            if not prop:
                continue
            add_attr[prop] = add_attr.get(prop, 0.0) + value

    # 光锥白值
    equip = getattr(avatar, "equipment", None)
    equip_base = _equipment_base(equip)
    for key, value in equip_base.items():
        base[key] = base.get(key, 0.0) + value

    # 光锥叠影
    accumulate(_equipment_rank_props(equip))

    # 行迹
    for node in getattr(avatar, "skillTreeList", None) or []:
        point_id = getattr(node, "pointId", 0)
        node_level = getattr(node, "level", 0)
        try:
            node_level = int(node_level or 0)
        except (TypeError, ValueError):
            node_level = 0
        if node_level <= 0:
            continue
        accumulate(get_trait_properties(avatar_id, point_id, node_level))

    # 遗器 + 套装
    relics, set_ids = await _build_relics(getattr(avatar, "relicList", None))
    for relic in relics:
        prop = str(relic.get("main_property") or "")
        if prop:
            add_attr[prop] = add_attr.get(prop, 0.0) + _num(relic.get("main_value"))
        for sub in relic.get("subs") or []:
            prop = str(sub.get("property") or "")
            if prop:
                add_attr[prop] = add_attr.get(prop, 0.0) + _num(sub.get("value"))
    for set_id, count in Counter(set_ids).items():
        accumulate(_set_bonus(set_id, count))

    def ratio(prop: str) -> float:
        return add_attr.get(prop, 0.0)

    element_dmg = ratio(f"{element_en}AddedRatio") + ratio("AllDamageAddedRatio")

    return {
        "name": name,
        "avatar_id": avatar_id,
        "rarity": rarity,
        "level": level,
        "rank": int(getattr(avatar, "rank", 0) or 0),
        "element": ELEMENT_CN.get(element_en, element_en or "未知"),
        "element_en": element_en,
        "weapon_name": _weapon_name(equip),
        "weapon_id": int(getattr(equip, "tid", 0) or 0) if equip is not None else 0,
        "weapon_rarity": _weapon_rarity(equip),
        "weapon_level": int(getattr(equip, "level", 0) or 0) if equip is not None else 0,
        "weapon_rank": int(getattr(equip, "rank", 0) or 0) if equip is not None else 0,
        "hp": base["hp"] * (1 + ratio("HPAddedRatio")) + ratio("HPDelta"),
        "attack": base["attack"] * (1 + ratio("AttackAddedRatio")) + ratio("AttackDelta"),
        "defence": base["defence"] * (1 + ratio("DefenceAddedRatio"))
        + ratio("DefenceDelta"),
        "speed": base["speed"] * (1 + ratio("SpeedAddedRatio")) + ratio("SpeedDelta"),
        "crit_rate": crit_rate + ratio("CriticalChanceBase"),
        "crit_dmg": crit_dmg + ratio("CriticalDamageBase"),
        "element_dmg": element_dmg,
        "heal_bonus": ratio("HealRatioBase"),
        "break_effect": ratio("BreakDamageAddedRatioBase"),
        "effect_hit": ratio("StatusProbabilityBase"),
        "effect_res": ratio("StatusResistanceBase"),
        "energy_regen": ratio("SPRatioBase"),
        "relics": relics,
        # 让调用方知道这是估算：没有库的完整校验，新光锥/条件套装可能没算进去
        "simplified": True,
    }


def _weapon_name(equip: Any) -> str:
    if equip is None:
        return "未装备"
    try:
        tid = int(getattr(equip, "tid", 0) or 0)
    except (TypeError, ValueError):
        return "未装备"
    if not tid:
        return "未装备"
    try:
        from starrail_damage_cal.map.SR_MAP_PATH import EquipmentID2Name

        return str(EquipmentID2Name.get(str(tid)) or f"光锥{tid}")
    except Exception:
        return f"光锥{tid}"


def _weapon_rarity(equip: Any) -> int:
    if equip is None:
        return 5
    try:
        tid = str(int(getattr(equip, "tid", 0) or 0))
        from starrail_damage_cal.map.SR_MAP_PATH import EquipmentID2Rarity

        return int(EquipmentID2Rarity.get(tid) or 5)
    except Exception:
        return 5

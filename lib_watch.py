"""检查 starrail_damage_cal 是否有新版本。

这个库决定了「能算哪些角色的面板」：库不收录的角色，插件只能给简版面板。
库更新通常意味着新角色被收录，所以每 5 天问一次 PyPI 就够了，不需要更频繁。

只做「检查」，不自动安装：
    * 插件进程里 pip install 不会生效，Docker 部署更是要重建镜像；
    * 悄悄改用户环境里的依赖风险太大。

检查结果写进 lib_version.json，和 traces.json 同级。
"""

from __future__ import annotations

import json
import time

from pathlib import Path
from typing import Any, Dict, Optional

from astrbot.api import logger

try:  # AstrBot 以包的形式加载插件
    from .guide_store import get_user_dir
except ImportError:  # 以普通脚本方式被导入时
    from guide_store import get_user_dir

import importlib.metadata as md

try:
    import aiohttp
except Exception:  # 极简环境没有 aiohttp 时检查不可用
    aiohttp = None  # type: ignore[assignment]

PYPI_JSON = "https://pypi.org/pypi/starrail_damage_cal/json"
PACKAGE_NAMES = ("starrail-damage-cal", "starrail_damage_cal")
HEADERS = {"User-Agent": "astrbot-plugin-starrail-lab"}
HTTP_TIMEOUT = 15.0

FILE_NAME = "lib_version.json"
CHECK_DAYS = 5

# 上次已读取的文件内容缓存：(mtime, data)
_CACHE: tuple[float, Dict[str, Any]] = (0.0, {})


def _file_path() -> Path:
    return get_user_dir().parent / FILE_NAME


def installed_version() -> str:
    """当前环境里装的版本，读不到返回空字符串。"""
    for name in PACKAGE_NAMES:
        try:
            return md.version(name)
        except Exception:
            continue
    return ""


def read_state() -> Dict[str, Any]:
    """读上次检查结果。文件不存在或损坏都返回空字典。"""
    global _CACHE

    path = _file_path()
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return {}
    if _CACHE[0] == mtime:
        return _CACHE[1]

    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    _CACHE = (mtime, data)
    return data


def checked_at() -> float:
    try:
        return float(read_state().get("checked_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def latest_version() -> str:
    return str(read_state().get("latest") or "")


def has_update() -> bool:
    """上游有比本地更新的版本。"""
    latest = latest_version()
    current = installed_version()
    return bool(latest and current and _newer(latest, current))


def _newer(latest: str, current: str) -> bool:
    """比较版本号，只认数字段，避免 4.10 < 4.9 这种字符串比较错误。"""
    def parts(text: str) -> list[int]:
        out = []
        for chunk in str(text).split("."):
            digits = "".join(ch for ch in chunk if ch.isdigit())
            out.append(int(digits) if digits else 0)
        return out

    a, b = parts(latest), parts(current)
    length = max(len(a), len(b))
    a += [0] * (length - len(a))
    b += [0] * (length - len(b))
    return a > b


def _due(days: float) -> bool:
    return time.time() - checked_at() >= max(1.0, days) * 86400


async def check_updates(force: bool = False, days: float = CHECK_DAYS) -> Dict[str, Any]:
    """问一次 PyPI。距上次检查不到 days 天时直接返回缓存结果。"""
    current = installed_version()
    if not force and not _due(days):
        return {
            "ok": True,
            "skipped": True,
            "installed": current,
            "latest": latest_version(),
            "checked_at": checked_at(),
            "update": has_update(),
        }

    if aiohttp is None:
        return {"ok": False, "error": "缺少 aiohttp，无法检查更新", "installed": current}

    try:
        async with aiohttp.ClientSession(headers=HEADERS) as session:
            async with session.get(
                PYPI_JSON, timeout=aiohttp.ClientTimeout(total=HTTP_TIMEOUT)
            ) as resp:
                if resp.status != 200:
                    return {
                        "ok": False,
                        "error": f"PyPI 返回 HTTP {resp.status}",
                        "installed": current,
                    }
                payload = await resp.json(content_type=None)
    except Exception as exc:
        logger.debug(f"[星铁面板] 检查依赖更新失败：{type(exc).__name__}: {exc}")
        return {
            "ok": False,
            "error": f"{type(exc).__name__}: {exc}",
            "installed": current,
        }

    latest = ""
    if isinstance(payload, dict):
        info = payload.get("info")
        if isinstance(info, dict):
            latest = str(info.get("version") or "").strip()
    if not latest:
        return {"ok": False, "error": "PyPI 返回内容里没有版本号", "installed": current}

    result = {
        "ok": True,
        "installed": current,
        "latest": latest,
        "checked_at": int(time.time()),
        "update": bool(current and _newer(latest, current)),
    }
    try:
        _file_path().write_text(
            json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8"
        )
    except OSError as exc:
        logger.warning(f"[星铁面板] 记录依赖版本失败：{exc}")

    if result["update"]:
        logger.info(
            f"[星铁面板] starrail_damage_cal 有新版本：{current} -> {latest}，"
            "升级后新角色才能算出面板"
        )
    return result


def summary() -> str:
    """给指令/自检用的一行说明。"""
    current = installed_version() or "未安装"
    state = read_state()
    latest = str(state.get("latest") or "")
    stamp = checked_at()
    when = time.strftime("%Y-%m-%d %H:%M", time.localtime(stamp)) if stamp else "从未检查"
    if latest and has_update():
        return f"本地 {current}，PyPI 已发布 {latest}（可升级）；上次检查 {when}"
    if latest:
        return f"本地 {current}，已是最新；上次检查 {when}"
    return f"本地 {current}，尚未检查过更新"


def detail() -> Dict[str, Any]:
    """自检接口用的结构化结果。"""
    state = read_state()
    return {
        "installed": installed_version(),
        "latest": str(state.get("latest") or ""),
        "checked_at": checked_at(),
        "update": has_update(),
        "error": str(state.get("error") or ""),
    }

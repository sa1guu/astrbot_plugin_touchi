import base64
import io
import json
import logging
import os
import re
import time
import uuid
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

import httpx
from PIL import Image, ImageOps

try:
    from astrbot.api import logger
except Exception:
    logger = logging.getLogger("touchi.custom_items")


LEVEL_ALIASES = {
    "blue": "blue",
    "b": "blue",
    "蓝": "blue",
    "蓝色": "blue",
    "蓝品质": "blue",
    "purple": "purple",
    "p": "purple",
    "紫": "purple",
    "紫色": "purple",
    "紫品质": "purple",
    "gold": "gold",
    "g": "gold",
    "金": "gold",
    "金色": "gold",
    "金品质": "gold",
    "red": "red",
    "r": "red",
    "红": "red",
    "红色": "red",
    "大红": "red",
    "红品质": "red",
}

LEVEL_DISPLAY = {
    "blue": "蓝色",
    "purple": "紫色",
    "gold": "金色",
    "red": "红色",
}

RARITY_ALIASES = {
    "normal": "normal",
    "普通": "normal",
    "常规": "normal",
    "默认": "normal",
    "rare": "rare",
    "稀有": "rare",
    "ultra": "ultra_rare",
    "ultra_rare": "ultra_rare",
    "超稀有": "ultra_rare",
    "极稀有": "ultra_rare",
    "传说": "ultra_rare",
}

RARITY_DISPLAY = {
    "normal": "普通",
    "rare": "稀有",
    "ultra_rare": "超稀有",
}

MAX_IMAGE_BYTES = 10 * 1024 * 1024  # 10 MB
SESSION_TTL_SECONDS = 300  # 5 minutes


def parse_value(text: str) -> Optional[int]:
    """解析价值字符串，支持 500000、500,000、50w、50万、1.5m 等格式。"""
    if not text:
        return None
    cleaned = text.strip().lower().replace(",", "").replace("，", "")
    # 去掉前缀如 "价值=" / "价值:"
    cleaned = re.sub(r"^(价值|价格|value|price)[:=：]\s*", "", cleaned)

    match = re.fullmatch(r"(\d+(?:\.\d+)?)(w|万|k|千|m|百万)?", cleaned)
    if not match:
        return None

    num = float(match.group(1))
    unit = match.group(2)
    multiplier = {
        None: 1,
        "k": 1_000,
        "千": 1_000,
        "w": 10_000,
        "万": 10_000,
        "m": 1_000_000,
        "百万": 1_000_000,
    }[unit]
    val = int(round(num * multiplier))
    if val < 0:
        return None
    return val


def parse_level(text: str) -> Optional[str]:
    """解析品质颜色。"""
    if not text:
        return None
    cleaned = re.sub(r"^(品质|颜色|等级|level|color)[:=：]\s*", "", text.strip().lower())
    return LEVEL_ALIASES.get(cleaned)


def parse_size(text: str) -> Optional[Tuple[int, int, str]]:
    """解析尺寸，例如 1x1、2x3、2*3、2×3。返回 (w, h, 'WxH')。"""
    if not text:
        return None
    cleaned = re.sub(r"^(尺寸|大小|格子|size)[:=：]\s*", "", text.strip().lower())
    match = re.fullmatch(r"(\d+)\s*[x\*×]\s*(\d+)", cleaned)
    if not match:
        return None
    w, h = int(match.group(1)), int(match.group(2))
    if not (1 <= w <= 7 and 1 <= h <= 7):
        return None
    return w, h, f"{w}x{h}"


def parse_rarity(text: str) -> Optional[str]:
    """解析稀有度档位。"""
    if not text:
        return None
    cleaned = re.sub(r"^(稀有度|稀有|爆率|rarity)[:=：]\s*", "", text.strip().lower())
    return RARITY_ALIASES.get(cleaned)


def parse_drop_weight(text: str) -> Optional[float]:
    """解析自定义概率倍率，例如 权重=2.0 或 概率=0.5。"""
    if not text:
        return None
    match = re.fullmatch(r"(?:权重|概率|倍率|weight)[:=：]\s*(\d+(?:\.\d+)?)", text.strip().lower())
    if not match:
        return None
    weight = float(match.group(1))
    if weight <= 0 or weight > 100:
        return None
    return weight


def infer_level_from_value(value: int) -> str:
    """未指定品质时按价值自动推断品质。"""
    if value >= 180_000:
        return "red"
    if value >= 55_000:
        return "gold"
    if value >= 15_000:
        return "purple"
    return "blue"


def parse_item_params(tokens: List[str], require_name_and_value: bool = True) -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """解析物品参数列表。

    支持：
      - 位置参数: 名称 价值 [品质] [尺寸] [稀有度] [权重=1.0]
      - 任意顺序的可选参数（在名称和价值之后），或带键名的参数（如 名称=大饼 价值=88w 品质=红 尺寸=2x2 稀有度=稀有 权重=1.5）
    """
    if not tokens:
        return None, "请提供物品参数，格式：名称 价值 [品质] [尺寸] [稀有度]"

    parsed: Dict[str, Any] = {}
    positional: List[str] = []

    for raw in tokens:
        token = raw.strip()
        if not token:
            continue

        # 带前缀的显式键值参数
        name_match = re.match(r"^(?:名称|名字|name)[:=：](.+)$", token, re.IGNORECASE)
        if name_match:
            parsed["display_name"] = name_match.group(1).strip()
            continue

        val_match = re.match(r"^(?:价值|价格|value|price)[:=：](.+)$", token, re.IGNORECASE)
        if val_match:
            v = parse_value(val_match.group(1))
            if v is None:
                return None, f"无效的价值参数：{token}"
            parsed["value"] = v
            continue

        w = parse_drop_weight(token)
        if w is not None:
            parsed["drop_weight"] = w
            continue

        lvl_key = re.match(r"^(?:品质|颜色|等级|level|color)[:=：](.+)$", token, re.IGNORECASE)
        if lvl_key:
            lvl = parse_level(lvl_key.group(1))
            if not lvl:
                return None, f"无效的品质：{token}（支持 蓝/紫/金/红）"
            parsed["level"] = lvl
            continue

        size_key = re.match(r"^(?:尺寸|大小|格子|size)[:=：](.+)$", token, re.IGNORECASE)
        if size_key:
            sz = parse_size(size_key.group(1))
            if not sz:
                return None, f"无效的尺寸：{token}（支持 1x1 到 7x7，如 2x2、3x4）"
            parsed["grid_width"], parsed["grid_height"], parsed["size"] = sz
            continue

        rar_key = re.match(r"^(?:稀有度|稀有|爆率|rarity)[:=：](.+)$", token, re.IGNORECASE)
        if rar_key:
            rar = parse_rarity(rar_key.group(1))
            if not rar:
                return None, f"无效的稀有度：{token}（支持 普通/稀有/超稀有）"
            parsed["rarity"] = rar
            continue

        positional.append(token)

    # 解析位置参数
    # 前两个优先识别为 名称 和 价值（如果尚未通过键值指定）
    remaining: List[str] = []
    for tok in positional:
        if "display_name" not in parsed:
            # 若第一个位置参数本身不是纯选项，则作为名称
            if require_name_and_value:
                parsed["display_name"] = tok
                continue
        if "value" not in parsed:
            v = parse_value(tok)
            if v is not None:
                parsed["value"] = v
                continue
        remaining.append(tok)

    # 对剩余位置参数智能识别品质、尺寸、稀有度
    unknown_tokens: List[str] = []
    for tok in remaining:
        lvl = parse_level(tok)
        if lvl and "level" not in parsed:
            parsed["level"] = lvl
            continue
        sz = parse_size(tok)
        if sz and "size" not in parsed:
            parsed["grid_width"], parsed["grid_height"], parsed["size"] = sz
            continue
        rar = parse_rarity(tok)
        if rar and "rarity" not in parsed:
            parsed["rarity"] = rar
            continue
        if "value" not in parsed:
            v = parse_value(tok)
            if v is not None:
                parsed["value"] = v
                continue
        unknown_tokens.append(tok)

    if unknown_tokens:
        if require_name_and_value and "display_name" in parsed and "value" not in parsed:
            return None, f"无法解析价值或参数：{' '.join(unknown_tokens)}（价值支持整数或如 50w / 100万）"
        return None, f"无法识别的参数：{' '.join(unknown_tokens)}"

    if require_name_and_value:
        if not parsed.get("display_name"):
            return None, "缺少物品名称"
        if "value" not in parsed:
            return None, "缺少物品价值（例如：500000 或 50w）"

    if "display_name" in parsed and len(parsed["display_name"]) > 40:
        return None, "物品名称过长（最多40个字符）"

    return parsed, None


def _normalize_image_to_png(image_bytes: bytes) -> bytes:
    """校验图片字节并转换为标准 RGBA PNG。"""
    if not image_bytes:
        raise ValueError("图片数据为空")
    if len(image_bytes) > MAX_IMAGE_BYTES:
        raise ValueError("图片过大（最大支持 10MB）")

    with Image.open(io.BytesIO(image_bytes)) as img:
        # 处理动图时取第一帧
        if getattr(img, "is_animated", False):
            img.seek(0)
        img = ImageOps.exif_transpose(img)
        rgba = img.convert("RGBA")
        # 限制极端分辨率，防止内存占用过大
        max_dim = 1024
        if rgba.width > max_dim or rgba.height > max_dim:
            rgba.thumbnail((max_dim, max_dim), Image.LANCZOS)
        out = io.BytesIO()
        rgba.save(out, format="PNG")
        return out.getvalue()


async def _load_bytes_from_image_component(comp: Any) -> Optional[bytes]:
    """从 AstrBot Image 消息组件中提取图片字节。"""
    # 1. 优先尝试 AstrBot 新版本提供的 convert_to_file_path
    convert_fn = getattr(comp, "convert_to_file_path", None)
    if callable(convert_fn):
        try:
            file_path = await convert_fn()
            if file_path and os.path.isfile(file_path):
                with open(file_path, "rb") as f:
                    return f.read()
        except Exception as e:
            logger.debug(f"convert_to_file_path 获取图片失败，尝试其他方式: {e}")

    # 2. 尝试 comp.file
    file_attr = getattr(comp, "file", None)
    if isinstance(file_attr, str) and file_attr:
        if file_attr.startswith("base64://"):
            try:
                return base64.b64decode(file_attr[len("base64://"):])
            except Exception as e:
                logger.warning(f"解析 base64 图片失败: {e}")
        elif file_attr.startswith("file:///"):
            local_path = file_attr[len("file:///"):]
            if os.name != "nt" and not local_path.startswith("/"):
                local_path = "/" + local_path
            if os.path.isfile(local_path):
                with open(local_path, "rb") as f:
                    return f.read()
        elif file_attr.startswith(("http://", "https://")):
            data = await _download_url_bytes(file_attr)
            if data:
                return data
        elif os.path.isfile(file_attr):
            with open(file_attr, "rb") as f:
                return f.read()

    # 3. 尝试 comp.url
    url_attr = getattr(comp, "url", None)
    if isinstance(url_attr, str) and url_attr.startswith(("http://", "https://")):
        data = await _download_url_bytes(url_attr)
        if data:
            return data

    return None


async def _download_url_bytes(url: str) -> Optional[bytes]:
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            resp = await client.get(url)
            resp.raise_for_status()
            if len(resp.content) > MAX_IMAGE_BYTES:
                raise ValueError("图片超过 10MB 限制")
            return resp.content
    except Exception as e:
        logger.warning(f"下载图片失败 ({url}): {e}")
        return None


def _iter_message_components(event: Any) -> List[Any]:
    """兼容不同 AstrBot 版本提取消息组件列表。"""
    if hasattr(event, "get_messages") and callable(event.get_messages):
        msgs = event.get_messages()
        if msgs:
            return list(msgs)
    msg_obj = getattr(event, "message_obj", None)
    if msg_obj is not None:
        msgs = getattr(msg_obj, "message", None)
        if msgs:
            return list(msgs)
    return []


def _is_image_component(comp: Any) -> bool:
    cls_name = type(comp).__name__
    if cls_name == "Image":
        return True
    comp_type = getattr(comp, "type", None)
    return str(comp_type).lower() == "image"


async def extract_image_bytes_from_event(event: Any) -> Optional[bytes]:
    """从当前消息或引用回复消息中提取第一张图片的字节数据。"""
    components = _iter_message_components(event)

    # 先找直接附带的图片
    for comp in components:
        if _is_image_component(comp):
            data = await _load_bytes_from_image_component(comp)
            if data:
                return data

    # 再找引用消息（Reply）里的图片
    for comp in components:
        if type(comp).__name__ == "Reply" or str(getattr(comp, "type", "")).lower() == "reply":
            reply_chain = getattr(comp, "chain", None) or []
            for sub in reply_chain:
                if _is_image_component(sub):
                    data = await _load_bytes_from_image_component(sub)
                    if data:
                        return data

    return None


class CustomItemManager:
    """管理员自定义偷吃物品管理器（持久化在 plugin_data 目录，支持热更新与多轮对话引导）。"""

    def __init__(self, storage_dir: str):
        self.storage_dir = storage_dir
        os.makedirs(self.storage_dir, exist_ok=True)
        self.meta_path = os.path.join(self.storage_dir, "custom_items.json")
        self._sessions: Dict[Tuple[str, str], Dict[str, Any]] = {}

    # ---------------- 持久化 CRUD ----------------

    def _load_meta(self) -> List[Dict[str, Any]]:
        if not os.path.exists(self.meta_path):
            return []
        try:
            with open(self.meta_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, list):
                return data
        except Exception as e:
            logger.error(f"读取自定义物品配置失败: {e}")
        return []

    def _save_meta(self, items: List[Dict[str, Any]]) -> None:
        os.makedirs(self.storage_dir, exist_ok=True)
        tmp_path = self.meta_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(items, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, self.meta_path)

    def list_items(self) -> List[Dict[str, Any]]:
        items = self._load_meta()
        valid: List[Dict[str, Any]] = []
        for item in items:
            file_path = os.path.join(self.storage_dir, item.get("filename", ""))
            if os.path.isfile(file_path):
                item_copy = dict(item)
                item_copy["path"] = file_path
                valid.append(item_copy)
        return valid

    def find_item(self, identifier: str) -> Optional[Dict[str, Any]]:
        key = identifier.strip()
        if not key:
            return None
        items = self._load_meta()
        for item in items:
            if (
                item.get("id") == key
                or item.get("display_name") == key
                or item.get("base_name") == key
            ):
                return item
        # 宽松大小写匹配
        key_lower = key.lower()
        for item in items:
            if (
                str(item.get("id", "")).lower() == key_lower
                or str(item.get("display_name", "")).lower() == key_lower
            ):
                return item
        return None

    def add_item(
        self,
        image_bytes: bytes,
        display_name: str,
        value: int,
        level: Optional[str] = None,
        size: str = "1x1",
        rarity: str = "normal",
        drop_weight: float = 1.0,
        created_by: str = "",
    ) -> Dict[str, Any]:
        png_bytes = _normalize_image_to_png(image_bytes)

        parsed_sz = parse_size(size)
        if not parsed_sz:
            raise ValueError(f"无效尺寸: {size}（需在 1x1 到 7x7 之间）")
        grid_w, grid_h, size_norm = parsed_sz

        level_norm = parse_level(level) if level else infer_level_from_value(value)
        if not level_norm:
            raise ValueError(f"无效品质: {level}")

        rarity_norm = parse_rarity(rarity) if rarity else "normal"
        if not rarity_norm:
            raise ValueError(f"无效稀有度: {rarity}")

        if value < 0:
            raise ValueError("价值不能为负数")

        items = self._load_meta()
        for existing in items:
            if existing.get("display_name") == display_name:
                raise ValueError(f"已存在同名自定义物品“{display_name}”，请换个名字或使用“修改物品”指令")

        item_id = f"custom_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:6]}"
        base_name = f"{level_norm}_{size_norm}_{item_id}"
        filename = f"{base_name}_{value}.png"
        file_path = os.path.join(self.storage_dir, filename)

        with open(file_path, "wb") as f:
            f.write(png_bytes)

        record = {
            "id": item_id,
            "display_name": display_name,
            "level": level_norm,
            "size": size_norm,
            "grid_width": grid_w,
            "grid_height": grid_h,
            "value": int(value),
            "rarity": rarity_norm,
            "drop_weight": float(drop_weight),
            "base_name": base_name,
            "filename": filename,
            "created_by": str(created_by),
            "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        }
        items.append(record)
        self._save_meta(items)

        record_with_path = dict(record)
        record_with_path["path"] = file_path
        return record_with_path

    def update_item(
        self,
        identifier: str,
        display_name: Optional[str] = None,
        value: Optional[int] = None,
        level: Optional[str] = None,
        size: Optional[str] = None,
        rarity: Optional[str] = None,
        drop_weight: Optional[float] = None,
        image_bytes: Optional[bytes] = None,
    ) -> Dict[str, Any]:
        items = self._load_meta()
        target_idx = None
        key = identifier.strip()
        for idx, item in enumerate(items):
            if (
                item.get("id") == key
                or item.get("display_name") == key
                or item.get("base_name") == key
            ):
                target_idx = idx
                break
        if target_idx is None:
            raise ValueError(f"未找到自定义物品：{identifier}")

        item = dict(items[target_idx])
        old_file = os.path.join(self.storage_dir, item["filename"])

        if display_name is not None:
            for idx, other in enumerate(items):
                if idx != target_idx and other.get("display_name") == display_name:
                    raise ValueError(f"已存在同名自定义物品“{display_name}”")
            item["display_name"] = display_name

        if value is not None:
            if value < 0:
                raise ValueError("价值不能为负数")
            item["value"] = int(value)

        if level is not None:
            lvl = parse_level(level)
            if not lvl:
                raise ValueError(f"无效品质：{level}")
            item["level"] = lvl

        if size is not None:
            sz = parse_size(size)
            if not sz:
                raise ValueError(f"无效尺寸：{size}")
            item["grid_width"], item["grid_height"], item["size"] = sz

        if rarity is not None:
            rar = parse_rarity(rarity)
            if not rar:
                raise ValueError(f"无效稀有度：{rarity}")
            item["rarity"] = rar

        if drop_weight is not None:
            if drop_weight <= 0 or drop_weight > 100:
                raise ValueError("权重必须在 0 到 100 之间")
            item["drop_weight"] = float(drop_weight)

        new_base_name = f"{item['level']}_{item['size']}_{item['id']}"
        new_filename = f"{new_base_name}_{item['value']}.png"
        new_file = os.path.join(self.storage_dir, new_filename)

        if image_bytes is not None:
            png_bytes = _normalize_image_to_png(image_bytes)
            with open(new_file, "wb") as f:
                f.write(png_bytes)
            if os.path.isfile(old_file) and os.path.abspath(old_file) != os.path.abspath(new_file):
                try:
                    os.remove(old_file)
                except OSError:
                    pass
        elif os.path.abspath(old_file) != os.path.abspath(new_file) and os.path.isfile(old_file):
            os.replace(old_file, new_file)

        item["base_name"] = new_base_name
        item["filename"] = new_filename
        item["updated_at"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        items[target_idx] = item
        self._save_meta(items)

        result = dict(item)
        result["path"] = new_file
        return result

    def delete_item(self, identifier: str) -> Dict[str, Any]:
        items = self._load_meta()
        target_idx = None
        key = identifier.strip()
        for idx, item in enumerate(items):
            if (
                item.get("id") == key
                or item.get("display_name") == key
                or item.get("base_name") == key
            ):
                target_idx = idx
                break
        if target_idx is None:
            raise ValueError(f"未找到自定义物品：{identifier}")

        removed = items.pop(target_idx)
        self._save_meta(items)

        file_path = os.path.join(self.storage_dir, removed.get("filename", ""))
        if os.path.isfile(file_path):
            try:
                os.remove(file_path)
            except OSError as e:
                logger.warning(f"删除自定义物品图片失败 ({file_path}): {e}")
        return removed

    # ---------------- 多轮对话会话管理 ----------------

    def _cleanup_expired_sessions(self) -> None:
        now = time.time()
        expired = [k for k, v in self._sessions.items() if now - v.get("updated_at", 0) > SESSION_TTL_SECONDS]
        for k in expired:
            del self._sessions[k]

    def start_session(
        self,
        session_id: str,
        user_id: str,
        image_bytes: Optional[bytes] = None,
        params: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        self._cleanup_expired_sessions()
        key = (str(session_id), str(user_id))
        state = {
            "image_bytes": image_bytes,
            "params": dict(params or {}),
            "updated_at": time.time(),
        }
        self._sessions[key] = state
        return state

    def get_session(self, session_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        self._cleanup_expired_sessions()
        key = (str(session_id), str(user_id))
        return self._sessions.get(key)

    def update_session(self, session_id: str, user_id: str, **updates: Any) -> Optional[Dict[str, Any]]:
        key = (str(session_id), str(user_id))
        state = self._sessions.get(key)
        if not state:
            return None
        state.update(updates)
        state["updated_at"] = time.time()
        return state

    def clear_session(self, session_id: str, user_id: str) -> None:
        self._sessions.pop((str(session_id), str(user_id)), None)

    @staticmethod
    def format_item_summary(item: Dict[str, Any]) -> str:
        level_cn = LEVEL_DISPLAY.get(item.get("level", ""), item.get("level", ""))
        rarity_cn = RARITY_DISPLAY.get(item.get("rarity", "normal"), item.get("rarity", "normal"))
        weight = item.get("drop_weight", 1.0)
        weight_str = f" | 权重: {weight:g}x" if weight != 1.0 else ""
        return (
            f"📦 名称: {item['display_name']}\n"
            f"💰 价值: {item['value']:,} 哈夫币\n"
            f"🎨 品质: {level_cn} ({item['level']})\n"
            f"📐 尺寸: {item['size']}\n"
            f"✨ 稀有度: {rarity_cn}{weight_str}\n"
            f"🆔 ID: {item['id']}"
        )

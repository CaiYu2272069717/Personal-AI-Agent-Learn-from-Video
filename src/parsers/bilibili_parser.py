"""B站链接解析器：优先 WBI 字幕直取，回退 yt-dlp 纯音频直下

支持 BV号、b23.tv 短链、完整 URL；多P检测；CC/AI 字幕直接提取。
"""

import asyncio
import hashlib
import logging
import re
import time
import urllib.parse
from typing import Optional

import requests

from ..config import get_config
from .router import ParseResult

logger = logging.getLogger(__name__)

_WBI_MIXIN_KEY_ENC_TAB = [
    46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35,
    27, 43, 5, 49, 33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13,
    37, 48, 7, 16, 24, 55, 40, 61, 26, 17, 0, 1, 60, 51, 30, 4,
    22, 25, 54, 21, 56, 59, 6, 63, 57, 62, 11, 36, 20, 34, 44, 52,
]

_BILI_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Referer": "https://www.bilibili.com/",
}


def _get_mixin_key(orig: str) -> str:
    return "".join(orig[i] for i in _WBI_MIXIN_KEY_ENC_TAB if i < len(orig))[:32]


def _sign_wbi_params(params: dict, img_key: str, sub_key: str) -> dict:
    mixin_key = _get_mixin_key(img_key + sub_key)
    signed = {k: v for k, v in params.items()}
    signed["wts"] = round(time.time())
    signed = dict(sorted(signed.items()))
    cleaned = {
        k: "".join(ch for ch in str(v) if ch not in "!'()*")
        for k, v in signed.items()
    }
    query = urllib.parse.urlencode(cleaned)
    cleaned["w_rid"] = hashlib.md5((query + mixin_key).encode("utf-8")).hexdigest()
    return cleaned


def _format_timestamp(seconds: float) -> str:
    sec = max(0, int(seconds))
    m, s = divmod(sec, 60)
    h, m = divmod(m, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _extract_bvid(text: str) -> str:
    m = re.search(r"(BV[0-9A-Za-z]{10})", text or "")
    return m.group(1) if m else ""


def _extract_page_num(url: str) -> int:
    m = re.search(r"[?&]p=(\d+)", url or "")
    return max(1, int(m.group(1))) if m else 1


class BilibiliParser:
    """B站视频解析器（支持字幕直取 + 纯音频回退）"""

    async def parse(self, url: str) -> ParseResult:
        """解析 B 站链接"""
        return await asyncio.to_thread(self._parse_sync, url)

    def _parse_sync(self, url: str) -> ParseResult:
        """同步解析"""
        import yt_dlp

        ydl_opts = {
            'quiet': True,
            'no_warnings': True,
            'extract_flat': 'in_playlist',  # 不下载，仅提取信息
            'skip_download': True,
        }

        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            info = ydl.extract_info(url, download=False)

        if info is None:
            raise ValueError(f"无法解析 B 站链接: {url}")

        # 检测是否为合集/多P
        entries = info.get('entries')
        if entries:
            parts = []
            for entry in entries:
                parts.append({
                    'title': entry.get('title', ''),
                    'url': entry.get('url', '') or entry.get('webpage_url', ''),
                    'duration': entry.get('duration', 0),
                    'id': entry.get('id', ''),
                })
            return ParseResult(
                source='bilibili',
                source_id=info.get('id', ''),
                title=info.get('title', ''),
                url=info.get('webpage_url', url),
                author=info.get('uploader', ''),
                content_type='video',
                is_multi_part=True,
                parts=parts,
            )

        webpage_url = info.get('webpage_url', url) or url
        source_id = info.get('id', '') or _extract_bvid(webpage_url)
        subtitle_text = ""

        # 优先尝试直接获取 B 站 CC / AI 字幕（零下载、零 ASR 耗时）
        bili_cfg = getattr(get_config(), "bilibili", None)
        if bili_cfg is None or getattr(bili_cfg, "prefer_subtitle", True):
            bvid = _extract_bvid(source_id) or _extract_bvid(webpage_url)
            if bvid:
                subtitle_text = self._try_fetch_subtitle(
                    bvid=bvid,
                    page=_extract_page_num(url),
                    cookie=getattr(bili_cfg, "cookie", "") if bili_cfg else "",
                    preferred_lang=getattr(bili_cfg, "preferred_lang", "zh-CN") if bili_cfg else "zh-CN",
                )

        return ParseResult(
            source='bilibili',
            source_id=source_id,
            title=info.get('title', ''),
            url=webpage_url,
            video_url=info.get('url', ''),
            author=info.get('uploader', ''),
            duration_sec=info.get('duration', 0) or 0,
            content_type='video',
            is_multi_part=False,
            text_content=subtitle_text,
        )

    def _try_fetch_subtitle(
        self,
        bvid: str,
        page: int = 1,
        cookie: str = "",
        preferred_lang: str = "zh-CN",
    ) -> str:
        """尝试通过 B 站 WBI 接口直取字幕；任何异常均静默回退到音频 ASR。"""
        headers = dict(_BILI_HEADERS)
        if cookie and cookie.strip():
            headers["Cookie"] = cookie.strip()

        try:
            view_resp = requests.get(
                "https://api.bilibili.com/x/web-interface/view",
                params={"bvid": bvid},
                headers=headers,
                timeout=10,
            )
            view_data = view_resp.json()
            if view_data.get("code") != 0:
                return ""
            data = view_data.get("data") or {}
            aid = data.get("aid")
            pages = data.get("pages") or []
            cid = None
            if pages and 1 <= page <= len(pages):
                cid = pages[page - 1].get("cid")
            if not cid:
                cid = data.get("cid")
            if not aid or not cid:
                return ""

            # 获取 WBI 密钥
            nav_resp = requests.get(
                "https://api.bilibili.com/x/web-interface/nav",
                headers=headers,
                timeout=10,
            )
            wbi_img = ((nav_resp.json().get("data") or {}).get("wbi_img") or {})
            img_url = wbi_img.get("img_url", "")
            sub_url = wbi_img.get("sub_url", "")
            if not img_url or not sub_url:
                return ""
            img_key = img_url.rsplit("/", 1)[-1].split(".")[0]
            sub_key = sub_url.rsplit("/", 1)[-1].split(".")[0]

            signed_params = _sign_wbi_params({"aid": aid, "cid": cid}, img_key, sub_key)
            player_resp = requests.get(
                "https://api.bilibili.com/x/player/wbi/v2",
                params=signed_params,
                headers=headers,
                timeout=10,
            )
            player_data = player_resp.json()
            if player_data.get("code") != 0:
                return ""
            subtitles = (
                ((player_data.get("data") or {}).get("subtitle") or {}).get("subtitles")
                or []
            )
            if not subtitles:
                return ""

            chosen = self._pick_subtitle(subtitles, preferred_lang)
            sub_json_url = (chosen or {}).get("subtitle_url") or ""
            if not sub_json_url:
                return ""
            if sub_json_url.startswith("//"):
                sub_json_url = "https:" + sub_json_url

            sub_resp = requests.get(sub_json_url, headers=headers, timeout=10)
            body = (sub_resp.json() or {}).get("body") or []
            lines = []
            for item in body:
                content = str(item.get("content", "")).strip()
                if not content:
                    continue
                ts = _format_timestamp(float(item.get("from", 0)))
                lines.append(f"[{ts}] {content}")
            return "\n".join(lines)
        except Exception as exc:
            logger.debug(f"B站字幕直取未命中（将回退纯音频 ASR）: {exc}")
            return ""

    @staticmethod
    def _pick_subtitle(subtitles: list, preferred_lang: str) -> Optional[dict]:
        pref = (preferred_lang or "zh-CN").lower()
        # 1. 精确匹配优先语言
        for sub in subtitles:
            if str(sub.get("lan", "")).lower() == pref:
                return sub
        # 2. 中文优先（含 ai-zh / zh-Hans / zh-Hant）
        for sub in subtitles:
            lan = str(sub.get("lan", "")).lower()
            if "zh" in lan:
                return sub
        # 3. 兜底取第一条可用字幕
        return subtitles[0] if subtitles else None

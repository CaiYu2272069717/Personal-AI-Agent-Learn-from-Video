"""抖音链接解析器：支持视频、图集（note/slides）与长文章。

抖音早期可用的 ``iesdouyin.com/share/video/<id>`` 页面里的
``window._ROUTER_DATA.loaderData`` 已不再携带 ``videoInfoRes``，只剩一层壳数据，
因此视频、图集、文章都会解析失败。当前统一走 Web 端详情接口
``https://www.douyin.com/aweme/v1/web/aweme/detail/``，它对三种内容返回同构的
``aweme_detail``。

该接口只需匿名会话 cookie（``ttwid`` / ``UIFID_TEMP``），但风控会随机返回空体或
``Blocked by ArgusSecurityPlugin``。实测「新建 session + 预热若干站内页面 + 被拦截后
补预热重试」可以把成功率推到接近 100%，所以这里把重试策略固化下来。
"""

import re
import json
import time
import asyncio
from typing import List, Optional, Tuple

import requests

from .router import ParseResult

MOBILE_UA = (
    'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) '
    'AppleWebKit/605.1.15 (KHTML, like Gecko) '
    'EdgiOS/121.0.2277.107 Version/17.0 Mobile/15E148 Safari/604.1'
)
DESKTOP_UA = (
    'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 '
    '(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36'
)

# 供 downloader 与历史调用方复用的移动端请求头。
HEADERS = {'User-Agent': MOBILE_UA}

DETAIL_ENDPOINT = "https://www.douyin.com/aweme/v1/web/aweme/detail/"

# 预热用的站内页面。首页 / hot / discover 只会下发 __ac_nonce，换不到可用会话，
# 这几个二级页面才会下发 ttwid + UIFID_TEMP。
WARMUP_PAGES = (
    "https://www.douyin.com/follow",
    "https://www.douyin.com/series",
    "https://www.douyin.com/friend",
)

# 两套参数交替使用：完整参数集与精简参数集都能命中，轮换可降低连续被拦截的概率。
DETAIL_PARAM_SETS = (
    {
        "device_platform": "webapp", "aid": "6383", "channel": "channel_pc_web",
        "version_code": "170400", "version_name": "17.4.0",
        "cookie_enabled": "true", "platform": "PC",
    },
    {"device_platform": "webapp", "aid": "6383"},
)

_ID_IN_PATH = re.compile(r"/(?:video|note|slides|article|share/video|share/note)/(\d{6,})")
_MODAL_ID = re.compile(r"[?&]modal_id=(\d{6,})")


class DouyinParser:
    """抖音视频 / 图集 / 文章解析器"""

    async def parse(self, share_text: str) -> ParseResult:
        return await asyncio.to_thread(self._parse_sync, share_text)

    # ─── 主流程 ────────────────────────────────────────────

    def _parse_sync(self, share_text: str) -> ParseResult:
        urls = re.findall(r'https?://[^\s<>"\']+', share_text)
        if not urls:
            raise ValueError("未找到有效的抖音分享链接")
        share_url = urls[0].rstrip('.,;!?')

        aweme_id, kind_hint = self._resolve_aweme_id(share_url)
        referer = self._canonical_url(aweme_id, kind_hint)

        aweme = self._fetch_detail(aweme_id, referer)
        if aweme:
            return self._build_result(aweme, aweme_id)

        if kind_hint == "article":
            # 文章不存在于旧版分享页，直接尝试已渲染 HTML。
            return self._parse_article_fallback(aweme_id, referer)

        # 视频/图集：详情接口彻底不可用时退回旧版分享页（历史结构，现网多数已失效）。
        legacy = self._parse_legacy_share_page(aweme_id)
        if legacy:
            return legacy

        detail_error = getattr(self, "last_detail_error", "") or "未知原因"
        raise ValueError(
            f"抖音解析失败：详情接口未返回内容，请稍后重试（{detail_error}）"
        )

    # ─── ID 解析 ───────────────────────────────────────────

    def _resolve_aweme_id(self, url: str) -> Tuple[str, str]:
        """返回 (aweme_id, 类型提示)。类型提示只用于挑选 Referer。"""
        found = self._match_id(url)
        if found:
            return found

        # 短链 v.douyin.com/xxx：跟随重定向拿到真实路径。
        try:
            resp = requests.get(
                url,
                headers={'User-Agent': DESKTOP_UA},
                allow_redirects=True,
                timeout=15,
            )
        except requests.RequestException as exc:
            raise ValueError(f"抖音链接跳转失败: {exc}") from exc

        found = self._match_id(getattr(resp, "url", "") or "")
        if found:
            return found
        found = self._match_id(getattr(resp, "text", "") or "")
        if found:
            return found
        raise ValueError("无法从抖音链接中解析内容 ID，请确认链接完整")

    @staticmethod
    def _match_id(text: str) -> Optional[Tuple[str, str]]:
        match = _ID_IN_PATH.search(text or "")
        if match:
            matched = match.group(0)
            if "/article/" in matched:
                kind = "article"
            elif "note" in matched or "slides" in matched:
                kind = "note"
            else:
                kind = "video"
            return match.group(1), kind
        match = _MODAL_ID.search(text or "")
        if match:
            return match.group(1), "video"
        return None

    @staticmethod
    def _canonical_url(aweme_id: str, kind: str) -> str:
        path = {"article": "article", "note": "note"}.get(kind, "video")
        return f"https://www.douyin.com/{path}/{aweme_id}"

    # ─── 详情接口 ──────────────────────────────────────────

    def _new_session(self) -> requests.Session:
        session = requests.Session()
        session.headers.update({
            "User-Agent": DESKTOP_UA,
            "Accept-Language": "zh-CN,zh;q=0.9",
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        })
        return session

    def _warmup(self, session: requests.Session, pages: List[str]) -> None:
        """访问站内页面换取匿名会话 cookie；拿到 odin_tt 说明会话已可用。"""
        for page in pages:
            try:
                session.get(page, timeout=15)
            except requests.RequestException:
                continue
            try:
                cookies = session.cookies.get_dict()
            except Exception:  # noqa: BLE001 - 异常 cookie jar 不应打断主流程
                cookies = {}
            if "odin_tt" in cookies:
                return

    def _warmup_plan(self, attempt: int, referer: str) -> List[str]:
        offset = attempt % len(WARMUP_PAGES)
        rotated = list(WARMUP_PAGES[offset:]) + list(WARMUP_PAGES[:offset])
        # 目标页本身也是有效预热页，且顺带确认内容可公开访问。
        if attempt % 2:
            return [referer] + rotated[:2]
        return rotated[:2] + [referer]

    def _request_detail(
        self,
        session: requests.Session,
        aweme_id: str,
        referer: str,
        params: dict,
    ) -> Tuple[str, object]:
        """返回 (verdict, payload)，verdict 取值 ok / retry / filtered。"""
        query = {**params, "aweme_id": aweme_id}
        try:
            resp = session.get(
                DETAIL_ENDPOINT,
                params=query,
                headers={"Referer": referer, "Accept": "application/json, text/plain, */*"},
                timeout=20,
            )
        except requests.RequestException as exc:
            return "retry", f"请求异常: {exc}"

        raw = resp.content or b""
        if isinstance(raw, str):
            raw = raw.encode("utf-8", "replace")
        if not raw.strip():
            return "retry", f"接口返回空响应 (HTTP {getattr(resp, 'status_code', '?')})"
        try:
            payload = json.loads(raw.decode("utf-8", "replace"))
        except (ValueError, json.JSONDecodeError):
            head = raw[:80].decode("utf-8", "replace")
            return "retry", f"接口返回非 JSON: {head}"
        if not isinstance(payload, dict):
            return "retry", "接口返回结构异常"

        aweme = payload.get("aweme_detail")
        if isinstance(aweme, dict) and (
            aweme.get("article_info") or aweme.get("video") or aweme.get("images")
        ):
            return "ok", aweme

        reason = self._filter_reason(payload, aweme)
        if reason:
            return "filtered", f"抖音内容不可访问: {reason}"
        return "retry", f"接口未返回内容详情 (status_code={payload.get('status_code')})"

    @staticmethod
    def _filter_reason(payload: dict, aweme) -> str:
        for holder in (aweme if isinstance(aweme, dict) else None, payload):
            if not isinstance(holder, dict):
                continue
            detail = holder.get("filter_detail")
            if isinstance(detail, dict):
                reason = (
                    detail.get("detail_msg")
                    or detail.get("filter_reason")
                    or detail.get("notice")
                )
                if reason:
                    return str(reason)
        return ""

    def _fetch_detail(self, aweme_id: str, referer: str, attempts: int = 5) -> Optional[dict]:
        last_error = "未知错误"
        for attempt in range(attempts):
            session = self._new_session()
            pages = self._warmup_plan(attempt, referer)
            self._warmup(session, pages)
            # 同一会话内最多试两次：拦截多为随机的，补一次预热往往就能通过。
            for inner in range(2):
                params = DETAIL_PARAM_SETS[(attempt + inner) % len(DETAIL_PARAM_SETS)]
                verdict, payload = self._request_detail(session, aweme_id, referer, params)
                if verdict == "ok":
                    return payload  # type: ignore[return-value]
                if verdict == "filtered":
                    raise ValueError(str(payload))
                last_error = str(payload)
                if inner == 0:
                    self._warmup(session, pages)
            if attempt < attempts - 1:
                time.sleep(0.3 * (attempt + 1))
        self.last_detail_error = last_error
        return None

    # ─── 结果构建 ──────────────────────────────────────────

    def _build_result(self, aweme: dict, aweme_id: str) -> ParseResult:
        author = ((aweme.get("author") or {}).get("nickname") or "").strip()
        article_info = aweme.get("article_info")

        if isinstance(article_info, dict):
            text = self._article_text(article_info)
            if not text:
                raise ValueError("抖音文章解析失败：接口未返回正文")
            title = (
                article_info.get("article_title")
                or aweme.get("desc")
                or f"抖音文章_{aweme_id}"
            )
            return ParseResult(
                source="douyin",
                source_id=aweme_id,
                title=self._clean_title(title),
                url=self._canonical_url(aweme_id, "article"),
                author=author,
                content_type="article",
                text_content=text,
            )

        title = self._clean_title(aweme.get("desc", "").strip()) or f"douyin_{aweme_id}"

        images = aweme.get("images")
        if isinstance(images, list) and images:
            image_urls = []
            for img in images:
                url_list = (img or {}).get("url_list") or []
                if url_list:
                    image_urls.append(url_list[0])
            return ParseResult(
                source="douyin",
                source_id=aweme_id,
                title=title,
                url=self._canonical_url(aweme_id, "note"),
                author=author,
                content_type="note",
                image_urls=image_urls,
            )

        video = aweme.get("video") or {}
        video_url = self._pick_play_url(video)
        if not video_url:
            raise ValueError("抖音视频解析失败：接口未返回可用播放地址")
        duration_ms = video.get("duration") or aweme.get("duration") or 0
        return ParseResult(
            source="douyin",
            source_id=aweme_id,
            title=title,
            url=self._canonical_url(aweme_id, "video"),
            video_url=video_url,
            author=author,
            duration_sec=int(duration_ms) // 1000,
            content_type="video",
        )

    @staticmethod
    def _pick_play_url(video: dict) -> str:
        for key in ("play_addr", "play_addr_h264", "play_addr_265", "download_addr"):
            block = video.get(key)
            url_list = (block or {}).get("url_list") or []
            for url in url_list:
                if url:
                    return url.replace("playwm", "play")
        return ""

    def _article_text(self, article_info: dict) -> str:
        raw = article_info.get("article_content")
        content = raw
        if isinstance(raw, str):
            try:
                content = json.loads(raw)
            except (ValueError, json.JSONDecodeError):
                content = {"markdown": raw}
        if not isinstance(content, dict):
            return ""
        # markdown 是完整正文；long_article_abstract 只有摘要，仅作兜底。
        text = (
            content.get("markdown")
            or content.get("content")
            or content.get("long_article_abstract")
            or ""
        )
        return self._normalise_article_text(text)

    # ─── 兜底路径 ──────────────────────────────────────────

    def _parse_legacy_share_page(self, aweme_id: str) -> Optional[ParseResult]:
        """旧版 _ROUTER_DATA 结构，仅作为额外兜底。"""
        try:
            resp = requests.get(
                f"https://www.iesdouyin.com/share/video/{aweme_id}",
                headers=HEADERS,
                timeout=10,
            )
        except requests.RequestException:
            return None
        match = re.search(
            r"window\._ROUTER_DATA\s*=\s*(.*?)</script>",
            getattr(resp, "text", "") or "",
            re.S,
        )
        if not match:
            return None
        try:
            loader = (json.loads(match.group(1).strip()) or {}).get("loaderData") or {}
        except (ValueError, json.JSONDecodeError, AttributeError):
            return None

        for key in ("video_(id)/page", "note_(id)/page"):
            block = loader.get(key)
            info = block.get("videoInfoRes") if isinstance(block, dict) else None
            items = info.get("item_list") if isinstance(info, dict) else None
            if items:
                return self._build_result(items[0], aweme_id)
        return None

    def _parse_article_fallback(self, article_id: str, page_url: str) -> ParseResult:
        """详情接口不可用时，尝试从服务端渲染的 HTML 中提取正文。"""
        try:
            import trafilatura
            downloaded = trafilatura.fetch_url(page_url)
            text, title, author = self._extract_article_html(downloaded or "", article_id)
        except Exception as exc:  # noqa: BLE001 - trafilatura 内部异常类型不稳定
            raise ValueError(f"抖音文章抓取失败: {exc}") from exc
        if not text.strip():
            raise ValueError(
                "抖音文章解析失败：详情接口被风控拦截且页面未返回正文，请稍后重试"
            )
        return ParseResult(
            source="douyin",
            source_id=article_id,
            title=self._clean_title(title),
            url=page_url,
            author=author.strip(),
            content_type="article",
            text_content=text.strip(),
        )

    def _extract_article_html(self, html: str, article_id: str):
        # 页面已渲染时正文在 articleBody 容器的 <p> 节点中；只读取该容器，
        # 避免把导航、评论和推荐视频一起入库。
        from html import unescape
        body = re.search(r"articleBody[^>]*>(.*?)(?:</body>|$)", html, re.S | re.I)
        fragment = body.group(1) if body else ""
        paragraphs = re.findall(r"<p[^>]*>(.*?)</p>", fragment, re.S | re.I)
        text = "\n\n".join(re.sub(r"<[^>]+>", "", unescape(p)).strip() for p in paragraphs)
        if not text.strip():
            import trafilatura
            text = trafilatura.extract(
                html, output_format="markdown", include_comments=False,
                include_tables=True, favor_recall=True,
            ) or ""
        # trafilatura 对未水合的抖音壳页面可能只提取到导航文字。正文至少应
        # 有一定长度，并且不能以整组站点导航开头。
        compact = re.sub(r"\s+", "", text)
        nav_markers = ("精选", "推荐", "AI抖音", "关注", "朋友", "我的", "直播")
        if not compact or sum(marker in text[:200] for marker in nav_markers) >= 4:
            text = ""
        title_match = re.search(r"<title[^>]*>(.*?)</title>", html, re.S | re.I)
        title = (
            unescape(re.sub(r"<[^>]+>", "", title_match.group(1))).strip()
            if title_match else f"抖音文章_{article_id}"
        )
        metadata = None
        try:
            import trafilatura
            metadata = trafilatura.extract_metadata(html)
        except Exception:  # noqa: BLE001
            pass
        author = (getattr(metadata, "author", "") if metadata else "") or ""
        return self._normalise_article_text(text), title, author

    # ─── 文本工具 ──────────────────────────────────────────

    @staticmethod
    def _clean_title(title: str) -> str:
        title = re.sub(r"\s+-\s+抖音$", "", title or "").strip()
        return re.sub(r'[\\/:*?"<>|]', '_', title)

    @staticmethod
    def _normalise_article_text(text: str) -> str:
        text = re.sub(r"<br\s*/?>", "\n", text or "", flags=re.I)
        text = re.sub(r"<[^>]+>", "", text)
        text = text.replace("\r\n", "\n")
        return re.sub(r"\n{3,}", "\n\n", text).strip()

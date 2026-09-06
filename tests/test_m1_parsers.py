"""M1 链接解析模块测试"""

import json
import pytest
from unittest.mock import patch, MagicMock


class _FakeSession:
    """模拟抖音匹配的会话：预热页返回壳 HTML，详情接口按序返回指定响应体。"""

    DETAIL = "https://www.douyin.com/aweme/v1/web/aweme/detail/"

    def __init__(self, detail_bodies):
        self.headers = {}
        self.cookies = MagicMock()
        self.cookies.get_dict.return_value = {}
        self._bodies = list(detail_bodies) or [b""]
        self.detail_calls = 0
        self.warmup_urls = []

    def get(self, url, **kwargs):
        response = MagicMock(status_code=200)
        if url.startswith(self.DETAIL):
            index = min(self.detail_calls, len(self._bodies) - 1)
            self.detail_calls += 1
            response.content = self._bodies[index]
            response.text = self._bodies[index].decode("utf-8", "replace")
            return response
        self.warmup_urls.append(url)
        response.content = b"<html></html>"
        response.text = "<html></html>"
        return response


def _detail_session(*payloads):
    """每个 payload 为 dict（正常 JSON）或 bytes（空体 / 非 JSON 等风控响应）。"""
    bodies = [
        item if isinstance(item, bytes) else json.dumps(item, ensure_ascii=False).encode("utf-8")
        for item in payloads
    ]
    return _FakeSession(bodies)


def test_extract_url():
    """测试 URL 提取"""
    from src.parsers.router import extract_url

    # 标准 URL
    assert extract_url("看看这个 https://www.bilibili.com/video/BV123 很棒") == "https://www.bilibili.com/video/BV123"
    # 抖音分享
    assert extract_url("5.88 04/22 Hyr:/ 复制打开抖音 https://v.douyin.com/abc123/") == "https://v.douyin.com/abc123/"
    # 无链接
    assert extract_url("没有链接") is None
    # 多个链接取第一个
    assert extract_url("https://a.com https://b.com") == "https://a.com"


def test_detect_source_type():
    """测试来源类型检测"""
    from src.parsers.router import detect_source_type

    assert detect_source_type("https://v.douyin.com/abc/") == "douyin"
    assert detect_source_type("https://www.iesdouyin.com/share/video/123") == "douyin"
    assert detect_source_type("https://www.bilibili.com/video/BV1xx") == "bilibili"
    assert detect_source_type("https://b23.tv/abc123") == "bilibili"
    assert detect_source_type("https://mp.weixin.qq.com/s/xxx") == "article"
    assert detect_source_type("https://zhuanlan.zhihu.com/p/123") == "article"


def test_parse_result_dataclass():
    """测试 ParseResult 数据结构"""
    from src.parsers.router import ParseResult

    r = ParseResult(source="douyin", source_id="123", title="test")
    assert r.source == "douyin"
    assert r.content_type == "video"  # 默认
    assert r.is_multi_part is False
    assert r.parts == []
    assert r.image_urls == []


@pytest.mark.asyncio
async def test_douyin_parser_video():
    """抖音视频：短链重定向 + 详情接口 aweme_detail。"""
    from src.parsers.douyin_parser import DouyinParser

    redirect = MagicMock()
    redirect.url = "https://www.douyin.com/video/7300000000000000000?xxx"
    redirect.text = ""
    session = _detail_session({
        "aweme_detail": {
            "desc": "测试视频标题",
            "author": {"nickname": "测试作者"},
            "video": {
                "play_addr": {"url_list": ["https://cdn.douyin.com/playwm/abc"]},
                "duration": 30000,
            },
        }
    })

    with patch('src.parsers.douyin_parser.requests.get', return_value=redirect), \
         patch('src.parsers.douyin_parser.requests.Session', return_value=session):
        result = await DouyinParser().parse("https://v.douyin.com/abc123/")

    assert result.source == "douyin"
    assert result.source_id == "7300000000000000000"
    assert result.title == "测试视频标题"
    assert result.content_type == "video"
    assert result.url == "https://www.douyin.com/video/7300000000000000000"
    assert "play" in result.video_url  # playwm -> play
    assert "playwm" not in result.video_url
    assert result.author == "测试作者"
    assert result.duration_sec == 30


@pytest.mark.asyncio
async def test_douyin_parser_note():
    """抖音图集：aweme_detail.images 应转为 note 类型。"""
    from src.parsers.douyin_parser import DouyinParser

    session = _detail_session({
        "aweme_detail": {
            "desc": "图集测试",
            "author": {"nickname": "作者A"},
            "images": [
                {"url_list": ["https://img1.com/a.jpg"]},
                {"url_list": ["https://img2.com/b.jpg"]},
            ],
        }
    })

    with patch('src.parsers.douyin_parser.requests.Session', return_value=session):
        result = await DouyinParser().parse(
            "https://www.douyin.com/note/7400000000000000000"
        )

    assert result.content_type == "note"
    assert len(result.image_urls) == 2
    assert result.title == "图集测试"


@pytest.mark.asyncio
async def test_douyin_parser_article_uses_article_path():
    """文章走 article_info 分支，且优先使用完整正文 markdown。"""
    from src.parsers.douyin_parser import DouyinParser

    session = _detail_session({
        'aweme_detail': {
            'desc': '备用标题',
            'author': {'nickname': '文章作者'},
            'article_info': {
                'article_title': '只会调用 DeepSeek API？下一轮竞争已经变了',
                'article_content': json.dumps({
                    'long_article_abstract': '只是摘要，不应优先使用',
                    'markdown': '第一段正文<br/>第二段正文',
                }, ensure_ascii=False),
            },
        },
    })
    with patch('trafilatura.fetch_url') as mock_fetch, \
         patch('src.parsers.douyin_parser.requests.Session', return_value=session):
        result = await DouyinParser().parse(
            'https://www.douyin.com/article/7674900639343709492'
        )

    mock_fetch.assert_not_called()
    assert session.detail_calls == 1
    assert result.source == 'douyin'
    assert result.source_id == '7674900639343709492'
    assert result.content_type == 'article'
    assert result.url == 'https://www.douyin.com/article/7674900639343709492'
    assert result.title == '只会调用 DeepSeek API？下一轮竞争已经变了'
    assert result.author == '文章作者'
    assert result.text_content == '第一段正文\n第二段正文'


@pytest.mark.asyncio
async def test_douyin_parser_retries_when_detail_is_risk_blocked():
    """风控返回空体/非 JSON 时应重试，而不是直接失败。"""
    from src.parsers.douyin_parser import DouyinParser

    session = _detail_session(
        b'',
        b'Blocked by ArgusSecurityPlugin',
        {'aweme_detail': {
            'desc': '重试成功的视频',
            'author': {'nickname': '作者B'},
            'video': {'play_addr': {'url_list': ['https://cdn.douyin.com/play/ok']}, 'duration': 12000},
        }},
    )
    with patch('src.parsers.douyin_parser.requests.Session', return_value=session), \
         patch('src.parsers.douyin_parser.time.sleep'):
        result = await DouyinParser().parse(
            'https://www.douyin.com/video/7300000000000000001'
        )

    assert session.detail_calls == 3
    assert result.title == '重试成功的视频'
    assert result.duration_sec == 12


@pytest.mark.asyncio
async def test_douyin_parser_reports_filtered_content_without_retry():
    """内容被作者/平台限制时直接报原因，不浪费重试。"""
    from src.parsers.douyin_parser import DouyinParser

    session = _detail_session({
        'aweme_detail': {'filter_detail': {'detail_msg': '作者设置了仅自己可见'}},
    })
    with patch('src.parsers.douyin_parser.requests.Session', return_value=session):
        with pytest.raises(ValueError, match='仅自己可见'):
            await DouyinParser().parse('https://www.douyin.com/video/7300000000000000002')

    assert session.detail_calls == 1


@pytest.mark.asyncio
async def test_douyin_parser_article_falls_back_when_detail_is_empty():
    """无动态签名时详情接口返回空体，仍可尝试提取已渲染 HTML。"""
    from src.parsers.douyin_parser import DouyinParser

    session = _detail_session(b'')
    rendered = """
        <html><head><title>测试文章 - 抖音</title></head><body>
        <div class="articleBody"><p>第一段正文</p><p>第二段正文</p></div>
        <div>推荐视频不应入库</div></body></html>
    """
    with patch('src.parsers.douyin_parser.requests.Session', return_value=session), \
         patch('src.parsers.douyin_parser.time.sleep'), \
         patch('trafilatura.fetch_url', return_value=rendered), \
         patch('trafilatura.extract_metadata', return_value=None):
        result = await DouyinParser().parse(
            'https://www.douyin.com/article/7674900639343709492'
        )

    assert result.title == '测试文章'
    assert result.text_content == '第一段正文\n\n第二段正文'
    assert '推荐视频' not in result.text_content


@pytest.mark.asyncio
async def test_bilibili_parser():
    """测试 B 站解析（mock yt-dlp）"""
    from src.parsers.bilibili_parser import BilibiliParser

    mock_info = {
        'id': 'BV1test',
        'title': 'B站测试视频',
        'webpage_url': 'https://www.bilibili.com/video/BV1test',
        'url': 'https://cdn.bilibili.com/video.mp4',
        'uploader': 'UP主',
        'duration': 300,
    }

    with patch('yt_dlp.YoutubeDL') as mock_ydl_class:
        mock_ydl = MagicMock()
        mock_ydl.__enter__ = MagicMock(return_value=mock_ydl)
        mock_ydl.__exit__ = MagicMock(return_value=False)
        mock_ydl.extract_info.return_value = mock_info
        mock_ydl_class.return_value = mock_ydl

        parser = BilibiliParser()
        result = await parser.parse("https://www.bilibili.com/video/BV1test")

    assert result.source == "bilibili"
    assert result.title == "B站测试视频"
    assert result.author == "UP主"
    assert result.duration_sec == 300
    assert result.is_multi_part is False


@pytest.mark.asyncio
async def test_bilibili_parser_multi_part():
    """测试 B 站多P解析"""
    from src.parsers.bilibili_parser import BilibiliParser

    mock_info = {
        'id': 'BV1multi',
        'title': '系列教程',
        'webpage_url': 'https://www.bilibili.com/video/BV1multi',
        'uploader': 'UP主2',
        'entries': [
            {'title': 'P1 介绍', 'url': 'url1', 'duration': 120, 'id': 'p1'},
            {'title': 'P2 进阶', 'url': 'url2', 'duration': 180, 'id': 'p2'},
        ],
    }

    with patch('yt_dlp.YoutubeDL') as mock_ydl_class:
        mock_ydl = MagicMock()
        mock_ydl.__enter__ = MagicMock(return_value=mock_ydl)
        mock_ydl.__exit__ = MagicMock(return_value=False)
        mock_ydl.extract_info.return_value = mock_info
        mock_ydl_class.return_value = mock_ydl

        parser = BilibiliParser()
        result = await parser.parse("https://www.bilibili.com/video/BV1multi")

    assert result.is_multi_part is True
    assert len(result.parts) == 2
    assert result.parts[0]['title'] == 'P1 介绍'


@pytest.mark.asyncio
async def test_article_parser():
    """测试文章解析（mock trafilatura）"""
    from src.parsers.article_parser import ArticleParser

    mock_metadata = MagicMock()
    mock_metadata.title = "测试文章标题"
    mock_metadata.author = "文章作者"

    with patch('trafilatura.fetch_url', return_value="<html><body><p>Hello World</p></body></html>"):
        with patch('trafilatura.extract', return_value="# Hello\n\nWorld content here"):
            with patch('trafilatura.extract_metadata', return_value=mock_metadata):
                parser = ArticleParser()
                result = await parser.parse("https://mp.weixin.qq.com/s/xxx")

    assert result.source == "article"
    assert result.title == "测试文章标题"
    assert result.content_type == "article"
    assert "Hello" in result.text_content


@pytest.mark.asyncio
async def test_parse_url_routing():
    """测试路由自动分发"""
    from src.parsers.router import parse_url

    # 无有效链接
    with pytest.raises(ValueError, match="未找到有效的链接"):
        await parse_url("没有链接的文本")

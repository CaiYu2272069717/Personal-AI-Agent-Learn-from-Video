"""媒体下载模块：视频下载 + B站音频直下

支持进度回调和重试。
"""

import asyncio
import shutil
from pathlib import Path
from typing import Callable, Optional

import requests

from ..config import WORKDIR

HEADERS = {
    'User-Agent': (
        'Mozilla/5.0 (iPhone; CPU iPhone OS 17_2 like Mac OS X) '
        'AppleWebKit/605.1.15 (KHTML, like Gecko) '
        'EdgiOS/121.0.2277.107 Version/17.0 Mobile/15E148 Safari/604.1'
    ),
    'Referer': 'https://www.douyin.com/',
}


async def download_video(
    url: str,
    output_dir: Path,
    filename: str = "video.mp4",
    progress_callback: Optional[Callable[[int, int], None]] = None,
    max_retries: int = 3,
) -> Path:
    """下载视频文件

    Args:
        url: 视频直链
        output_dir: 输出目录
        filename: 文件名
        progress_callback: 进度回调 (downloaded_bytes, total_bytes)
        max_retries: 最大重试次数

    Returns:
        下载文件路径
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    filepath = output_dir / filename

    for attempt in range(max_retries):
        try:
            result = await asyncio.to_thread(
                _download_sync, url, filepath, progress_callback
            )
            return result
        except Exception as e:
            if attempt == max_retries - 1:
                raise RuntimeError(f"下载失败（重试 {max_retries} 次）: {e}")
            await asyncio.sleep(1 * (attempt + 1))

    return filepath  # unreachable


def _download_sync(
    url: str,
    filepath: Path,
    progress_callback: Optional[Callable] = None,
) -> Path:
    """同步下载实现"""
    response = requests.get(url, headers=HEADERS, stream=True, timeout=60)
    response.raise_for_status()

    total = int(response.headers.get('content-length', 0))
    downloaded = 0

    with open(filepath, 'wb') as f:
        for chunk in response.iter_content(chunk_size=8192):
            if chunk:
                f.write(chunk)
                downloaded += len(chunk)
                if progress_callback:
                    progress_callback(downloaded, total)

    return filepath


async def download_audio_only(
    url: str,
    output_dir: Path,
    filename: str = "audio.mp3",
    compress_16k: bool = True,
) -> Path:
    """B站等平台纯音频直下（通过 yt-dlp），默认一步输出 16kHz 单声道 MP3。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    filepath = output_dir / filename

    def _do():
        import yt_dlp
        ydl_opts = {
            'format': 'bestaudio/best',
            'outtmpl': str(filepath.with_suffix('.%(ext)s')),
            'postprocessors': [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'mp3',
                'preferredquality': '64' if compress_16k else '192',
            }],
            'quiet': True,
            'no_warnings': True,
        }
        if compress_16k:
            ydl_opts['postprocessor_args'] = {
                'ffmpeg': ['-ar', '16000', '-ac', '1'],
            }
        with yt_dlp.YoutubeDL(ydl_opts) as ydl:
            ydl.download([url])
        actual = filepath.with_suffix('.mp3')
        if actual.exists():
            return actual
        for f in output_dir.glob(f"{filepath.stem}*"):
            if f.is_file():
                return f
        for f in output_dir.glob("audio*"):
            if f.is_file():
                return f
        raise FileNotFoundError(f"音频下载后未找到文件: {output_dir}")

    return await asyncio.to_thread(_do)


async def download_audio_stream(
    url: str,
    output_path: Path,
    headers: Optional[dict] = None,
    timeout: int = 300,
) -> Path:
    """直接用 FFmpeg 从远程视频流抽取 16kHz 单声道 MP3，避免落盘完整视频文件。"""
    from .audio import _run_ffmpeg

    output_path.parent.mkdir(parents=True, exist_ok=True)
    req_headers = dict(HEADERS)
    if headers:
        req_headers.update(headers)
    header_blob = "".join(f"{k}: {v}\r\n" for k, v in req_headers.items())

    args = [
        "-headers", header_blob,
        "-i", url,
        "-vn",
        "-ar", "16000",
        "-ac", "1",
        "-acodec", "libmp3lame",
        "-q:a", "5",
        str(output_path),
    ]
    await asyncio.to_thread(_run_ffmpeg, args, timeout)
    if not output_path.exists() or output_path.stat().st_size == 0:
        raise RuntimeError("流式抽音频产出为空文件")
    return output_path


async def download_images(
    urls: list,
    output_dir: Path,
    headers: Optional[dict] = None,
    max_images: int = 20,
    concurrency: int = 3,
) -> list:
    """并发下载图集图片到本地目录（用于抖音图文 OCR，规避防盗链）。"""
    output_dir.mkdir(parents=True, exist_ok=True)
    req_headers = dict(HEADERS)
    if headers:
        req_headers.update(headers)

    selected = [u for u in (urls or []) if u][:max_images]
    sem = asyncio.Semaphore(max(1, concurrency))

    async def _fetch_one(idx: int, img_url: str) -> Optional[Path]:
        async with sem:
            def _dl() -> Optional[Path]:
                try:
                    resp = requests.get(img_url, headers=req_headers, timeout=30)
                    resp.raise_for_status()
                    ctype = (resp.headers.get("content-type") or "").lower()
                    ext = ".png" if "png" in ctype else ".webp" if "webp" in ctype else ".jpg"
                    target = output_dir / f"image_{idx:02d}{ext}"
                    target.write_bytes(resp.content)
                    return target
                except Exception:
                    return None
            return await asyncio.to_thread(_dl)

    results = await asyncio.gather(*(_fetch_one(i + 1, u) for i, u in enumerate(selected)))
    return [p for p in results if p is not None]

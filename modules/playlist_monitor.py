#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
YouTube 监控模块
支持监控 YouTube 播放列表与频道，支持视频名称正则过滤、检测周期（默认30分钟）、
最大并发任务数控制，利用 YouTube Data API v3 轮询并自动创建投稿任务。
"""

import os
import re
import json
import sqlite3
import logging
import threading
from datetime import datetime
from typing import Optional, Dict, List, Any, Tuple
from urllib.parse import urlsplit, parse_qs, unquote
import requests
from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from modules.task_manager import (
    add_task,
    get_db_connection,
    DB_PATH,
    LONG_VIDEO_SKIP_MARKER,
    MEMBERS_ONLY_SKIP_MARKER,
)
from modules.config_manager import load_config
from modules.youtube_monitor import youtube_monitor

DEFAULT_MAX_DURATION_MINUTES = 90

_ISO8601_DURATION_RE = re.compile(
    r'^P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?$',
    re.IGNORECASE,
)
_YOUTUBE_VIDEO_THUMB_RE = re.compile(r'/vi(?:_webp)?/([A-Za-z0-9_-]{11})/')
_YOUTUBE_INNERTUBE_BROWSE_URL = 'https://www.youtube.com/youtubei/v1/browse?prettyPrint=false&fields=header,microformat'
_YOUTUBE_WEB_USER_AGENT = (
    'Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) '
    'AppleWebKit/537.36 (KHTML, like Gecko) Chrome/128.0.0.0 Safari/537.36'
)


def _normalize_thumbnail_url(url: Any) -> str:
    clean = str(url or '').strip()
    if clean.startswith('//'):
        return 'https:' + clean
    return clean


def _is_placeholder_thumbnail_url(url: Any) -> bool:
    clean = _normalize_thumbnail_url(url).lower()
    if not clean:
        return True
    return '/img/no_thumbnail.' in clean or clean.endswith('/no_thumbnail.jpg') or clean.endswith('/no_thumbnail.png')


def _extract_video_id_from_thumbnail_url(url: Any) -> Optional[str]:
    clean = _normalize_thumbnail_url(url)
    if not clean:
        return None
    match = _YOUTUBE_VIDEO_THUMB_RE.search(clean)
    return match.group(1) if match else None


def _select_best_api_thumbnail(thumbnails: Any) -> str:
    """从 YouTube Data API v3 的 snippet.thumbnails 字典中选择清晰度最高的有效封面。"""
    if not isinstance(thumbnails, dict):
        return ''
    for key in ('maxres', 'standard', 'high', 'medium', 'default'):
        item = thumbnails.get(key)
        if isinstance(item, dict):
            candidate = _normalize_thumbnail_url(item.get('url'))
            if candidate and not _is_placeholder_thumbnail_url(candidate):
                return candidate
    return ''


def _pick_highest_res_thumbnail(candidates: Any) -> Tuple[str, int]:
    """从 [{url, width, height}, ...] 列表中选出面积最大的有效封面及像素面积。"""
    if not isinstance(candidates, list):
        return '', -1
    best_url = ''
    best_area = -1
    for item in candidates:
        if not isinstance(item, dict):
            continue
        url = _normalize_thumbnail_url(item.get('url'))
        if not url or not url.startswith(('http://', 'https://')) or _is_placeholder_thumbnail_url(url):
            continue
        try:
            width = int(item.get('width') or 0)
            height = int(item.get('height') or 0)
        except (TypeError, ValueError):
            width, height = 0, 0
        area = width * height
        if area >= best_area:
            best_area = area
            best_url = url
    return best_url, best_area


def _extract_web_playlist_thumbnail_from_browse(browse_data: Any) -> str:
    """从 YouTube InnerTube browse 响应中提取播放列表在网页端实际展示的最高清封面。"""
    if not isinstance(browse_data, dict):
        return ''

    header = browse_data.get('header') or {}
    page_header_vm = (
        (header.get('pageHeaderRenderer') or {})
        .get('content', {})
        .get('pageHeaderViewModel', {})
    )

    # 1. 新版 YouTube 播放列表头图（支持自定义封面 / 播客封面 / 手动指定封面）
    hero_sources = (
        (page_header_vm.get('heroImage') or {})
        .get('contentPreviewImageViewModel', {})
        .get('image', {})
        .get('sources', [])
    )
    hero_url, hero_area = _pick_highest_res_thumbnail(hero_sources)

    # 2. 旧版播放列表头图结构兜底
    if not hero_url:
        legacy_thumbs = (
            (header.get('playlistHeaderRenderer') or {})
            .get('playlistHeaderBanner', {})
            .get('heroPlaylistThumbnailRenderer', {})
            .get('thumbnail', {})
            .get('thumbnails', [])
        )
        hero_url, hero_area = _pick_highest_res_thumbnail(legacy_thumbs)

    # 3. 通用 microformat 缩略图（部分普通列表在 microformat 中有更高分辨率）
    micro_thumbs = (
        (browse_data.get('microformat') or {})
        .get('microformatDataRenderer', {})
        .get('thumbnail', {})
        .get('thumbnails', [])
    )
    micro_url, micro_area = _pick_highest_res_thumbnail(micro_thumbs)

    if hero_url and micro_url:
        return micro_url if micro_area > hero_area else hero_url
    if hero_url:
        return hero_url
    if micro_url:
        return micro_url

    # 4. 背景图兜底
    bg_sources = (
        (page_header_vm.get('background') or {})
        .get('cinematicContainerViewModel', {})
        .get('backgroundImageConfig', {})
        .get('image', {})
        .get('sources', [])
    )
    bg_url, _ = _pick_highest_res_thumbnail(bg_sources)
    return bg_url


def parse_iso8601_duration(duration_str: Any) -> int:
    """解析 YouTube Data API v3 返回的 ISO 8601 时长字符串（如 PT1H30M5S、P1DT2H）为总秒数。"""
    if not duration_str:
        return 0
    text = str(duration_str).strip()
    if not text or text.upper() in ('P', 'PT'):
        return 0
    match = _ISO8601_DURATION_RE.match(text)
    if not match:
        return 0
    days = int(match.group('days') or 0)
    hours = int(match.group('hours') or 0)
    minutes = int(match.group('minutes') or 0)
    seconds = int(match.group('seconds') or 0)
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def _normalize_max_duration_minutes(value: Any, default: int = DEFAULT_MAX_DURATION_MINUTES) -> int:
    """校验并规范化长视频跳过上限（分钟）：0 表示不限制，正整数表示上限分钟数。"""
    if value is None or (isinstance(value, str) and not value.strip()):
        return default
    if isinstance(value, bool):
        raise ValueError("长视频跳过上限必须为非负整数（分钟）")
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise ValueError("长视频跳过上限必须为非负整数（分钟）")
    if parsed < 0:
        raise ValueError("长视频跳过上限不能小于 0（0 表示不限制）")
    return parsed

logger = logging.getLogger('Y2A-Auto.PlaylistMonitor')
logger.setLevel(logging.INFO)
if not logger.handlers:
    console_handler = logging.StreamHandler()
    console_handler.setFormatter(logging.Formatter('%(asctime)s - YouTube监控 - %(levelname)s - %(message)s'))
    logger.addHandler(console_handler)


def _normalize_playlist_tags(tags_input: Any) -> List[str]:
    """
    标准化播放列表标签列表：
    - 支持 List[str]、JSON 字符串、逗号或分号分隔字符串
    - 去除空标签与前后空白
    - 单标签长度限制在 20 个字符以内
    - 去重并保持原始顺序
    - 最多保留 10 个标签
    """
    if not tags_input:
        return []

    raw_list = []
    if isinstance(tags_input, list):
        raw_list = tags_input
    elif isinstance(tags_input, str):
        s = tags_input.strip()
        if not s:
            return []
        try:
            parsed = json.loads(s)
            if isinstance(parsed, list):
                raw_list = parsed
            else:
                raw_list = [parsed]
        except Exception:
            raw_list = re.split(r'[,，;；\n]+', s)
    else:
        return []

    seen = set()
    cleaned = []
    for item in raw_list:
        tag = str(item or '').strip()
        if not tag:
            continue
        if len(tag) > 20:
            tag = tag[:20]
        tag_key = tag.lower()
        if tag_key in seen:
            continue
        seen.add(tag_key)
        cleaned.append(tag)
        if len(cleaned) >= 10:
            break

    return cleaned


def extract_playlist_id(url_or_id: str) -> Optional[str]:
    """
    从用户输入的字符串中提取 YouTube Playlist ID。
    支持完整 URL（如 https://www.youtube.com/playlist?list=PL...）或纯 ID。
    """
    if not url_or_id:
        return None
    val = str(url_or_id).strip()
    match = re.search(r'[?&]list=([a-zA-Z0-9_-]+)', val)
    if match:
        return match.group(1)

    # 匹配纯 ID (通常为 PL/UU/LL/FL 开头或包含英文字母数字下划线)
    if re.match(r'^[a-zA-Z0-9_-]{8,64}$', val):
        return val
    return None


def parse_youtube_source(url_or_id: str) -> Optional[Dict[str, str]]:
    """
    解析用户输入的 YouTube 监控目标，同时支持播放列表与频道：
    - 播放列表链接 / 含 list= 参数链接 / 纯 Playlist ID（PL... / UU... 等）
    - 频道链接（/channel/UC...、/@handle、/user/xxx、/c/xxx，支持附带 /videos、/shorts 等子路径）
    - 纯 @handle（如 @MrBeast）或纯 UC 频道 ID（UC 开头 24 位）
    """
    if not url_or_id:
        return None
    val = str(url_or_id).strip()
    if not val:
        return None

    # 1. 优先识别显式 list= 参数（播放列表链接或带 list 参数的视频链接）
    list_match = re.search(r'[?&]list=([a-zA-Z0-9_-]+)', val)
    if list_match:
        pid = list_match.group(1)
        return {
            'source_type': 'playlist',
            'playlist_id': pid,
            'source_input': pid,
        }

    # 2. 解析 URL 形式（支持省略协议的 youtube.com/... 链接）
    url_candidate = val
    if not re.match(r'^https?://', url_candidate, re.IGNORECASE) and (
        'youtube.com/' in url_candidate.lower() or 'youtu.be/' in url_candidate.lower()
    ):
        url_candidate = 'https://' + url_candidate.lstrip('/')

    if re.match(r'^https?://', url_candidate, re.IGNORECASE):
        try:
            parsed = urlsplit(url_candidate)
            host = (parsed.netloc or '').lower()
            if host.startswith('www.'):
                host = host[4:]
            if host in ('youtube.com', 'm.youtube.com', 'music.youtube.com', 'youtu.be'):
                qs = parse_qs(parsed.query)
                if qs.get('list') and qs['list'][0]:
                    pid = qs['list'][0].strip()
                    if re.match(r'^[a-zA-Z0-9_-]+$', pid):
                        return {
                            'source_type': 'playlist',
                            'playlist_id': pid,
                            'source_input': pid,
                        }

                path = unquote(parsed.path or '').strip('/')
                if path:
                    parts = [p for p in path.split('/') if p]
                    if parts:
                        first = parts[0]
                        if first.startswith('@') and len(first) >= 2:
                            return {
                                'source_type': 'channel',
                                'handle': first,
                                'source_input': first,
                            }
                        if first.lower() == 'channel' and len(parts) >= 2:
                            ch_id = parts[1]
                            if re.match(r'^UC[a-zA-Z0-9_-]{20,30}$', ch_id):
                                return {
                                    'source_type': 'channel',
                                    'channel_id': ch_id,
                                    'source_input': ch_id,
                                }
                        if first.lower() == 'user' and len(parts) >= 2:
                            username = parts[1]
                            return {
                                'source_type': 'channel',
                                'username': username,
                                'source_input': f'user/{username}',
                            }
                        if first.lower() == 'c' and len(parts) >= 2:
                            custom_name = parts[1]
                            return {
                                'source_type': 'channel',
                                'custom_name': custom_name,
                                'source_input': f'c/{custom_name}',
                            }
        except Exception:
            return None
        return None

    # 3. 纯 @handle 输入
    if re.match(r'^@[^\s/?#]{2,100}$', val):
        return {
            'source_type': 'channel',
            'handle': val,
            'source_input': val,
        }

    # 4. 纯 YouTube 频道 ID（标准格式为 UC 开头共 24 位）
    if re.match(r'^UC[a-zA-Z0-9_-]{22}$', val):
        return {
            'source_type': 'channel',
            'channel_id': val,
            'source_input': val,
        }

    # 5. 纯 Playlist ID
    if re.match(r'^[a-zA-Z0-9_-]{8,64}$', val):
        return {
            'source_type': 'playlist',
            'playlist_id': val,
            'source_input': val,
        }

    return None


def match_video_name_filter(
    video_title: str,
    name_filter_pattern: Optional[str],
    case_sensitive: bool = False,
) -> bool:
    """
    判断视频名称（标题）是否匹配配置的正则表达式过滤条件。
    - 若未配置正则（空字符串或 None），返回 True（不过滤，全部匹配）。
    - 默认忽略大小写（re.IGNORECASE），当 case_sensitive=True 时区分大小写。
    """
    clean_pattern = str(name_filter_pattern or '').strip()
    if not clean_pattern:
        return True
    flags = 0 if case_sensitive else re.IGNORECASE
    return bool(re.search(clean_pattern, video_title or '', flags))


class PlaylistMonitorManager:
    """Playlist 监控管理器"""

    def __init__(self):
        self.scheduler = BackgroundScheduler(daemon=True)
        self._scheduler_running = False
        self._check_lock = threading.Lock()
        self._active_check_monitors = set()
        self._init_db()

    def _init_db(self):
        """初始化播放列表监控相关表"""
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            # 监控配置表（不再对 playlist_id 加 UNIQUE，允许同一播放列表/频道配置多条不同正则过滤规则）
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS playlist_monitors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    playlist_id TEXT NOT NULL,
                    source_type TEXT DEFAULT 'playlist',
                    source_input TEXT,
                    channel_id TEXT,
                    title TEXT,
                    description TEXT,
                    channel_title TEXT,
                    thumbnail_url TEXT,
                    check_interval_minutes INTEGER DEFAULT 30,
                    max_concurrency INTEGER DEFAULT 1,
                    upload_target TEXT DEFAULT 'bilibili',
                    auto_upload BOOLEAN DEFAULT 1,
                    custom_description TEXT,
                    bilibili_season_id INTEGER,
                    bilibili_section_id INTEGER,
                    bilibili_season_title TEXT,
                    task_interval_minutes INTEGER DEFAULT 15,
                    max_import_per_check INTEGER DEFAULT 10,
                    import_order TEXT DEFAULT 'asc',
                    max_duration_minutes INTEGER DEFAULT 90,
                    last_task_completed_at TIMESTAMP,
                    title_pattern TEXT,
                    title_template TEXT,
                    name_filter_pattern TEXT,
                    name_filter_case_sensitive BOOLEAN DEFAULT 0,
                    translate_title BOOLEAN DEFAULT 0,
                    custom_tags TEXT,
                    enabled BOOLEAN DEFAULT 1,
                    last_checked_at TIMESTAMP,
                    last_check_status TEXT,
                    last_check_message TEXT,
                    total_videos_found INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            # 监控历史表（去重防重复入库）
            cursor.execute('''
                CREATE TABLE IF NOT EXISTS playlist_monitor_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    monitor_id INTEGER NOT NULL,
                    video_id TEXT NOT NULL,
                    video_title TEXT,
                    published_at TEXT,
                    task_id TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    UNIQUE(monitor_id, video_id),
                    FOREIGN KEY(monitor_id) REFERENCES playlist_monitors(id) ON DELETE CASCADE
                )
            ''')
            cursor.execute('CREATE INDEX IF NOT EXISTS idx_pmh_monitor_video ON playlist_monitor_history(monitor_id, video_id)')

            # 表结构平滑升级检查
            cursor.execute("PRAGMA table_info(playlist_monitors)")
            existing_columns = {row[1] for row in cursor.fetchall()}
            if 'auto_upload' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN auto_upload BOOLEAN DEFAULT 1")
                logger.info("数据库升级：playlist_monitors 添加 auto_upload 字段")
            if 'custom_description' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN custom_description TEXT")
                logger.info("数据库升级：playlist_monitors 添加 custom_description 字段")
            if 'custom_tags' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN custom_tags TEXT")
                logger.info("数据库升级：playlist_monitors 添加 custom_tags 字段")
            if 'bilibili_season_id' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN bilibili_season_id INTEGER")
                logger.info("数据库升级：playlist_monitors 添加 bilibili_season_id 字段")
            if 'bilibili_section_id' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN bilibili_section_id INTEGER")
                logger.info("数据库升级：playlist_monitors 添加 bilibili_section_id 字段")
            if 'bilibili_season_title' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN bilibili_season_title TEXT")
                logger.info("数据库升级：playlist_monitors 添加 bilibili_season_title 字段")
            if 'task_interval_minutes' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN task_interval_minutes INTEGER DEFAULT 15")
                logger.info("数据库升级：playlist_monitors 添加 task_interval_minutes 字段")
            if 'max_import_per_check' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN max_import_per_check INTEGER DEFAULT 10")
                logger.info("数据库升级：playlist_monitors 添加 max_import_per_check 字段")
            if 'import_order' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN import_order TEXT DEFAULT 'asc'")
                logger.info("数据库升级：playlist_monitors 添加 import_order 字段")
            if 'last_task_completed_at' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN last_task_completed_at TIMESTAMP")
                logger.info("数据库升级：playlist_monitors 添加 last_task_completed_at 字段")
            if 'title_pattern' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN title_pattern TEXT")
                logger.info("数据库升级：playlist_monitors 添加 title_pattern 字段")
            if 'title_template' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN title_template TEXT")
                logger.info("数据库升级：playlist_monitors 添加 title_template 字段")
            if 'translate_title' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN translate_title BOOLEAN DEFAULT 0")
                logger.info("数据库升级：playlist_monitors 添加 translate_title 字段")
            if 'source_type' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN source_type TEXT DEFAULT 'playlist'")
                logger.info("数据库升级：playlist_monitors 添加 source_type 字段")
            if 'source_input' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN source_input TEXT")
                logger.info("数据库升级：playlist_monitors 添加 source_input 字段")
            if 'channel_id' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN channel_id TEXT")
                logger.info("数据库升级：playlist_monitors 添加 channel_id 字段")
            if 'name_filter_pattern' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN name_filter_pattern TEXT")
                logger.info("数据库升级：playlist_monitors 添加 name_filter_pattern 字段")
            if 'name_filter_case_sensitive' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN name_filter_case_sensitive BOOLEAN DEFAULT 0")
                logger.info("数据库升级：playlist_monitors 添加 name_filter_case_sensitive 字段")
            if 'max_duration_minutes' not in existing_columns:
                cursor.execute("ALTER TABLE playlist_monitors ADD COLUMN max_duration_minutes INTEGER DEFAULT 90")
                logger.info("数据库升级：playlist_monitors 添加 max_duration_minutes 字段")

            cursor.execute("UPDATE playlist_monitors SET source_type = 'playlist' WHERE source_type IS NULL OR source_type = ''")
            cursor.execute("UPDATE playlist_monitors SET source_input = playlist_id WHERE source_input IS NULL OR source_input = ''")
            cursor.execute("UPDATE playlist_monitors SET name_filter_case_sensitive = 0 WHERE name_filter_case_sensitive IS NULL")
            cursor.execute("UPDATE playlist_monitors SET max_duration_minutes = 90 WHERE max_duration_minutes IS NULL")
            cursor.execute("UPDATE playlist_monitors SET upload_target = 'bilibili' WHERE upload_target = 'acfun' OR upload_target IS NULL")

            # 检测并迁移历史表中 playlist_id 的 UNIQUE 约束，以允许同一源配置多条不同正则过滤的监控
            self._migrate_remove_playlist_id_unique_constraint(conn)

            cursor.execute('CREATE INDEX IF NOT EXISTS idx_pm_playlist_id ON playlist_monitors(playlist_id)')

            conn.commit()
            logger.info("YouTube 监控表结构初始化完成")
        except Exception as e:
            logger.error(f"初始化 YouTube 监控数据表失败: {str(e)}")
        finally:
            conn.close()

    def _migrate_remove_playlist_id_unique_constraint(self, conn):
        """若旧版 playlist_monitors 表仍对 playlist_id 存在 UNIQUE 约束，则平滑重建表以解除唯一约束"""
        cursor = conn.cursor()
        cursor.execute("PRAGMA index_list(playlist_monitors)")
        indexes = cursor.fetchall()
        has_unique_playlist_id = False
        for idx in indexes:
            idx_name = idx[1]
            is_unique = idx[2]
            if not is_unique:
                continue
            cursor.execute(f"PRAGMA index_info('{idx_name}')")
            cols = [row[2] for row in cursor.fetchall()]
            if cols == ['playlist_id']:
                has_unique_playlist_id = True
                break

        if not has_unique_playlist_id:
            return

        logger.info("数据库升级：正在解除 playlist_monitors.playlist_id 的 UNIQUE 约束以支持同一源配置多条监控规则...")
        cursor.execute("PRAGMA foreign_keys")
        fk_row = cursor.fetchone()
        prev_fk = int(fk_row[0]) if fk_row else 0

        cursor.execute("PRAGMA table_info(playlist_monitors)")
        current_cols = [row[1] for row in cursor.fetchall()]

        # 先提交前面的 DDL，避免在事务内切换 foreign_keys 失效
        conn.commit()
        cursor.execute("PRAGMA foreign_keys = OFF")
        try:
            cursor.execute("DROP TABLE IF EXISTS playlist_monitors_migrated")
            cursor.execute('''
                CREATE TABLE playlist_monitors_migrated (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    playlist_id TEXT NOT NULL,
                    source_type TEXT DEFAULT 'playlist',
                    source_input TEXT,
                    channel_id TEXT,
                    title TEXT,
                    description TEXT,
                    channel_title TEXT,
                    thumbnail_url TEXT,
                    check_interval_minutes INTEGER DEFAULT 30,
                    max_concurrency INTEGER DEFAULT 1,
                    upload_target TEXT DEFAULT 'bilibili',
                    auto_upload BOOLEAN DEFAULT 1,
                    custom_description TEXT,
                    bilibili_season_id INTEGER,
                    bilibili_section_id INTEGER,
                    bilibili_season_title TEXT,
                    task_interval_minutes INTEGER DEFAULT 15,
                    max_import_per_check INTEGER DEFAULT 10,
                    import_order TEXT DEFAULT 'asc',
                    max_duration_minutes INTEGER DEFAULT 90,
                    last_task_completed_at TIMESTAMP,
                    title_pattern TEXT,
                    title_template TEXT,
                    name_filter_pattern TEXT,
                    name_filter_case_sensitive BOOLEAN DEFAULT 0,
                    translate_title BOOLEAN DEFAULT 0,
                    custom_tags TEXT,
                    enabled BOOLEAN DEFAULT 1,
                    last_checked_at TIMESTAMP,
                    last_check_status TEXT,
                    last_check_message TEXT,
                    total_videos_found INTEGER DEFAULT 0,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            cursor.execute("PRAGMA table_info(playlist_monitors_migrated)")
            target_cols = {row[1] for row in cursor.fetchall()}
            common_cols = [c for c in current_cols if c in target_cols]
            col_list = ', '.join(common_cols)
            cursor.execute(
                f"INSERT INTO playlist_monitors_migrated ({col_list}) SELECT {col_list} FROM playlist_monitors"
            )
            cursor.execute("DROP TABLE playlist_monitors")
            cursor.execute("ALTER TABLE playlist_monitors_migrated RENAME TO playlist_monitors")
            conn.commit()
            logger.info("数据库升级完成：已解除 playlist_monitors.playlist_id 唯一约束")
        except Exception:
            conn.rollback()
            raise
        finally:
            cursor.execute(f"PRAGMA foreign_keys = {'ON' if prev_fk else 'OFF'}")

    def _get_youtube_client(self):
        """获取已初始化的 YouTube API Client（优先获取当前线程专属客户端，避免并发竞争）"""
        if hasattr(youtube_monitor, 'get_thread_client'):
            client = youtube_monitor.get_thread_client()
            if client:
                return client
        if youtube_monitor.youtube:
            return youtube_monitor.youtube
        cfg = load_config()
        ok, _ = youtube_monitor.reload_api_client(cfg)
        if ok:
            if hasattr(youtube_monitor, 'get_thread_client'):
                client = youtube_monitor.get_thread_client()
                if client:
                    return client
            if youtube_monitor.youtube:
                return youtube_monitor.youtube
        return None

    def _resolve_youtube_http_proxy(self) -> Optional[str]:
        """解析访问 YouTube HTTP 接口可用的代理地址。"""
        cfg = load_config()
        proxy_url = None
        try:
            if hasattr(youtube_monitor, '_resolve_api_proxy_url'):
                proxy_url = youtube_monitor._resolve_api_proxy_url(cfg)
        except Exception:
            proxy_url = None

        if not proxy_url:
            try:
                from modules.youtube_handler import build_proxy_url
                proxy_url = build_proxy_url(cfg)
            except Exception:
                proxy_url = None

        return proxy_url

    def _fetch_web_playlist_thumbnail(self, playlist_id: str, timeout: float = 8.0) -> str:
        """
        通过 YouTube InnerTube 轻量 browse 接口获取播放列表在网页端实际展示的封面。
        用于弥补 YouTube Data API v3 playlists.list 不返回自定义封面/播客封面及封面滞后的问题。
        请求失败或超时时静默返回空字符串，不影响主流程。
        """
        clean_pid = str(playlist_id or '').strip()
        if not clean_pid or clean_pid.startswith('UU'):
            return ''

        proxy_url = self._resolve_youtube_http_proxy()
        proxies = {'http': proxy_url, 'https': proxy_url} if proxy_url else None
        headers = {
            'User-Agent': _YOUTUBE_WEB_USER_AGENT,
            'Accept-Language': 'en-US,en;q=0.9',
            'Content-Type': 'application/json',
        }
        payload = {
            'context': {
                'client': {
                    'clientName': 'WEB',
                    'clientVersion': '2.20250101.00.00',
                    'hl': 'en',
                    'gl': 'US',
                }
            },
            'browseId': f'VL{clean_pid}',
        }

        resp = None
        try:
            resp = requests.post(
                _YOUTUBE_INNERTUBE_BROWSE_URL,
                json=payload,
                headers=headers,
                proxies=proxies,
                timeout=timeout,
            )
        except Exception as exc:
            if proxies:
                logger.debug(f"通过代理获取播放列表实际封面失败，尝试直连 ({clean_pid}): {exc}")
                try:
                    resp = requests.post(
                        _YOUTUBE_INNERTUBE_BROWSE_URL,
                        json=payload,
                        headers=headers,
                        timeout=timeout,
                    )
                except Exception as direct_exc:
                    logger.debug(f"直连获取播放列表实际封面失败 ({clean_pid}): {direct_exc}")
                    return ''
            else:
                logger.debug(f"获取播放列表实际封面失败 ({clean_pid}): {exc}")
                return ''

        if resp is None or resp.status_code != 200:
            return ''

        try:
            data = resp.json()
        except Exception as exc:
            logger.debug(f"解析播放列表实际封面响应失败 ({clean_pid}): {exc}")
            return ''

        return _extract_web_playlist_thumbnail_from_browse(data)

    def _fetch_video_best_thumbnail(self, client, video_id: str) -> str:
        """通过 YouTube Data API videos().list 获取指定视频的最高清无裁切缩略图。"""
        clean_vid = str(video_id or '').strip()
        if not clean_vid or client is None:
            return ''
        try:
            req = client.videos().list(
                part='snippet',
                id=clean_vid,
                maxResults=1,
            )
            resp = youtube_monitor._execute_with_retry(req, f'videos.list.thumbnail ({clean_vid})')
            items = resp.get('items', []) if isinstance(resp, dict) else []
            if items and isinstance(items[0], dict):
                return _select_best_api_thumbnail((items[0].get('snippet') or {}).get('thumbnails'))
        except Exception as exc:
            logger.debug(f"查询视频高清封面失败 ({clean_vid}): {exc}")
        return ''

    def _resolve_effective_playlist_thumbnail(
        self,
        client,
        playlist_id: str,
        api_thumb_url: str,
    ) -> str:
        """
        结合 YouTube 网页端实际封面与 Data API 缩略图，选出最准确且清晰度最优的封面 URL：
        1. 若网页端为自定义/播客封面（非 /vi/{video_id}/ 路径），直接使用网页端最高清封面；
        2. 若网页端为视频封面且与 API 指向同一视频，保留 API 的高清无裁切版本（如 maxresdefault）；
        3. 若网页端指向不同视频，或 API 封面缺失/为占位图，则使用网页端实际对应视频的高清封面。
        """
        clean_api_thumb = '' if _is_placeholder_thumbnail_url(api_thumb_url) else _normalize_thumbnail_url(api_thumb_url)
        web_thumb = self._fetch_web_playlist_thumbnail(playlist_id)
        if not web_thumb or _is_placeholder_thumbnail_url(web_thumb):
            return clean_api_thumb

        web_vid = _extract_video_id_from_thumbnail_url(web_thumb)
        if not web_vid:
            # 自定义播放列表封面 / 播客封面（如 /pl_c/.../studio_square_thumbnail.jpg?...）
            return web_thumb

        api_vid = _extract_video_id_from_thumbnail_url(clean_api_thumb)
        if clean_api_thumb and api_vid == web_vid:
            return clean_api_thumb

        # 网页实际展示的是另一个视频的封面（或 API 返回了占位图）
        video_hi_thumb = self._fetch_video_best_thumbnail(client, web_vid)
        return video_hi_thumb or web_thumb

    def fetch_playlist_details(self, playlist_id: str) -> Dict[str, Any]:
        """
        通过 YouTube Data API v3 查询播放列表信息，并结合网页端真实封面进行校准
        """
        client = self._get_youtube_client()
        if not client:
            raise RuntimeError("YouTube API 客户端未就绪，请在设置中配置有效 API Key 及代理")

        req = client.playlists().list(
            part='snippet,contentDetails',
            id=playlist_id,
            maxResults=1
        )
        resp = youtube_monitor._execute_with_retry(req, f'playlists.list ({playlist_id})')
        items = resp.get('items', [])
        if not items:
            raise ValueError(f"未能找到播放列表: {playlist_id}，请检查 ID 是否有效或是否设为私享")

        item = items[0]
        snippet = item.get('snippet', {})
        content_details = item.get('contentDetails', {})
        api_thumb_url = _select_best_api_thumbnail(snippet.get('thumbnails', {}))
        thumb_url = self._resolve_effective_playlist_thumbnail(client, playlist_id, api_thumb_url)

        return {
            'source_type': 'playlist',
            'playlist_id': playlist_id,
            'source_input': playlist_id,
            'channel_id': snippet.get('channelId', ''),
            'title': snippet.get('title', '未知播放列表'),
            'description': snippet.get('description', ''),
            'channel_title': snippet.get('channelTitle', ''),
            'thumbnail_url': thumb_url,
            'item_count': content_details.get('itemCount', 0),
        }

    def fetch_channel_details(
        self,
        channel_id: Optional[str] = None,
        handle: Optional[str] = None,
        username: Optional[str] = None,
        custom_name: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        通过 YouTube Data API v3 查询频道信息，并提取该频道的 uploads 播放列表 ID（UU...）
        """
        client = self._get_youtube_client()
        if not client:
            raise RuntimeError("YouTube API 客户端未就绪，请在设置中配置有效 API Key 及代理")

        items = []
        if channel_id:
            req = client.channels().list(
                part='snippet,contentDetails,statistics',
                id=channel_id,
                maxResults=1,
            )
            resp = youtube_monitor._execute_with_retry(req, f'channels.list (id={channel_id})')
            items = resp.get('items', [])
        elif handle:
            req = client.channels().list(
                part='snippet,contentDetails,statistics',
                forHandle=handle,
                maxResults=1,
            )
            resp = youtube_monitor._execute_with_retry(req, f'channels.list (forHandle={handle})')
            items = resp.get('items', [])
        elif username:
            req = client.channels().list(
                part='snippet,contentDetails,statistics',
                forUsername=username,
                maxResults=1,
            )
            resp = youtube_monitor._execute_with_retry(req, f'channels.list (forUsername={username})')
            items = resp.get('items', [])
        elif custom_name:
            # 先尝试 forHandle，再尝试 forUsername，最后回退搜索
            for query_key, query_val in (('forHandle', custom_name), ('forUsername', custom_name)):
                try:
                    req = client.channels().list(
                        part='snippet,contentDetails,statistics',
                        maxResults=1,
                        **{query_key: query_val},
                    )
                    resp = youtube_monitor._execute_with_retry(req, f'channels.list ({query_key}={query_val})')
                    items = resp.get('items', [])
                    if items:
                        break
                except Exception:
                    continue

            if not items:
                search_req = client.search().list(
                    part='snippet',
                    q=custom_name,
                    type='channel',
                    maxResults=1,
                )
                search_resp = youtube_monitor._execute_with_retry(search_req, f'search.list (channel={custom_name})')
                search_items = search_resp.get('items', [])
                if search_items:
                    found_ch_id = (
                        search_items[0].get('id', {}).get('channelId')
                        or search_items[0].get('snippet', {}).get('channelId')
                    )
                    if found_ch_id:
                        req = client.channels().list(
                            part='snippet,contentDetails,statistics',
                            id=found_ch_id,
                            maxResults=1,
                        )
                        resp = youtube_monitor._execute_with_retry(req, f'channels.list (id={found_ch_id})')
                        items = resp.get('items', [])

        if not items:
            target_label = handle or channel_id or username or custom_name or ''
            raise ValueError(f"未能找到 YouTube 频道: {target_label}，请检查链接或频道标识是否正确")

        item = items[0]
        resolved_channel_id = item.get('id', channel_id or '')
        snippet = item.get('snippet', {})
        content_details = item.get('contentDetails', {})
        statistics = item.get('statistics', {})
        related_playlists = content_details.get('relatedPlaylists', {})
        uploads_playlist_id = related_playlists.get('uploads', '')
        if not uploads_playlist_id and resolved_channel_id.startswith('UC') and len(resolved_channel_id) == 24:
            uploads_playlist_id = 'UU' + resolved_channel_id[2:]
        if not uploads_playlist_id:
            raise ValueError(f"未能获取到频道 {resolved_channel_id} 的上传视频列表")

        thumbnails = snippet.get('thumbnails', {})
        thumb_url = (
            thumbnails.get('high', {}).get('url') or
            thumbnails.get('medium', {}).get('url') or
            thumbnails.get('default', {}).get('url') or ''
        )
        custom_url = snippet.get('customUrl') or handle or resolved_channel_id
        try:
            item_count = int(statistics.get('videoCount', 0) or 0)
        except Exception:
            item_count = 0

        return {
            'source_type': 'channel',
            'playlist_id': uploads_playlist_id,
            'channel_id': resolved_channel_id,
            'source_input': custom_url,
            'title': snippet.get('title', '未知频道'),
            'description': snippet.get('description', ''),
            'channel_title': snippet.get('title', ''),
            'thumbnail_url': thumb_url,
            'item_count': item_count,
        }

    def resolve_source_details(self, source_input: str) -> Dict[str, Any]:
        """
        统一解析 YouTube 播放列表或频道，并拉取对应的元信息
        """
        parsed = parse_youtube_source(source_input)
        if not parsed:
            raise ValueError("无法解析有效的 YouTube 播放列表或频道链接 / ID")

        if parsed['source_type'] == 'playlist':
            details = self.fetch_playlist_details(parsed['playlist_id'])
            details.setdefault('source_type', 'playlist')
            details.setdefault('source_input', parsed['playlist_id'])
            return details

        return self.fetch_channel_details(
            channel_id=parsed.get('channel_id'),
            handle=parsed.get('handle'),
            username=parsed.get('username'),
            custom_name=parsed.get('custom_name'),
        )

    def _resolve_bilibili_cookie_and_proxy(self) -> Tuple[Optional[str], Optional[str]]:
        """从当前配置解析 Bilibili Cookie 路径与下载 YouTube 封面可用的代理地址。"""
        cfg = load_config()
        cookie_file = None
        try:
            from modules.task_manager import resolve_cookie_file_path
            cookie_file = resolve_cookie_file_path(
                path_value=cfg.get('BILIBILI_COOKIES_PATH'),
                default_relative_path='cookies/bili_cookies.json',
                service_name='Bilibili',
                logger_obj=logger,
                allow_json_txt_fallback=False,
            )
        except Exception as e:
            logger.debug(f"解析 Bilibili Cookie 路径失败，将使用默认路径: {e}")

        proxy_url = self._resolve_youtube_http_proxy()
        return cookie_file, proxy_url

    def create_bilibili_season_from_source(
        self,
        source_title: str,
        source_desc: str = "",
        source_thumbnail_url: str = "",
        season_title_override: Optional[str] = None,
        season_desc_override: Optional[str] = None,
    ) -> Dict[str, Any]:
        """使用 YouTube 播放列表/频道信息在 Bilibili 创建新合集并返回合集信息。"""
        from modules.bilibili_season import create_season

        effective_title = str(season_title_override or '').strip() or str(source_title or '').strip()
        if not effective_title:
            raise ValueError("无法创建 Bilibili 合集：缺少有效的播放列表标题")

        if season_desc_override is not None and str(season_desc_override).strip():
            effective_desc = str(season_desc_override).strip()
        else:
            effective_desc = str(source_desc or '').strip()

        cookie_file, proxy_url = self._resolve_bilibili_cookie_and_proxy()
        try:
            return create_season(
                title=effective_title,
                desc=effective_desc,
                cover_url=str(source_thumbnail_url or '').strip() or None,
                cookie_file=cookie_file,
                proxy_url=proxy_url,
            )
        except FileNotFoundError:
            raise ValueError("未找到 Bilibili Cookie 文件，请先在系统设置中登录 Bilibili")

    def create_monitor(
        self,
        playlist_id_input: str,
        check_interval_minutes: int = 30,
        max_concurrency: int = 1,
        upload_target: str = 'bilibili',
        enabled: bool = True,
        custom_title: Optional[str] = None,
        auto_upload: bool = True,
        custom_description: Optional[str] = None,
        bilibili_season_id: Optional[int] = None,
        bilibili_section_id: Optional[int] = None,
        bilibili_season_title: Optional[str] = None,
        create_bilibili_season: bool = False,
        bilibili_season_desc: Optional[str] = None,
        task_interval_minutes: int = 15,
        max_import_per_check: int = 10,
        import_order: str = 'asc',
        max_duration_minutes: Any = DEFAULT_MAX_DURATION_MINUTES,
        title_pattern: Optional[str] = None,
        title_template: Optional[str] = None,
        translate_title: bool = False,
        custom_tags: Optional[Any] = None,
        name_filter_pattern: Optional[str] = None,
        name_filter_case_sensitive: bool = False,
    ) -> Dict[str, Any]:
        """
        创建新的 YouTube 监控（支持播放列表或频道，允许同一源配置多条不同名称正则规则；
        支持勾选使用 YouTube 播放列表信息直接创建并绑定新的 Bilibili 合集）
        """
        parsed_source = parse_youtube_source(playlist_id_input)
        if not parsed_source:
            raise ValueError("无效的 YouTube 播放列表或频道链接 / ID")

        source_type = parsed_source['source_type']
        source_input_clean = parsed_source.get('source_input') or str(playlist_id_input).strip()
        channel_id = parsed_source.get('channel_id') or None
        clean_playlist_id = parsed_source.get('playlist_id')

        # 校验名称正则过滤表达式合法性
        safe_name_filter_pattern = str(name_filter_pattern).strip() if name_filter_pattern else None
        is_name_filter_case_sensitive = 1 if bool(name_filter_case_sensitive) else 0
        if safe_name_filter_pattern:
            try:
                re.compile(safe_name_filter_pattern)
            except re.error as e:
                raise ValueError(f"视频名称匹配正则表达式无效: {e}")

        safe_title_pattern = str(title_pattern).strip() if title_pattern else None
        safe_title_template = str(title_template).strip() if title_template else None
        # 提前校验标题替换正则表达式合法性，避免后续创建合集后才因校验失败中断
        if safe_title_pattern:
            try:
                re.compile(safe_title_pattern)
            except re.error as e:
                raise ValueError(f"标题替换正则表达式无效: {e}")

        should_create_season = bool(create_bilibili_season)
        explicit_season_title = str(bilibili_season_title).strip() if bilibili_season_title else None

        # 尝试拉取 YouTube 元数据并解析实际轮询的 playlist_id
        title = custom_title or (f"频道 {source_input_clean}" if source_type == 'channel' else f"播放列表 {clean_playlist_id}")
        yt_source_title = ""
        description = ""
        channel_title = ""
        thumbnail_url = ""

        if source_type == 'playlist':
            try:
                details = self.fetch_playlist_details(clean_playlist_id)
                yt_source_title = details.get('title') or ''
                title = custom_title or yt_source_title or title
                description = details.get('description', '')
                channel_title = details.get('channel_title', '')
                thumbnail_url = details.get('thumbnail_url', '')
                if details.get('channel_id'):
                    channel_id = details.get('channel_id')
            except Exception as e:
                if should_create_season and not explicit_season_title:
                    raise ValueError(f"获取 YouTube 播放列表信息失败，无法创建 Bilibili 合集: {str(e)}")
                logger.warning(f"获取播放列表元信息失败，将使用默认信息创建: {str(e)}")
        else:
            try:
                details = self.fetch_channel_details(
                    channel_id=parsed_source.get('channel_id'),
                    handle=parsed_source.get('handle'),
                    username=parsed_source.get('username'),
                    custom_name=parsed_source.get('custom_name'),
                )
                clean_playlist_id = details['playlist_id']
                channel_id = details.get('channel_id') or channel_id
                source_input_clean = details.get('source_input') or source_input_clean
                yt_source_title = details.get('title') or ''
                title = custom_title or yt_source_title or title
                description = details.get('description', '')
                channel_title = details.get('channel_title', '')
                thumbnail_url = details.get('thumbnail_url', '')
            except Exception as e:
                # 若是标准 UC... 24 位频道 ID，在离线/测试环境可优雅降级为对应 UU... uploads 列表
                if channel_id and channel_id.startswith('UC') and len(channel_id) == 24:
                    if should_create_season and not explicit_season_title:
                        raise ValueError(f"获取 YouTube 频道信息失败，无法创建 Bilibili 合集: {str(e)}")
                    clean_playlist_id = 'UU' + channel_id[2:]
                    logger.warning(f"获取频道元信息失败，已降级使用上传列表 {clean_playlist_id} 创建监控: {str(e)}")
                else:
                    raise ValueError(f"无法解析 YouTube 频道 ({source_input_clean}): {str(e)}")

        if not clean_playlist_id:
            raise ValueError("未能解析出有效的监控列表 ID")

        # 检查是否已存在完全相同的（监控源 + 名称匹配规则 + 大小写设置）
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('''
                SELECT id, title FROM playlist_monitors
                WHERE playlist_id = ?
                  AND COALESCE(name_filter_pattern, '') = ?
                  AND COALESCE(name_filter_case_sensitive, 0) = ?
            ''', (clean_playlist_id, safe_name_filter_pattern or '', is_name_filter_case_sensitive))
            existing = cursor.fetchone()
            if existing:
                raise ValueError(
                    "已存在相同监控目标与名称匹配规则的监控配置，请勿重复添加（如需监控同一目标下的其他视频，请配置不同的名称正则表达式）"
                )
        finally:
            conn.close()

        interval = max(5, int(check_interval_minutes or 30))
        concurrency = max(1, int(max_concurrency or 1))
        # 固定默认投稿平台为 bilibili
        target = 'bilibili'
        is_auto_upload = 1 if auto_upload else 0
        is_translate_title = 1 if translate_title else 0
        clean_custom_desc = (custom_description or '').strip()
        safe_season_id = int(bilibili_season_id) if bilibili_season_id else None
        safe_section_id = int(bilibili_section_id) if bilibili_section_id else None
        safe_season_title = explicit_season_title
        safe_task_interval = max(0, int(task_interval_minutes if task_interval_minutes is not None else 15))
        safe_max_import = max(0, int(max_import_per_check if max_import_per_check is not None else 10))
        safe_import_order = 'desc' if str(import_order or '').lower() == 'desc' else 'asc'
        safe_max_duration = _normalize_max_duration_minutes(max_duration_minutes)

        # 若勾选直接创建 Bilibili 合集，则在写入监控前先使用 YouTube 播放列表信息创建新合集
        if should_create_season:
            created_season = self.create_bilibili_season_from_source(
                source_title=yt_source_title or title,
                source_desc=description or clean_custom_desc,
                source_thumbnail_url=thumbnail_url,
                season_title_override=explicit_season_title,
                season_desc_override=bilibili_season_desc,
            )
            safe_season_id = created_season['season_id']
            safe_section_id = created_season.get('section_id')
            safe_season_title = created_season.get('title') or explicit_season_title or yt_source_title or title
            logger.info(
                f"已为 YouTube 监控 ({clean_playlist_id}) 自动创建并绑定 Bilibili 合集: "
                f"season_id={safe_season_id}, section_id={safe_section_id}, title={safe_season_title!r}"
            )

        # 标准化标签
        normalized_tags = _normalize_playlist_tags(custom_tags)
        safe_custom_tags = json.dumps(normalized_tags, ensure_ascii=False) if normalized_tags else None

        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('''
                INSERT INTO playlist_monitors (
                    playlist_id, source_type, source_input, channel_id,
                    title, description, channel_title, thumbnail_url,
                    check_interval_minutes, max_concurrency, upload_target, enabled,
                    auto_upload, custom_description, bilibili_season_id, bilibili_section_id,
                    bilibili_season_title, task_interval_minutes, max_import_per_check,
                    import_order, max_duration_minutes, title_pattern, title_template,
                    name_filter_pattern, name_filter_case_sensitive,
                    translate_title, custom_tags
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ''', (clean_playlist_id, source_type, source_input_clean, channel_id,
                  title, description, channel_title, thumbnail_url,
                  interval, concurrency, target, 1 if enabled else 0,
                  is_auto_upload, clean_custom_desc, safe_season_id, safe_section_id,
                  safe_season_title, safe_task_interval, safe_max_import, safe_import_order,
                  safe_max_duration, safe_title_pattern, safe_title_template,
                  safe_name_filter_pattern, is_name_filter_case_sensitive,
                  is_translate_title, safe_custom_tags))
            monitor_id = cursor.lastrowid
            conn.commit()
        finally:
            conn.close()

        # 注册定时调度
        if enabled:
            self._register_job(monitor_id, interval)

        # 异步立即执行一次检测
        threading.Thread(target=self._run_check_async, args=(monitor_id,), daemon=True).start()

        return self.get_monitor(monitor_id)

    def get_monitor(self, monitor_id: int) -> Optional[Dict[str, Any]]:
        """获取单个监控配置及统计"""
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM playlist_monitors WHERE id = ?', (monitor_id,))
            row = cursor.fetchone()
            if not row:
                return None
            data = dict(row)
            data['task_stats'] = self._get_monitor_task_stats(conn, monitor_id, data['playlist_id'])
            data['tags'] = _normalize_playlist_tags(data.get('custom_tags'))
            return data
        finally:
            conn.close()

    def get_task_creation_options(self, monitor_id: int) -> Optional[Dict[str, Any]]:
        """提取指定 Playlist 监控用于创建任务的统一参数，供自动检测与手动 Pattern 模式复用。"""
        monitor = self.get_monitor(monitor_id)
        if not monitor:
            return None

        auto_upload = bool(monitor.get('auto_upload', 1) if monitor.get('auto_upload') is not None else 1)
        return {
            'upload_target': (monitor.get('upload_target') or 'bilibili').strip().lower(),
            'playlist_id': monitor.get('playlist_id'),
            'playlist_monitor_id': monitor['id'],
            'custom_description': monitor.get('custom_description', ''),
            'auto_upload': auto_upload,
            'bilibili_season_id': monitor.get('bilibili_season_id'),
            'bilibili_section_id': monitor.get('bilibili_section_id'),
            'bilibili_season_title': monitor.get('bilibili_season_title'),
            'translate_title': bool(monitor.get('translate_title', 0)),
            'custom_tags': monitor.get('custom_tags'),
            'max_duration_minutes': _normalize_max_duration_minutes(monitor.get('max_duration_minutes')),
        }

    def get_monitors(self) -> List[Dict[str, Any]]:
        """获取所有监控配置列表及实时统计"""
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('SELECT * FROM playlist_monitors ORDER BY id DESC')
            rows = cursor.fetchall()
            results = []
            for r in rows:
                item = dict(r)
                item['task_stats'] = self._get_monitor_task_stats(conn, item['id'], item['playlist_id'])
                item['tags'] = _normalize_playlist_tags(item.get('custom_tags'))
                results.append(item)
            return results
        finally:
            conn.close()

    def _get_monitor_task_stats(self, conn, monitor_id: int, playlist_id: str) -> Dict[str, int]:
        """统计该监控下的任务状态（严格按 playlist_monitor_id 隔离，仅对历史无 monitor_id 任务按 playlist_id 兜底）"""
        cursor = conn.cursor()
        cursor.execute('''
            SELECT status, COUNT(*) 
            FROM tasks 
            WHERE playlist_monitor_id = ? OR (playlist_monitor_id IS NULL AND playlist_id = ?)
            GROUP BY status
        ''', (monitor_id, playlist_id))
        status_counts = dict(cursor.fetchall())
        
        pending_count = status_counts.get('pending', 0)
        completed_count = status_counts.get('completed', 0)
        failed_count = status_counts.get('failed', 0)
        cancelled_count = status_counts.get('cancelled', 0)
        
        total_count = sum(status_counts.values())
        running_count = total_count - pending_count - completed_count - failed_count - cancelled_count
        if running_count < 0:
            running_count = 0

        return {
            'total': total_count,
            'pending': pending_count,
            'running': running_count,
            'completed': completed_count,
            'failed': failed_count,
            'cancelled': cancelled_count,
        }

    def update_monitor(self, monitor_id: int, update_data: Dict[str, Any]) -> Dict[str, Any]:
        """更新监控配置"""
        monitor = self.get_monitor(monitor_id)
        if not monitor:
            raise ValueError(f"监控配置不存在: ID {monitor_id}")

        fields = []
        params = []
        if 'title' in update_data and update_data['title']:
            fields.append('title = ?')
            params.append(str(update_data['title']).strip())

        if 'check_interval_minutes' in update_data:
            interval = max(5, int(update_data['check_interval_minutes']))
            fields.append('check_interval_minutes = ?')
            params.append(interval)

        if 'max_concurrency' in update_data:
            concurrency = max(1, int(update_data['max_concurrency']))
            fields.append('max_concurrency = ?')
            params.append(concurrency)

        if 'auto_upload' in update_data:
            en_au = 1 if bool(update_data['auto_upload']) else 0
            fields.append('auto_upload = ?')
            params.append(en_au)

        if 'custom_description' in update_data:
            c_desc = str(update_data['custom_description'] or '').strip()
            fields.append('custom_description = ?')
            params.append(c_desc)

        raw_create_season = update_data.get('create_bilibili_season', False)
        if isinstance(raw_create_season, str):
            should_create_season = raw_create_season.lower() in ('1', 'true', 'yes')
        else:
            should_create_season = bool(raw_create_season)

        if not should_create_season:
            if 'bilibili_season_id' in update_data:
                fields.append('bilibili_season_id = ?')
                val = update_data['bilibili_season_id']
                params.append(int(val) if val else None)

            if 'bilibili_section_id' in update_data:
                fields.append('bilibili_section_id = ?')
                val = update_data['bilibili_section_id']
                params.append(int(val) if val else None)

            if 'bilibili_season_title' in update_data:
                fields.append('bilibili_season_title = ?')
                val = str(update_data['bilibili_season_title'] or '').strip()
                params.append(val if val else None)

        if 'task_interval_minutes' in update_data:
            fields.append('task_interval_minutes = ?')
            val = update_data['task_interval_minutes']
            params.append(max(0, int(val)) if val is not None else 15)

        if 'max_import_per_check' in update_data:
            fields.append('max_import_per_check = ?')
            val = update_data['max_import_per_check']
            params.append(max(0, int(val)) if val is not None else 10)

        if 'import_order' in update_data:
            fields.append('import_order = ?')
            val = 'desc' if str(update_data['import_order'] or '').lower() == 'desc' else 'asc'
            params.append(val)

        if 'max_duration_minutes' in update_data:
            safe_max_dur = _normalize_max_duration_minutes(update_data['max_duration_minutes'])
            fields.append('max_duration_minutes = ?')
            params.append(safe_max_dur)

        if 'title_pattern' in update_data:
            tp = str(update_data['title_pattern'] or '').strip()
            if tp:
                try:
                    re.compile(tp)
                except re.error as e:
                    raise ValueError(f"标题匹配正则表达式无效: {e}")
            fields.append('title_pattern = ?')
            params.append(tp if tp else None)

        if 'title_template' in update_data:
            tt = str(update_data['title_template'] or '').strip()
            fields.append('title_template = ?')
            params.append(tt if tt else None)

        next_name_filter_pattern = monitor.get('name_filter_pattern')
        next_name_filter_case_sensitive = 1 if bool(monitor.get('name_filter_case_sensitive', 0)) else 0

        if 'name_filter_pattern' in update_data:
            nfp = str(update_data['name_filter_pattern'] or '').strip()
            if nfp:
                try:
                    re.compile(nfp)
                except re.error as e:
                    raise ValueError(f"视频名称匹配正则表达式无效: {e}")
            next_name_filter_pattern = nfp if nfp else None
            fields.append('name_filter_pattern = ?')
            params.append(next_name_filter_pattern)

        if 'name_filter_case_sensitive' in update_data:
            raw_cs = update_data['name_filter_case_sensitive']
            if isinstance(raw_cs, str):
                cs_val = 1 if raw_cs.lower() in ('1', 'true', 'yes') else 0
            else:
                cs_val = 1 if bool(raw_cs) else 0
            next_name_filter_case_sensitive = cs_val
            fields.append('name_filter_case_sensitive = ?')
            params.append(cs_val)

        if 'name_filter_pattern' in update_data or 'name_filter_case_sensitive' in update_data:
            dup_conn = get_db_connection()
            try:
                dup_cursor = dup_conn.cursor()
                dup_cursor.execute('''
                    SELECT id FROM playlist_monitors
                    WHERE id != ?
                      AND playlist_id = ?
                      AND COALESCE(name_filter_pattern, '') = ?
                      AND COALESCE(name_filter_case_sensitive, 0) = ?
                ''', (monitor_id, monitor['playlist_id'], next_name_filter_pattern or '', next_name_filter_case_sensitive))
                if dup_cursor.fetchone():
                    raise ValueError("已存在相同监控目标与名称匹配规则的其他监控配置，请调整名称正则或大小写设置")
            finally:
                dup_conn.close()

        if 'translate_title' in update_data:
            tt_val = 1 if bool(update_data['translate_title']) else 0
            fields.append('translate_title = ?')
            params.append(tt_val)

        if 'custom_tags' in update_data or 'tags' in update_data:
            tags_val = update_data.get('custom_tags') if 'custom_tags' in update_data else update_data.get('tags')
            cleaned_tags = _normalize_playlist_tags(tags_val)
            safe_tags_json = json.dumps(cleaned_tags, ensure_ascii=False) if cleaned_tags else None
            fields.append('custom_tags = ?')
            params.append(safe_tags_json)

        # 投稿目标强制保持并默认固定为 bilibili
        fields.append('upload_target = ?')
        params.append('bilibili')

        if 'enabled' in update_data:
            en = 1 if bool(update_data['enabled']) else 0
            fields.append('enabled = ?')
            params.append(en)

        # 所有字段与重复校验通过后，若勾选创建新的 Bilibili 合集，再调用远端创建接口
        if should_create_season:
            source_title = str(monitor.get('title') or '').strip()
            source_desc = str(monitor.get('description') or '').strip()
            source_thumb = str(monitor.get('thumbnail_url') or '').strip()

            # 尽量拉取最新 YouTube 播放列表/频道元信息，失败时回退至监控已缓存的元信息
            refreshed_thumb = ''
            try:
                source_type = (monitor.get('source_type') or 'playlist').strip().lower()
                if source_type == 'playlist' and monitor.get('playlist_id'):
                    latest = self.fetch_playlist_details(monitor['playlist_id'])
                    source_title = latest.get('title') or source_title
                    source_desc = latest.get('description') if latest.get('description') is not None else source_desc
                    refreshed_thumb = str(latest.get('thumbnail_url') or '').strip()
                    source_thumb = refreshed_thumb or source_thumb
                elif monitor.get('source_input') or monitor.get('channel_id'):
                    latest = self.resolve_source_details(monitor.get('source_input') or monitor.get('channel_id'))
                    source_title = latest.get('title') or source_title
                    source_desc = latest.get('description') if latest.get('description') is not None else source_desc
                    refreshed_thumb = str(latest.get('thumbnail_url') or '').strip()
                    source_thumb = refreshed_thumb or source_thumb
            except Exception as exc:
                logger.warning(f"更新监控 {monitor_id} 创建合集时刷新 YouTube 元信息失败，使用本地缓存信息: {exc}")

            created_season = self.create_bilibili_season_from_source(
                source_title=source_title,
                source_desc=source_desc or str(update_data.get('custom_description') or monitor.get('custom_description') or ''),
                source_thumbnail_url=source_thumb,
                season_title_override=update_data.get('bilibili_season_title'),
                season_desc_override=update_data.get('bilibili_season_desc'),
            )
            if refreshed_thumb and refreshed_thumb != str(monitor.get('thumbnail_url') or '').strip():
                fields.append('thumbnail_url = ?')
                params.append(refreshed_thumb)
            fields.append('bilibili_season_id = ?')
            params.append(created_season['season_id'])
            fields.append('bilibili_section_id = ?')
            params.append(created_season.get('section_id'))
            fields.append('bilibili_season_title = ?')
            params.append(created_season.get('title') or source_title)
            logger.info(
                f"已为已有 YouTube 监控 (ID: {monitor_id}) 自动创建并绑定 Bilibili 合集: "
                f"season_id={created_season['season_id']}, title={created_season.get('title')!r}"
            )

        if not fields:
            return monitor

        fields.append('updated_at = CURRENT_TIMESTAMP')
        params.append(monitor_id)

        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute(f"UPDATE playlist_monitors SET {', '.join(fields)} WHERE id = ?", params)
            conn.commit()
        finally:
            conn.close()

        updated = self.get_monitor(monitor_id)
        if updated['enabled']:
            self._register_job(monitor_id, updated['check_interval_minutes'])
        else:
            self._remove_job(monitor_id)

        return updated

    def delete_monitor(self, monitor_id: int, delete_tasks: bool = False) -> bool:
        """删除监控配置"""
        monitor = self.get_monitor(monitor_id)
        if not monitor:
            return False

        self._remove_job(monitor_id)

        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            cursor.execute('DELETE FROM playlist_monitors WHERE id = ?', (monitor_id,))
            cursor.execute('DELETE FROM playlist_monitor_history WHERE monitor_id = ?', (monitor_id,))
            if delete_tasks:
                cursor.execute(
                    'DELETE FROM tasks WHERE playlist_monitor_id = ? OR (playlist_monitor_id IS NULL AND playlist_id = ?)',
                    (monitor_id, monitor['playlist_id'])
                )
            else:
                cursor.execute('UPDATE tasks SET playlist_monitor_id = NULL WHERE playlist_monitor_id = ?', (monitor_id,))
            conn.commit()
        finally:
            conn.close()

        logger.info(f"已删除 YouTube 监控: ID {monitor_id}")
        return True

    def _fetch_video_durations(self, client, video_ids: List[str]) -> Dict[str, int]:
        """批量调用 YouTube Data API videos().list 获取视频时长（秒）。

        若接口不可用、调用异常或未返回合法列表，安全降级返回已获取部分，
        未获取到时长的视频将在任务采集信息阶段兜底校验。
        """
        durations: Dict[str, int] = {}
        unique_ids = []
        seen = set()
        for vid in video_ids or []:
            clean_vid = str(vid or '').strip()
            if clean_vid and clean_vid not in seen:
                seen.add(clean_vid)
                unique_ids.append(clean_vid)
        if not unique_ids or client is None:
            return durations

        batch_size = 50
        for idx in range(0, len(unique_ids), batch_size):
            batch = unique_ids[idx:idx + batch_size]
            try:
                req = client.videos().list(
                    part='contentDetails',
                    id=','.join(batch),
                    maxResults=len(batch),
                )
                resp = youtube_monitor._execute_with_retry(
                    req,
                    f'videos.list (batch={len(batch)})',
                )
                if not isinstance(resp, dict):
                    continue
                items = resp.get('items', [])
                if not isinstance(items, list):
                    continue
                for item in items:
                    if not isinstance(item, dict):
                        continue
                    v_id = item.get('id')
                    dur_str = (item.get('contentDetails') or {}).get('duration')
                    if v_id and dur_str:
                        secs = parse_iso8601_duration(dur_str)
                        if secs > 0:
                            durations[str(v_id)] = secs
            except Exception as e:
                logger.warning(f"批量获取视频时长失败（将回退至任务采集阶段兜底校验）: {e}")
        return durations

    def check_playlist(self, monitor_id: int, auto_add: bool = True) -> Dict[str, Any]:
        """
        执行一次检测：利用 YouTube Data API v3 读取监控列表（播放列表或频道上传列表），
        按名称正则过滤后入库新任务（彻底解除连接事务嵌套，防止 SQLite database is locked）。
        """
        with self._check_lock:
            if monitor_id in self._active_check_monitors:
                return {'success': False, 'message': '当前已有该监控的检测正在运行中，请勿重复操作', 'new_tasks_count': 0}
            self._active_check_monitors.add(monitor_id)

        try:
            monitor = self.get_monitor(monitor_id)
            if not monitor:
                raise ValueError(f"监控不存在: ID {monitor_id}")

            client = self._get_youtube_client()
            if not client:
                err_msg = "YouTube API 客户端未就绪，请先在系统设置中配置有效的 API Key 及代理"
                self._record_check_status(monitor_id, 'failed', err_msg)
                return {'success': False, 'message': err_msg, 'new_tasks_count': 0}

            playlist_id = monitor['playlist_id']
            source_type = (monitor.get('source_type') or 'playlist').strip().lower()
            source_label = '频道' if source_type == 'channel' else '播放列表'
            upload_target = 'bilibili'  # 默认并固定投稿目标为 bilibili
            auto_upload = bool(monitor.get('auto_upload', 1) if monitor.get('auto_upload') is not None else 1)
            custom_description = monitor.get('custom_description', '')
            name_filter_pattern = str(monitor.get('name_filter_pattern') or '').strip()
            name_filter_case_sensitive = bool(monitor.get('name_filter_case_sensitive', 0))

            compiled_name_filter = None
            if name_filter_pattern:
                try:
                    flags = 0 if name_filter_case_sensitive else re.IGNORECASE
                    compiled_name_filter = re.compile(name_filter_pattern, flags)
                except re.error as re_err:
                    err_msg = f"视频名称匹配正则表达式无效: {re_err}"
                    self._record_check_status(monitor_id, 'failed', err_msg)
                    return {'success': False, 'message': err_msg, 'new_tasks_count': 0}

            logger.info(
                f"开始检测 YouTube 监控 (ID: {monitor_id}, 类型: {source_type}, List: {playlist_id}, "
                f"名称正则: {name_filter_pattern or '全部'}, 区分大小写: {name_filter_case_sensitive}, 自动投稿: {auto_upload})..."
            )

            # 1. 独立开启短连接读出该 monitor 历史上已添加的 video_id，读完立刻关闭连接释放锁
            conn = get_db_connection()
            try:
                cursor = conn.cursor()
                cursor.execute('SELECT video_id FROM playlist_monitor_history WHERE monitor_id = ?', (monitor_id,))
                recorded_video_ids = {row[0] for row in cursor.fetchall()}
            finally:
                conn.close()

            # 2. 分页读取播放列表 items（纯网络 I/O，不占用数据库连接）
            all_items = []
            next_page_token = None
            max_pages = 20

            for _ in range(max_pages):
                params = {
                    'part': 'snippet,contentDetails',
                    'playlistId': playlist_id,
                    'maxResults': 50,
                }
                if next_page_token:
                    params['pageToken'] = next_page_token

                req = client.playlistItems().list(**params)
                resp = youtube_monitor._execute_with_retry(req, f'playlistItems.list ({playlist_id})')
                items = resp.get('items', [])
                all_items.extend(items)

                next_page_token = resp.get('nextPageToken')
                if not next_page_token or len(items) == 0:
                    break

            total_found = len(all_items)
            logger.info(f"YouTube 监控 {playlist_id} 共拉取到 {total_found} 个项目")

            # 3. 名称正则过滤 + 筛选新视频 + 更新已有视频的真实发布时间
            new_videos = []
            existing_videos_to_fix = []
            matched_total_count = 0
            filtered_out_count = 0
            for item in all_items:
                snippet = item.get('snippet', {})
                content_details = item.get('contentDetails', {})
                v_id = content_details.get('videoId') or snippet.get('resourceId', {}).get('videoId')
                if not v_id:
                    continue
                v_title = snippet.get('title', '')
                if v_title in ('Private video', 'Deleted video'):
                    continue

                # 关键修复：contentDetails.videoPublishedAt 是 YouTube 视频真正的发布时间！
                # snippet.publishedAt 仅是视频加入播放列表的时间！
                real_published_at = content_details.get('videoPublishedAt') or snippet.get('publishedAt', '')

                # 若已入库历史，先保留时间修正（即使后续改过正则也不影响已入库任务时间同步）
                if v_id in recorded_video_ids:
                    if compiled_name_filter is None or compiled_name_filter.search(v_title or ''):
                        matched_total_count += 1
                    else:
                        filtered_out_count += 1
                    if real_published_at:
                        existing_videos_to_fix.append((real_published_at, monitor_id, v_id))
                    continue

                # 名称正则过滤：未匹配的视频直接跳过且不写入历史，方便后续修改正则后重新补抓
                if compiled_name_filter is not None and not compiled_name_filter.search(v_title or ''):
                    filtered_out_count += 1
                    continue

                matched_total_count += 1
                new_videos.append({
                    'video_id': v_id,
                    'title': v_title,
                    'published_at': real_published_at,
                })

            # 对历史上已录入但时间可能有误的视频，自动同步修正为真实发布时间
            if existing_videos_to_fix:
                u_conn = get_db_connection()
                try:
                    u_cursor = u_conn.cursor()
                    u_cursor.executemany('''
                        UPDATE playlist_monitor_history
                        SET published_at = ?
                        WHERE monitor_id = ? AND video_id = ?
                    ''', existing_videos_to_fix)
                    for r_pub, m_id, v_id in existing_videos_to_fix:
                        v_url = f"https://www.youtube.com/watch?v={v_id}"
                        u_cursor.execute('''
                            UPDATE tasks
                            SET video_published_at = ?
                            WHERE (playlist_monitor_id = ? OR (playlist_monitor_id IS NULL AND playlist_id = ?))
                              AND (youtube_url = ? OR youtube_url LIKE ?)
                        ''', (r_pub, m_id, playlist_id, v_url, f"%{v_id}%"))
                    u_conn.commit()
                except Exception as ex:
                    logger.warning(f"同步修复已有视频的实际发布时间出现异常: {ex}")
                finally:
                    u_conn.close()

            # 读取排序、单次导入上限与长视频跳过上限配置
            max_import = int(monitor.get('max_import_per_check') if monitor.get('max_import_per_check') is not None else 10)
            import_order = str(monitor.get('import_order') or 'asc').lower().strip()
            max_duration_minutes = _normalize_max_duration_minutes(monitor.get('max_duration_minutes'))

            # 按发布时间排序：'asc' 优先从最旧发布视频导入（适合连载/第一集优先）；'desc' 从最新发布视频导入
            def _get_pub_key(item):
                return item.get('published_at') or ''

            if import_order == 'desc':
                new_videos.sort(key=_get_pub_key, reverse=True)
            else:
                new_videos.sort(key=_get_pub_key, reverse=False)

            # 长视频跳过前置检测：批量查询候选新视频时长，超过上限的视频直接跳过（不消耗单次导入名额）
            long_videos_to_skip = []
            normal_new_videos = new_videos
            if max_duration_minutes > 0 and new_videos:
                max_duration_seconds = max_duration_minutes * 60
                video_durations = self._fetch_video_durations(
                    client,
                    [v['video_id'] for v in new_videos],
                )
                normal_new_videos = []
                for v in new_videos:
                    dur_secs = video_durations.get(v['video_id'])
                    if dur_secs is not None and dur_secs > max_duration_seconds:
                        v_with_dur = dict(v)
                        v_with_dur['duration_seconds'] = dur_secs
                        long_videos_to_skip.append(v_with_dur)
                    else:
                        normal_new_videos.append(v)

            total_new_candidates = len(normal_new_videos)
            logger.info(
                f"YouTube 监控 {playlist_id} 名称正则命中 {matched_total_count} 个（跳过 {filtered_out_count} 个），"
                f"超长跳过 {len(long_videos_to_skip)} 个（上限: {max_duration_minutes} 分钟），"
                f"发现 {total_new_candidates} 个新视频待入库 (排序: {import_order}, 单次上限: {max_import})"
            )

            # 若配置了单次导入上限（> 0），则截取前 N 个正常视频导入，其余留待后续检测周期继续平滑导入
            videos_to_import = normal_new_videos
            remaining_pending_import = 0
            if max_import > 0 and len(normal_new_videos) > max_import:
                videos_to_import = normal_new_videos[:max_import]
                remaining_pending_import = len(normal_new_videos) - max_import
                logger.info(f"YouTube 监控 {playlist_id} 超过单次导入限制 {max_import}，本次截取前 {len(videos_to_import)} 个入库，剩余 {remaining_pending_import} 个待下次导入")

            task_options = self.get_task_creation_options(monitor_id) or {}
            # 4. 入库新任务与长视频跳过留痕（绝不持有未提交连接，各操作独立短事务完成）
            added_count = 0
            skipped_long_count = 0
            history_records = []
            if auto_add and (videos_to_import or long_videos_to_skip):
                for v in long_videos_to_skip:
                    video_url = f"https://www.youtube.com/watch?v={v['video_id']}"
                    task_id = add_task(
                        video_url,
                        upload_target=task_options.get('upload_target', 'bilibili'),
                        playlist_id=task_options.get('playlist_id', playlist_id),
                        playlist_monitor_id=task_options.get('playlist_monitor_id', monitor_id),
                        video_published_at=v['published_at'],
                        custom_description=task_options.get('custom_description', custom_description),
                        auto_upload=task_options.get('auto_upload', auto_upload),
                        bilibili_season_id=task_options.get('bilibili_season_id'),
                        bilibili_section_id=task_options.get('bilibili_section_id'),
                        bilibili_season_title=task_options.get('bilibili_season_title'),
                        translate_title=task_options.get('translate_title', False),
                        custom_tags=task_options.get('custom_tags'),
                        video_title_original=v.get('title') or '',
                        initial_skip_marker=LONG_VIDEO_SKIP_MARKER,
                    )
                    if task_id:
                        history_records.append((monitor_id, v['video_id'], v['title'], v['published_at'], task_id))
                        skipped_long_count += 1
                        dur_s = int(v.get('duration_seconds') or 0)
                        logger.info(
                            f"YouTube 监控 {playlist_id} 跳过超长视频: {v['video_id']} "
                            f"({dur_s // 60}分{dur_s % 60}秒 > {max_duration_minutes}分钟), task_id={task_id}"
                        )

                for v in videos_to_import:
                    video_url = f"https://www.youtube.com/watch?v={v['video_id']}"
                    task_id = add_task(
                        video_url,
                        upload_target=task_options.get('upload_target', 'bilibili'),
                        playlist_id=task_options.get('playlist_id', playlist_id),
                        playlist_monitor_id=task_options.get('playlist_monitor_id', monitor_id),
                        video_published_at=v['published_at'],
                        custom_description=task_options.get('custom_description', custom_description),
                        auto_upload=task_options.get('auto_upload', auto_upload),
                        bilibili_season_id=task_options.get('bilibili_season_id'),
                        bilibili_section_id=task_options.get('bilibili_section_id'),
                        bilibili_season_title=task_options.get('bilibili_season_title'),
                        translate_title=task_options.get('translate_title', False),
                        custom_tags=task_options.get('custom_tags'),
                    )
                    if task_id:
                        history_records.append((monitor_id, v['video_id'], v['title'], v['published_at'], task_id))
                        added_count += 1

                # 任务添加完成后，批量写入 history 表（仅记录本次实际入库或跳过留痕的任务，未入库的保持待导入状态）
                if history_records:
                    h_conn = get_db_connection()
                    try:
                        h_conn.executemany('''
                            INSERT OR IGNORE INTO playlist_monitor_history 
                            (monitor_id, video_id, video_title, published_at, task_id)
                            VALUES (?, ?, ?, ?, ?)
                        ''', history_records)
                        h_conn.commit()
                    finally:
                        h_conn.close()

            # 5. 更新检测状态与视频总数
            long_skip_suffix = f"，跳过 {skipped_long_count} 个超长视频(>{max_duration_minutes}分钟)" if skipped_long_count > 0 else ""
            if name_filter_pattern:
                if remaining_pending_import > 0:
                    succ_msg = (
                        f"检测完成：{source_label}共 {total_found} 个视频，名称正则命中 {matched_total_count} 个，"
                        f"发现 {total_new_candidates} 个新视频，本次导入前 {added_count} 个任务{long_skip_suffix}"
                        f"（剩余 {remaining_pending_import} 个将在后续周期自动导入）"
                    )
                else:
                    succ_msg = (
                        f"检测完成：{source_label}共 {total_found} 个视频，名称正则命中 {matched_total_count} 个，"
                        f"本次新增 {added_count} 个任务{long_skip_suffix}"
                    )
            else:
                if remaining_pending_import > 0:
                    succ_msg = (
                        f"检测完成：{source_label}共 {total_found} 个视频，发现 {total_new_candidates} 个新视频，"
                        f"本次导入前 {added_count} 个任务{long_skip_suffix}（剩余 {remaining_pending_import} 个将在后续周期自动导入）"
                    )
                else:
                    succ_msg = f"检测完成：{source_label}共 {total_found} 个视频，本次新增 {added_count} 个任务{long_skip_suffix}"
            self._record_check_status(monitor_id, 'success', succ_msg, total_videos_found=total_found)

            return {
                'success': True,
                'message': succ_msg,
                'new_tasks_count': added_count,
                'skipped_long_count': skipped_long_count,
                'total_found': total_found,
                'matched_count': matched_total_count,
                'filtered_out_count': filtered_out_count,
                'remaining_to_import': remaining_pending_import,
            }

        except Exception as e:
            logger.error(f"检测 Playlist 出错: {str(e)}", exc_info=True)
            err_msg = f"检测失败: {str(e)}"
            self._record_check_status(monitor_id, 'failed', err_msg)
            return {'success': False, 'message': err_msg, 'new_tasks_count': 0}
        finally:
            with self._check_lock:
                self._active_check_monitors.discard(monitor_id)

    def _record_check_status(self, monitor_id: int, status: str, message: str, total_videos_found: Optional[int] = None):
        """记录检测结果"""
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if total_videos_found is not None:
                cursor.execute('''
                    UPDATE playlist_monitors
                    SET last_checked_at = CURRENT_TIMESTAMP,
                        last_check_status = ?,
                        last_check_message = ?,
                        total_videos_found = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                ''', (status, message, total_videos_found, monitor_id))
            else:
                cursor.execute('''
                    UPDATE playlist_monitors
                    SET last_checked_at = CURRENT_TIMESTAMP,
                        last_check_status = ?,
                        last_check_message = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                ''', (status, message, monitor_id))
            conn.commit()
        finally:
            conn.close()

    def _run_check_async(self, monitor_id: int):
        """异步执行检测任务"""
        try:
            self.check_playlist(monitor_id, auto_add=True)
        except Exception as e:
            logger.error(f"异步检测 Playlist (ID: {monitor_id}) 异常: {str(e)}")

    def get_playlist_tasks(
        self,
        monitor_id: int,
        order: str = 'desc',
        status: Optional[str] = None,
        page: int = 1,
        per_page: int = 20
    ) -> Dict[str, Any]:
        """
        获取该 Playlist 下的所有 Task 列表，按视频发布时间 (videoPublishedAt) 倒序或顺序排序。
        
        Args:
            monitor_id: 监控ID
            order: 'desc' (视频发布时间倒序，最新在前) 或 'asc' (视频发布时间正序，最早在前)
            status: 可选状态筛选
            page: 页码，从1开始
            per_page: 每页条数
        """
        monitor = self.get_monitor(monitor_id)
        if not monitor:
            raise ValueError(f"监控不存在: ID {monitor_id}")

        playlist_id = monitor['playlist_id']
        direction = 'ASC' if str(order).lower() == 'asc' else 'DESC'
        
        page = max(1, int(page or 1))
        per_page = max(1, min(int(per_page or 20), 100))
        offset = (page - 1) * per_page

        conn = get_db_connection()
        try:
            cursor = conn.cursor()

            # 构建查询条件（严格按 playlist_monitor_id 隔离，兼容历史未带 monitor_id 的任务）
            where_clauses = ['(tasks.playlist_monitor_id = ? OR (tasks.playlist_monitor_id IS NULL AND tasks.playlist_id = ?))']
            params: List[Any] = [monitor_id, playlist_id]

            if status and status.strip():
                where_clauses.append('tasks.status = ?')
                params.append(status.strip())

            where_sql = ' AND '.join(where_clauses)

            # 查询总数
            cursor.execute(f"SELECT COUNT(*) FROM tasks WHERE {where_sql}", params)
            total = cursor.fetchone()[0]

            # 分页查询：严格按 videoPublishedAt 排序
            query_sql = f"""
                SELECT tasks.*, 
                       COALESCE(tasks.video_published_at, h.published_at) AS video_published_at
                FROM tasks 
                LEFT JOIN playlist_monitor_history h 
                       ON tasks.id = h.task_id
                WHERE {where_sql} 
                ORDER BY COALESCE(tasks.video_published_at, h.published_at, tasks.created_at) {direction} 
                LIMIT ? OFFSET ?
            """
            cursor.execute(query_sql, params + [per_page, offset])
            rows = cursor.fetchall()
            tasks = []
            for r in rows:
                item = dict(r)
                item['videoPublishedAt'] = item.get('video_published_at')
                tasks.append(item)

            total_pages = (total + per_page - 1) // per_page if total > 0 else 0

            return {
                'tasks': tasks,
                'total': total,
                'page': page,
                'per_page': per_page,
                'total_pages': total_pages,
                'order': 'asc' if direction == 'ASC' else 'desc',
                'status_filter': status,
                'monitor': {
                    'id': monitor['id'],
                    'title': monitor['title'],
                    'playlist_id': monitor['playlist_id'],
                    'source_type': monitor.get('source_type') or 'playlist',
                    'source_input': monitor.get('source_input') or monitor['playlist_id'],
                    'channel_id': monitor.get('channel_id'),
                    'name_filter_pattern': monitor.get('name_filter_pattern'),
                    'name_filter_case_sensitive': bool(monitor.get('name_filter_case_sensitive', 0)),
                    'max_concurrency': monitor['max_concurrency'],
                    'check_interval_minutes': monitor['check_interval_minutes'],
                    'task_interval_minutes': monitor.get('task_interval_minutes', 15),
                    'max_import_per_check': monitor.get('max_import_per_check', 10),
                    'import_order': monitor.get('import_order', 'asc'),
                    'max_duration_minutes': _normalize_max_duration_minutes(monitor.get('max_duration_minutes')),
                    'last_task_completed_at': monitor.get('last_task_completed_at'),
                },
                'stats': monitor.get('task_stats', {}),
            }
        finally:
            conn.close()

    # ---------------- 调度器管理 ----------------
    def _register_job(self, monitor_id: int, interval_minutes: int):
        """向调度器注册或更新定时轮询作业"""
        job_id = f"playlist_monitor_{monitor_id}"
        interval = max(5, int(interval_minutes or 30))
        try:
            self.scheduler.add_job(
                func=self._run_check_async,
                args=[monitor_id],
                trigger=IntervalTrigger(minutes=interval),
                id=job_id,
                name=f"Playlist Monitor {monitor_id}",
                replace_existing=True
            )
            logger.info(f"已注册 Playlist 定时监控作业: ID {monitor_id}, 间隔: {interval} 分钟")
        except Exception as e:
            logger.error(f"注册 Playlist 定时作业失败: {str(e)}")

    def _remove_job(self, monitor_id: int):
        """移除指定监控作业"""
        job_id = f"playlist_monitor_{monitor_id}"
        try:
            if self.scheduler.get_job(job_id):
                self.scheduler.remove_job(job_id)
                logger.info(f"已注销 Playlist 定时监控作业: ID {monitor_id}")
        except Exception as e:
            logger.debug(f"注销 Playlist 调度作业失败（可能未存在）: {str(e)}")

    def start(self):
        """启动后台调度器并载入所有已启用的监控配置"""
        if self._scheduler_running:
            return
        try:
            if not self.scheduler.running:
                self.scheduler.start()
            self._scheduler_running = True
            logger.info("Playlist 监控调度器已启动")

            monitors = self.get_monitors()
            for m in monitors:
                if m.get('enabled'):
                    self._register_job(m['id'], m['check_interval_minutes'])
        except Exception as e:
            logger.error(f"启动 Playlist 监控调度器失败: {str(e)}")

    def stop(self):
        """关闭调度器"""
        if self._scheduler_running:
            try:
                self.scheduler.shutdown(wait=False)
                self._scheduler_running = False
                logger.info("Playlist 监控调度器已关闭")
            except Exception as e:
                logger.error(f"关闭 Playlist 调度器异常: {str(e)}")


# 全局单例
playlist_monitor_manager = PlaylistMonitorManager()


def get_playlist_max_concurrency(monitor_id: Optional[int] = None, playlist_id: Optional[str] = None) -> int:
    """
    供任务调度器查询指定 Playlist 的最大并发配置。
    若未找到，默认返回 1。
    """
    try:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if monitor_id:
                cursor.execute('SELECT max_concurrency FROM playlist_monitors WHERE id = ?', (monitor_id,))
            elif playlist_id:
                cursor.execute('SELECT max_concurrency FROM playlist_monitors WHERE playlist_id = ?', (playlist_id,))
            else:
                return 1
            row = cursor.fetchone()
            if row and row[0] is not None:
                return max(1, int(row[0]))
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"查询 playlist 并发限制失败: {e}")
    return 1


def update_playlist_last_task_completed(monitor_id: Optional[int] = None, playlist_id: Optional[str] = None):
    """
    当属于该播放列表的任务完成时调用，记录任务完成时间（用于防风控任务执行间隔计算）
    """
    if not monitor_id and not playlist_id:
        return
    try:
        now_str = datetime.now().strftime('%Y-%m-%d %H:%M:%S')
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if monitor_id:
                cursor.execute('''
                    UPDATE playlist_monitors
                    SET last_task_completed_at = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE id = ?
                ''', (now_str, monitor_id))
            elif playlist_id:
                cursor.execute('''
                    UPDATE playlist_monitors
                    SET last_task_completed_at = ?,
                        updated_at = CURRENT_TIMESTAMP
                    WHERE playlist_id = ?
                ''', (now_str, playlist_id))
            conn.commit()
            logger.info(f"已更新播放列表 (monitor_id={monitor_id}, playlist_id={playlist_id}) 的最后任务完成时间为: {now_str}")
        finally:
            conn.close()
    except Exception as e:
        logger.warning(f"更新播放列表最后任务完成时间失败: {e}")


def get_playlist_interval_cooling_info(monitor_id: Optional[int] = None, playlist_id: Optional[str] = None) -> Tuple[bool, int]:
    """
    检查指定播放列表是否处于防风控任务执行间隔冷却中。
    返回 (is_cooling, remaining_seconds)。
    若处于冷却期，is_cooling 为 True，remaining_seconds 为剩余秒数。
    """
    if not monitor_id and not playlist_id:
        return False, 0

    try:
        conn = get_db_connection()
        try:
            cursor = conn.cursor()
            if monitor_id:
                cursor.execute('''
                    SELECT id, playlist_id, task_interval_minutes, last_task_completed_at 
                    FROM playlist_monitors WHERE id = ?
                ''', (monitor_id,))
            else:
                cursor.execute('''
                    SELECT id, playlist_id, task_interval_minutes, last_task_completed_at 
                    FROM playlist_monitors WHERE playlist_id = ?
                ''', (playlist_id,))
            row = cursor.fetchone()
            if not row:
                return False, 0

            m_id, p_id, interval_minutes, last_completed_str = row[0], row[1], row[2], row[3]
            interval_min = int(interval_minutes) if interval_minutes is not None else 15
            if interval_min <= 0:
                return False, 0

            # 若 last_task_completed_at 字段暂无记录，兜底查询该播放列表已完成任务的最大更新时间
            last_dt = None
            if last_completed_str:
                try:
                    last_clean = str(last_completed_str).replace('T', ' ').split('.')[0]
                    last_dt = datetime.strptime(last_clean, '%Y-%m-%d %H:%M:%S')
                except Exception:
                    pass

            if not last_dt:
                cursor.execute('''
                    SELECT MAX(updated_at) FROM tasks 
                    WHERE (playlist_monitor_id = ? OR (playlist_monitor_id IS NULL AND playlist_id = ?))
                      AND status = 'completed'
                      AND COALESCE(bilibili_upload_response, '') NOT IN (?, ?)
                      AND COALESCE(acfun_upload_response, '') NOT IN (?, ?)
                ''', (
                    m_id,
                    p_id,
                    MEMBERS_ONLY_SKIP_MARKER,
                    LONG_VIDEO_SKIP_MARKER,
                    MEMBERS_ONLY_SKIP_MARKER,
                    LONG_VIDEO_SKIP_MARKER,
                ))
                t_row = cursor.fetchone()
                if t_row and t_row[0]:
                    try:
                        t_clean = str(t_row[0]).replace('T', ' ').split('.')[0]
                        last_dt = datetime.strptime(t_clean, '%Y-%m-%d %H:%M:%S')
                    except Exception:
                        pass

            if not last_dt:
                return False, 0

            now = datetime.now()
            elapsed_seconds = (now - last_dt).total_seconds()
            if elapsed_seconds < 0:
                elapsed_seconds = 0

            cooling_needed = interval_min * 60
            if elapsed_seconds < cooling_needed:
                remaining_seconds = int(cooling_needed - elapsed_seconds)
                return True, remaining_seconds

            return False, 0
        finally:
            conn.close()
    except Exception as e:
        logger.debug(f"查询播放列表任务间隔冷却信息失败: {e}")
        return False, 0


def apply_title_replacement(title_input: str, title_pattern: Optional[str], title_template: Optional[str]) -> Optional[str]:
    """
    根据正则匹配模式和替换模板，对视频标题进行格式化替换。

    Args:
        title_input: 待替换的标题（原始标题或翻译后的标题）
        title_pattern: 正则匹配模式（可包含捕获组）。
            若为空或未提供，则默认为全匹配模式（整个标题作为捕获组 1，即 {1} 等于标题全文）。
        title_template: 替换模板，支持 Python re.sub 反向引用语法：
            - \\1, \\2 ... 引用正则捕获组
            - 也支持 {1}, {2} ... 的简写形式（内部自动转换为 \\1, \\2）

    Returns:
        替换后的新标题，若正则不匹配或参数缺失则返回 None
    """
    if not title_input or not title_template:
        return None

    clean_template = str(title_template).strip()
    if not clean_template:
        return None

    clean_pattern = str(title_pattern or '').strip()

    try:
        if not clean_pattern:
            # 正则为空时为全匹配模式，整个标题作为捕获组 1（即 {1} 等于标题全文）
            pattern = re.compile(r'^(.*)$', re.DOTALL)
        else:
            pattern = re.compile(clean_pattern)

        match = pattern.search(title_input)
        if not match:
            return None

        # 将模板中的 {n} 简写形式转换为 re.sub 的 \n 反向引用
        # 例如: "跟着《动物庄园》学英语｜深度精听第 {1} 集" -> "跟着《动物庄园》学英语｜深度精听第 \\1 集"
        def _convert_template(tmpl: str) -> str:
            return re.sub(r'\{(\d+)\}', r'\\\1', tmpl)

        converted_template = _convert_template(clean_template)
        result = match.expand(converted_template)
        return result.strip() if result else None
    except Exception as e:
        logger.warning(f"标题替换执行失败 (pattern={title_pattern}, template={title_template}): {e}")
        return None

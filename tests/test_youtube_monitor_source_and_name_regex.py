#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
单元测试：YouTube 监控（支持播放列表与频道、同源多规则隔离）与视频名称正则匹配过滤
"""

import os
import sys
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from modules.task_manager import (
    init_db,
    get_db_connection,
    add_task,
    has_failed_tasks_in_playlist,
    get_global_task_processor,
)
from modules.playlist_monitor import (
    parse_youtube_source,
    match_video_name_filter,
    playlist_monitor_manager,
)
import app as flask_app_module


class TestYouTubeMonitorSourceAndNameRegex(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def _cleanup_playlist(self, playlist_id: str):
        with get_db_connection() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT id FROM playlist_monitors WHERE playlist_id = ?", (playlist_id,))
            m_ids = [r[0] for r in cursor.fetchall()]
            for mid in m_ids:
                cursor.execute("DELETE FROM playlist_monitor_history WHERE monitor_id = ?", (mid,))
                cursor.execute("DELETE FROM tasks WHERE playlist_monitor_id = ?", (mid,))
            cursor.execute("DELETE FROM tasks WHERE playlist_id = ?", (playlist_id,))
            cursor.execute("DELETE FROM playlist_monitors WHERE playlist_id = ?", (playlist_id,))
            conn.commit()

    def test_01_parse_youtube_source(self):
        """测试同时解析 YouTube 播放列表与频道的各类链接及 ID"""
        # 播放列表类
        p1 = parse_youtube_source("https://www.youtube.com/playlist?list=PLbpi6ZahtOH6Blw3RGY3973uEI836_QvB")
        self.assertEqual(p1['source_type'], 'playlist')
        self.assertEqual(p1['playlist_id'], 'PLbpi6ZahtOH6Blw3RGY3973uEI836_QvB')

        p2 = parse_youtube_source("https://www.youtube.com/watch?v=abc123&list=PLTest123456")
        self.assertEqual(p2['source_type'], 'playlist')
        self.assertEqual(p2['playlist_id'], 'PLTest123456')

        p3 = parse_youtube_source("PL_Pure_ID_12345")
        self.assertEqual(p3['source_type'], 'playlist')
        self.assertEqual(p3['playlist_id'], 'PL_Pure_ID_12345')

        # 频道类：@handle 链接（含 /videos 子路径）
        c1 = parse_youtube_source("https://www.youtube.com/@BBC_Learning_English/videos")
        self.assertEqual(c1['source_type'], 'channel')
        self.assertEqual(c1['handle'], '@BBC_Learning_English')

        # 纯 @handle
        c2 = parse_youtube_source("@MrBeast")
        self.assertEqual(c2['source_type'], 'channel')
        self.assertEqual(c2['handle'], '@MrBeast')

        # 频道 URL /channel/UC...
        uc_id = "UC1234567890abcdefghijkl"  # 24位标准频道ID
        c3 = parse_youtube_source(f"https://www.youtube.com/channel/{uc_id}/videos")
        self.assertEqual(c3['source_type'], 'channel')
        self.assertEqual(c3['channel_id'], uc_id)

        # 纯 UC... 频道 ID
        c4 = parse_youtube_source(uc_id)
        self.assertEqual(c4['source_type'], 'channel')
        self.assertEqual(c4['channel_id'], uc_id)

        # /user/ 和 /c/ 链接
        c5 = parse_youtube_source("https://www.youtube.com/user/TEDtalksDirector")
        self.assertEqual(c5['source_type'], 'channel')
        self.assertEqual(c5['username'], 'TEDtalksDirector')

        c6 = parse_youtube_source("youtube.com/c/Veritasium/videos")
        self.assertEqual(c6['source_type'], 'channel')
        self.assertEqual(c6['custom_name'], 'Veritasium')

        # 无效输入
        self.assertIsNone(parse_youtube_source(""))
        self.assertIsNone(parse_youtube_source("invalid"))
        self.assertIsNone(parse_youtube_source("https://example.com/not-youtube"))

    def test_02_match_video_name_filter(self):
        """测试视频名称正则匹配与大小写开关"""
        # 留空默认全匹配
        self.assertTrue(match_video_name_filter("Anything Here", None, False))
        self.assertTrue(match_video_name_filter("Anything Here", "", True))

        # 默认忽略大小写
        self.assertTrue(match_video_name_filter("Animal Farm Part 01", r"animal farm", False))
        self.assertFalse(match_video_name_filter("Daily News Briefing", r"animal farm", False))

        # 手动开启区分大小写
        self.assertFalse(match_video_name_filter("Animal Farm Part 01", r"animal farm", True))
        self.assertTrue(match_video_name_filter("Animal Farm Part 01", r"Animal Farm", True))

    @patch.object(playlist_monitor_manager, '_run_check_async')
    @patch.object(playlist_monitor_manager, 'fetch_channel_details')
    @patch.object(playlist_monitor_manager, '_get_youtube_client')
    def test_03_channel_monitor_name_regex_filter_and_recheck(
        self, mock_get_client, mock_fetch_channel, mock_run_async
    ):
        """测试频道监控、名称正则过滤（默认忽略大小写 & 区分大小写）、不匹配不写历史且改正则后可补抓"""
        uploads_pid = "UU_Channel_Filter_Test_01"
        self._cleanup_playlist(uploads_pid)

        mock_fetch_channel.return_value = {
            'source_type': 'channel',
            'playlist_id': uploads_pid,
            'channel_id': 'UC_Channel_Filter_Test01',
            'source_input': '@EnglishChannel',
            'title': 'English Learning Channel',
            'description': 'Desc',
            'channel_title': 'English Learning Channel',
            'thumbnail_url': 'https://img.example.com/ch.jpg',
            'item_count': 5,
        }

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client
        mock_items = [
            {
                'snippet': {'title': 'Animal Farm Episode 1', 'publishedAt': '2025-01-01T00:00:00Z'},
                'contentDetails': {'videoId': 'vid_af_1', 'videoPublishedAt': '2025-01-01T00:00:00Z'},
            },
            {
                'snippet': {'title': 'Daily Vlog #10', 'publishedAt': '2025-01-02T00:00:00Z'},
                'contentDetails': {'videoId': 'vid_vlog_1', 'videoPublishedAt': '2025-01-02T00:00:00Z'},
            },
            {
                'snippet': {'title': 'animal farm Episode 2', 'publishedAt': '2025-01-03T00:00:00Z'},
                'contentDetails': {'videoId': 'vid_af_2', 'videoPublishedAt': '2025-01-03T00:00:00Z'},
            },
            {
                'snippet': {'title': 'ANIMAL FARM Episode 3', 'publishedAt': '2025-01-04T00:00:00Z'},
                'contentDetails': {'videoId': 'vid_af_3', 'videoPublishedAt': '2025-01-04T00:00:00Z'},
            },
            {
                'snippet': {'title': 'BBC News Review', 'publishedAt': '2025-01-05T00:00:00Z'},
                'contentDetails': {'videoId': 'vid_news_1', 'videoPublishedAt': '2025-01-05T00:00:00Z'},
            },
        ]
        mock_req = MagicMock()
        mock_req.execute.return_value = {'items': mock_items, 'nextPageToken': None}
        mock_client.playlistItems().list.return_value = mock_req

        # 1. 创建频道监控，配置正则 'animal farm'，默认忽略大小写，单次导入上限 2
        mon = playlist_monitor_manager.create_monitor(
            playlist_id_input="https://www.youtube.com/@EnglishChannel/videos",
            max_import_per_check=2,
            import_order='asc',
            name_filter_pattern=r"animal farm",
            name_filter_case_sensitive=False,
            custom_title="动物庄园系列",
        )
        self.assertEqual(mon['source_type'], 'channel')
        self.assertEqual(mon['playlist_id'], uploads_pid)
        self.assertEqual(mon['name_filter_pattern'], 'animal farm')
        self.assertFalse(bool(mon['name_filter_case_sensitive']))

        # 首次检测：3 个匹配视频，单次上限 2，应导入最旧的 2 个（vid_af_1, vid_af_2），跳过 2 个不匹配视频
        res1 = playlist_monitor_manager.check_playlist(mon['id'], auto_add=True)
        self.assertTrue(res1['success'])
        self.assertEqual(res1['matched_count'], 3)
        self.assertEqual(res1['filtered_out_count'], 2)
        self.assertEqual(res1['new_tasks_count'], 2)
        self.assertEqual(res1['remaining_to_import'], 1)

        tasks1 = playlist_monitor_manager.get_playlist_tasks(mon['id'], order='asc')['tasks']
        urls1 = [t['youtube_url'] for t in tasks1]
        self.assertEqual(urls1, [
            "https://www.youtube.com/watch?v=vid_af_1",
            "https://www.youtube.com/watch?v=vid_af_2",
        ])

        # 验证不匹配的视频未写入 history
        with get_db_connection() as conn:
            cur = conn.execute(
                "SELECT video_id FROM playlist_monitor_history WHERE monitor_id = ?",
                (mon['id'],),
            )
            hist_ids = {r[0] for r in cur.fetchall()}
        self.assertEqual(hist_ids, {'vid_af_1', 'vid_af_2'})

        # 2. 开启区分大小写并把正则改为精确匹配 'ANIMAL FARM'，再次检测应仅抓 vid_af_3
        playlist_monitor_manager.update_monitor(mon['id'], {
            'name_filter_pattern': r'ANIMAL FARM',
            'name_filter_case_sensitive': True,
        })
        res2 = playlist_monitor_manager.check_playlist(mon['id'], auto_add=True)
        self.assertTrue(res2['success'])
        self.assertEqual(res2['new_tasks_count'], 1)

        # 3. 再次修改正则为 'BBC News'，之前被跳过的 vid_news_1 应能被补抓
        playlist_monitor_manager.update_monitor(mon['id'], {
            'name_filter_pattern': r'BBC News',
            'name_filter_case_sensitive': False,
        })
        res3 = playlist_monitor_manager.check_playlist(mon['id'], auto_add=True)
        self.assertTrue(res3['success'])
        self.assertEqual(res3['new_tasks_count'], 1)

        tasks_all = playlist_monitor_manager.get_playlist_tasks(mon['id'], order='asc')['tasks']
        self.assertEqual(len(tasks_all), 4)
        self.assertIn("https://www.youtube.com/watch?v=vid_news_1", [t['youtube_url'] for t in tasks_all])

        self._cleanup_playlist(uploads_pid)

    @patch.object(playlist_monitor_manager, '_run_check_async')
    @patch.object(playlist_monitor_manager, 'fetch_channel_details')
    def test_04_same_source_multiple_monitors_and_isolation(self, mock_fetch_channel, mock_run_async):
        """测试同一监控源允许创建多条不同名称正则规则，且任务统计、失败阻塞、并发控制相互隔离"""
        uploads_pid = "UU_Multi_Rule_Isolation_01"
        self._cleanup_playlist(uploads_pid)

        mock_fetch_channel.return_value = {
            'source_type': 'channel',
            'playlist_id': uploads_pid,
            'channel_id': 'UC_Multi_Rule_Isolation1',
            'source_input': '@SharedChannel',
            'title': 'Shared Channel',
            'description': '',
            'channel_title': 'Shared Channel',
            'thumbnail_url': '',
            'item_count': 20,
        }

        # 同源创建两条不同正则的监控
        mon_a = playlist_monitor_manager.create_monitor(
            playlist_id_input="@SharedChannel",
            max_concurrency=1,
            name_filter_pattern=r"Series A",
            custom_title="频道-系列A",
        )
        mon_b = playlist_monitor_manager.create_monitor(
            playlist_id_input="@SharedChannel",
            max_concurrency=1,
            name_filter_pattern=r"Series B",
            custom_title="频道-系列B",
        )
        self.assertNotEqual(mon_a['id'], mon_b['id'])

        # 重复创建完全相同（同源 + 同正则 + 同大小写设置）应报错
        with self.assertRaises(ValueError):
            playlist_monitor_manager.create_monitor(
                playlist_id_input="@SharedChannel",
                name_filter_pattern=r"Series A",
                name_filter_case_sensitive=False,
            )

        # 同正则但开启区分大小写允许共存
        mon_a_cs = playlist_monitor_manager.create_monitor(
            playlist_id_input="@SharedChannel",
            name_filter_pattern=r"Series A",
            name_filter_case_sensitive=True,
            custom_title="频道-系列A(区分大小写)",
        )
        self.assertNotEqual(mon_a_cs['id'], mon_a['id'])

        # 分别为 mon_a 和 mon_b 添加任务
        t_a1 = add_task("https://www.youtube.com/watch?v=iso_a1", playlist_id=uploads_pid, playlist_monitor_id=mon_a['id'])
        t_a2 = add_task("https://www.youtube.com/watch?v=iso_a2", playlist_id=uploads_pid, playlist_monitor_id=mon_a['id'])
        t_b1 = add_task("https://www.youtube.com/watch?v=iso_b1", playlist_id=uploads_pid, playlist_monitor_id=mon_b['id'])

        # 验证任务列表与统计严格隔离
        self.assertEqual(playlist_monitor_manager.get_playlist_tasks(mon_a['id'])['total'], 2)
        self.assertEqual(playlist_monitor_manager.get_playlist_tasks(mon_b['id'])['total'], 1)
        self.assertEqual(playlist_monitor_manager.get_monitor(mon_a['id'])['task_stats']['total'], 2)
        self.assertEqual(playlist_monitor_manager.get_monitor(mon_b['id'])['task_stats']['total'], 1)

        # 让 mon_a 的 t_a1 处于 failed 状态：应阻塞 mon_a 的 t_a2，但不能阻塞 mon_b 的 t_b1
        with get_db_connection() as conn:
            conn.execute("UPDATE tasks SET status = 'failed' WHERE id = ?", (t_a1,))
            conn.commit()

        has_fail_a, _ = has_failed_tasks_in_playlist(monitor_id=mon_a['id'], playlist_id=uploads_pid, exclude_task_id=t_a2)
        has_fail_b, _ = has_failed_tasks_in_playlist(monitor_id=mon_b['id'], playlist_id=uploads_pid, exclude_task_id=t_b1)
        self.assertTrue(has_fail_a)
        self.assertFalse(has_fail_b)

        # 先初始化全局处理器（避免初始化断点续跑将刚设定的运行态重置为 pending）
        processor = get_global_task_processor({})

        # 让 mon_a 的 t_a1 处于运行中状态：应拦截 mon_a 的 t_a2，但不阻塞 mon_b 的 t_b1
        with get_db_connection() as conn:
            conn.execute("UPDATE tasks SET status = 'fetching_info' WHERE id = ?", (t_a1,))
            conn.commit()

        self.assertIsNone(processor.schedule_task(t_a2))

        with patch.object(processor, 'process_task', return_value=None):
            job_b1 = processor.schedule_task(t_b1)
            self.assertIsNotNone(job_b1, "同一监控源的另一条监控规则不应受其他规则的并发上限阻塞")

        self._cleanup_playlist(uploads_pid)

    @patch.object(playlist_monitor_manager, '_run_check_async')
    @patch.object(playlist_monitor_manager, 'fetch_channel_details')
    def test_05_restful_api_preview_create_and_update(self, mock_fetch_channel, mock_run_async):
        """测试 RESTful API 预览频道、创建带名称正则与大小写开关的监控、校验非法正则"""
        uploads_pid = "UU_API_Channel_Test_01"
        self._cleanup_playlist(uploads_pid)

        mock_fetch_channel.return_value = {
            'source_type': 'channel',
            'playlist_id': uploads_pid,
            'channel_id': 'UC_API_Channel_Test_01',
            'source_input': '@ApiChannel',
            'title': 'API Channel Title',
            'description': '',
            'channel_title': 'API Channel Title',
            'thumbnail_url': 'https://img.example.com/a.jpg',
            'item_count': 42,
        }

        app = flask_app_module.app
        app.config['TESTING'] = True
        client = app.test_client()
        with client.session_transaction() as sess:
            sess['logged_in'] = True

        # 1. 预览频道
        prev_resp = client.post('/api/playlist-monitors/preview', json={
            'source_input': 'https://www.youtube.com/@ApiChannel'
        })
        self.assertEqual(prev_resp.status_code, 200)
        prev_data = prev_resp.get_json()
        self.assertTrue(prev_data['success'])
        self.assertEqual(prev_data['preview']['source_type'], 'channel')
        self.assertEqual(prev_data['preview']['playlist_id'], uploads_pid)

        # 2. 非法正则应返回 400
        bad_resp = client.post('/api/playlist-monitors', json={
            'source_input': '@ApiChannel',
            'name_filter_pattern': '[unclosed',
        })
        self.assertEqual(bad_resp.status_code, 400)

        # 3. 正常创建带名称正则的频道监控
        create_resp = client.post('/api/playlist-monitors', json={
            'source_input': '@ApiChannel',
            'name_filter_pattern': r'Lesson\s+\d+',
            'name_filter_case_sensitive': False,
        })
        self.assertEqual(create_resp.status_code, 201)
        mon = create_resp.get_json()['monitor']
        self.assertEqual(mon['source_type'], 'channel')
        self.assertEqual(mon['name_filter_pattern'], r'Lesson\s+\d+')
        self.assertFalse(bool(mon['name_filter_case_sensitive']))

        # 4. 更新名称正则与区分大小写开关
        put_resp = client.put(f"/api/playlist-monitors/{mon['id']}", json={
            'name_filter_pattern': r'EP\d+',
            'name_filter_case_sensitive': True,
        })
        self.assertEqual(put_resp.status_code, 200)
        updated = put_resp.get_json()['monitor']
        self.assertEqual(updated['name_filter_pattern'], r'EP\d+')
        self.assertTrue(bool(updated['name_filter_case_sensitive']))

        self._cleanup_playlist(uploads_pid)

    def test_06_migrate_remove_unique_constraint(self):
        """测试旧版带 playlist_id UNIQUE 约束的表可平滑迁移并保留数据与历史记录"""
        with tempfile.NamedTemporaryFile(suffix='.db', delete=False) as tmp:
            tmp_db = tmp.name

        try:
            conn = sqlite3.connect(tmp_db)
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute('''
                CREATE TABLE playlist_monitors (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    playlist_id TEXT NOT NULL UNIQUE,
                    title TEXT,
                    source_type TEXT DEFAULT 'playlist',
                    source_input TEXT,
                    channel_id TEXT,
                    name_filter_pattern TEXT,
                    name_filter_case_sensitive BOOLEAN DEFAULT 0
                )
            ''')
            conn.execute('''
                CREATE TABLE playlist_monitor_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    monitor_id INTEGER NOT NULL,
                    video_id TEXT NOT NULL,
                    FOREIGN KEY(monitor_id) REFERENCES playlist_monitors(id) ON DELETE CASCADE
                )
            ''')
            conn.execute("INSERT INTO playlist_monitors (playlist_id, title) VALUES ('PL_OLD_1', 'Old Title')")
            conn.execute("INSERT INTO playlist_monitor_history (monitor_id, video_id) VALUES (1, 'vid_old_1')")
            conn.commit()

            # 执行迁移
            playlist_monitor_manager._migrate_remove_playlist_id_unique_constraint(conn)

            # 验证旧数据与历史记录均完好保留，且可以插入同 playlist_id 的第二条监控
            cur = conn.execute("SELECT COUNT(*) FROM playlist_monitor_history")
            self.assertEqual(cur.fetchone()[0], 1)

            conn.execute(
                "INSERT INTO playlist_monitors (playlist_id, title, name_filter_pattern) VALUES ('PL_OLD_1', 'Rule 2', 'Part 2')"
            )
            conn.commit()
            cur2 = conn.execute("SELECT COUNT(*) FROM playlist_monitors WHERE playlist_id = 'PL_OLD_1'")
            self.assertEqual(cur2.fetchone()[0], 2)
            conn.close()
        finally:
            if os.path.exists(tmp_db):
                os.remove(tmp_db)


if __name__ == '__main__':
    unittest.main()

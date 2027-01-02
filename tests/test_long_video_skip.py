#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
单元测试：YouTube 监控长视频跳过（默认 90 分钟，支持配置，与 members-only 对齐处理）
"""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from modules.task_manager import (
    TaskProcessor,
    TASK_STATES,
    LONG_VIDEO_SKIP_MARKER,
    init_db,
    get_db_connection,
    add_task,
    get_task,
    update_task,
    delete_task,
    start_task,
    mark_task_long_video_skipped,
    is_long_video_skipped_task,
    is_skipped_task,
    _build_task_notification_payload,
    PIPELINE_CHECKPOINT_FIELD,
    PIPELINE_STAGE_FETCH_INFO,
    PIPELINE_STAGE_UPLOAD_TO_ACFUN,
)
from modules.playlist_monitor import (
    DEFAULT_MAX_DURATION_MINUTES,
    parse_iso8601_duration,
    playlist_monitor_manager,
    get_playlist_interval_cooling_info,
)
from modules.notifications import (
    build_notification_message,
    NotificationEvent,
    EVENT_TASK_COMPLETED,
)


def _cleanup_playlist(playlist_id: str):
    with get_db_connection() as conn:
        cursor = conn.cursor()
        cursor.execute("SELECT id FROM playlist_monitors WHERE playlist_id = ?", (playlist_id,))
        monitor_ids = [r[0] for r in cursor.fetchall()]
        for mid in monitor_ids:
            cursor.execute("DELETE FROM playlist_monitor_history WHERE monitor_id = ?", (mid,))
            cursor.execute("DELETE FROM tasks WHERE playlist_monitor_id = ?", (mid,))
        cursor.execute("DELETE FROM tasks WHERE playlist_id = ?", (playlist_id,))
        cursor.execute("DELETE FROM playlist_monitors WHERE playlist_id = ?", (playlist_id,))
        conn.commit()


class TestIso8601DurationParsing(unittest.TestCase):
    def test_parse_iso8601_duration(self):
        self.assertEqual(parse_iso8601_duration("PT45S"), 45)
        self.assertEqual(parse_iso8601_duration("PT90M"), 5400)
        self.assertEqual(parse_iso8601_duration("PT1H30M"), 5400)
        self.assertEqual(parse_iso8601_duration("PT1H30M1S"), 5401)
        self.assertEqual(parse_iso8601_duration("P1DT2H3M4S"), 86400 + 7200 + 180 + 4)
        self.assertEqual(parse_iso8601_duration("P0D"), 0)
        self.assertEqual(parse_iso8601_duration("PT0S"), 0)
        self.assertEqual(parse_iso8601_duration(""), 0)
        self.assertEqual(parse_iso8601_duration(None), 0)
        self.assertEqual(parse_iso8601_duration("invalid"), 0)


class TestLongVideoMonitorConfigAndCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        self.test_playlists = []

    def tearDown(self):
        for pid in self.test_playlists:
            _cleanup_playlist(pid)

    @patch.object(playlist_monitor_manager, 'fetch_playlist_details', side_effect=RuntimeError("mock offline"))
    @patch.object(playlist_monitor_manager, '_run_check_async')
    def test_monitor_default_and_update_max_duration_minutes(self, mock_run_async, mock_fetch_details):
        pid = "PL_LongVideo_Config_Test_01"
        self.test_playlists.append(pid)
        _cleanup_playlist(pid)

        mon = playlist_monitor_manager.create_monitor(
            playlist_id_input=pid,
            custom_title="默认90分钟测试",
        )
        self.assertEqual(mon['max_duration_minutes'], DEFAULT_MAX_DURATION_MINUTES)
        self.assertEqual(mon['max_duration_minutes'], 90)

        # 更新为 0（不限制）
        updated_zero = playlist_monitor_manager.update_monitor(mon['id'], {'max_duration_minutes': 0})
        self.assertEqual(updated_zero['max_duration_minutes'], 0)

        # 更新为 45 分钟
        updated_45 = playlist_monitor_manager.update_monitor(mon['id'], {'max_duration_minutes': 45})
        self.assertEqual(updated_45['max_duration_minutes'], 45)

        # 非法负数校验
        with self.assertRaises(ValueError):
            playlist_monitor_manager.update_monitor(mon['id'], {'max_duration_minutes': -5})

        with self.assertRaises(ValueError):
            playlist_monitor_manager.create_monitor(
                playlist_id_input="PL_LongVideo_Config_Invalid",
                max_duration_minutes=-1,
            )

    @patch.object(playlist_monitor_manager, 'fetch_playlist_details', side_effect=RuntimeError("mock offline"))
    @patch.object(playlist_monitor_manager, '_run_check_async')
    @patch.object(playlist_monitor_manager, '_get_youtube_client')
    @patch('modules.playlist_monitor.youtube_monitor._execute_with_retry')
    def test_check_playlist_skips_long_videos_before_download_and_preserves_quota(
        self, mock_execute, mock_get_client, mock_run_async, mock_fetch_details
    ):
        pid = "PL_LongVideo_Check_Test_01"
        self.test_playlists.append(pid)
        _cleanup_playlist(pid)

        mon = playlist_monitor_manager.create_monitor(
            playlist_id_input=pid,
            custom_title="长视频拦截测试",
            max_import_per_check=2,
            task_interval_minutes=15,
            max_duration_minutes=90,
        )
        monitor_id = mon['id']

        mock_client = MagicMock()
        mock_get_client.return_value = mock_client

        playlist_items_resp = {
            'items': [
                {
                    'snippet': {'title': 'Exactly 90 Min Video', 'publishedAt': '2025-01-01T00:00:00Z'},
                    'contentDetails': {'videoId': 'vid_exact_90', 'videoPublishedAt': '2025-01-01T00:00:00Z'},
                },
                {
                    'snippet': {'title': '90 Min 1 Sec Video', 'publishedAt': '2025-01-02T00:00:00Z'},
                    'contentDetails': {'videoId': 'vid_over_90_1s', 'videoPublishedAt': '2025-01-02T00:00:00Z'},
                },
                {
                    'snippet': {'title': '3 Hour Livestream Replay', 'publishedAt': '2025-01-03T00:00:00Z'},
                    'contentDetails': {'videoId': 'vid_3h', 'videoPublishedAt': '2025-01-03T00:00:00Z'},
                },
                {
                    'snippet': {'title': 'Normal 20 Min Video', 'publishedAt': '2025-01-04T00:00:00Z'},
                    'contentDetails': {'videoId': 'vid_normal_20', 'videoPublishedAt': '2025-01-04T00:00:00Z'},
                },
            ]
        }
        videos_list_resp = {
            'items': [
                {'id': 'vid_exact_90', 'contentDetails': {'duration': 'PT1H30M'}},       # 5400s -> 不跳过
                {'id': 'vid_over_90_1s', 'contentDetails': {'duration': 'PT1H30M1S'}},   # 5401s -> 跳过
                {'id': 'vid_3h', 'contentDetails': {'duration': 'PT3H'}},                # 10800s -> 跳过
                {'id': 'vid_normal_20', 'contentDetails': {'duration': 'PT20M'}},        # 1200s -> 不跳过
            ]
        }

        def _fake_execute(req, desc=''):
            if desc.startswith('playlistItems.list'):
                return playlist_items_resp
            if desc.startswith('videos.list'):
                return videos_list_resp
            return {}

        mock_execute.side_effect = _fake_execute

        res = playlist_monitor_manager.check_playlist(monitor_id, auto_add=True)
        self.assertTrue(res['success'])
        # 2 个正常视频全部导入（跳过的 2 个长视频不占用 max_import_per_check=2 配额）
        self.assertEqual(res['new_tasks_count'], 2)
        self.assertEqual(res['skipped_long_count'], 2)
        self.assertIn("跳过 2 个超长视频(>90分钟)", res['message'])

        # 检查任务列表与状态
        tasks_res = playlist_monitor_manager.get_playlist_tasks(monitor_id, order='asc', per_page=20)
        tasks_by_url = {t['youtube_url']: t for t in tasks_res['tasks']}
        self.assertEqual(len(tasks_by_url), 4)

        t_exact = tasks_by_url['https://www.youtube.com/watch?v=vid_exact_90']
        self.assertEqual(t_exact['status'], TASK_STATES['PENDING'])
        self.assertFalse(is_long_video_skipped_task(t_exact))

        t_normal = tasks_by_url['https://www.youtube.com/watch?v=vid_normal_20']
        self.assertEqual(t_normal['status'], TASK_STATES['PENDING'])

        t_over = tasks_by_url['https://www.youtube.com/watch?v=vid_over_90_1s']
        self.assertEqual(t_over['status'], TASK_STATES['COMPLETED'])
        self.assertEqual(t_over['bilibili_upload_response'], LONG_VIDEO_SKIP_MARKER)
        self.assertEqual(t_over['video_title_original'], '90 Min 1 Sec Video')
        self.assertTrue(is_long_video_skipped_task(t_over))

        t_3h = tasks_by_url['https://www.youtube.com/watch?v=vid_3h']
        self.assertEqual(t_3h['status'], TASK_STATES['COMPLETED'])
        self.assertEqual(t_3h['bilibili_upload_response'], LONG_VIDEO_SKIP_MARKER)
        self.assertEqual(t_3h['video_title_original'], '3 Hour Livestream Replay')

        # 跳过的长视频不应触发 B 站防风控冷却
        refreshed_mon = playlist_monitor_manager.get_monitor(monitor_id)
        self.assertIsNone(refreshed_mon['last_task_completed_at'])
        is_cooling, remaining = get_playlist_interval_cooling_info(monitor_id=monitor_id)
        self.assertFalse(is_cooling)
        self.assertEqual(remaining, 0)

        # 再次检测不应重复抓取已跳过的长视频
        res2 = playlist_monitor_manager.check_playlist(monitor_id, auto_add=True)
        self.assertTrue(res2['success'])
        self.assertEqual(res2['new_tasks_count'], 0)
        self.assertEqual(res2['skipped_long_count'], 0)

    @patch.object(playlist_monitor_manager, 'fetch_playlist_details', side_effect=RuntimeError("mock offline"))
    @patch.object(playlist_monitor_manager, '_run_check_async')
    @patch.object(playlist_monitor_manager, '_get_youtube_client')
    @patch('modules.playlist_monitor.youtube_monitor._execute_with_retry')
    def test_check_playlist_zero_limit_does_not_skip(
        self, mock_execute, mock_get_client, mock_run_async, mock_fetch_details
    ):
        pid = "PL_LongVideo_Unlimited_Test_01"
        self.test_playlists.append(pid)
        _cleanup_playlist(pid)

        mon = playlist_monitor_manager.create_monitor(
            playlist_id_input=pid,
            custom_title="不限制时长测试",
            max_duration_minutes=0,
        )
        monitor_id = mon['id']

        mock_get_client.return_value = MagicMock()
        mock_execute.return_value = {
            'items': [
                {
                    'snippet': {'title': '5 Hour Video', 'publishedAt': '2025-01-01T00:00:00Z'},
                    'contentDetails': {'videoId': 'vid_5h', 'videoPublishedAt': '2025-01-01T00:00:00Z'},
                }
            ]
        }

        res = playlist_monitor_manager.check_playlist(monitor_id, auto_add=True)
        self.assertTrue(res['success'])
        self.assertEqual(res['new_tasks_count'], 1)
        self.assertEqual(res['skipped_long_count'], 0)
        # max_duration_minutes=0 时不应调用 videos.list
        self.assertEqual(mock_execute.call_count, 1)

        tasks_res = playlist_monitor_manager.get_playlist_tasks(monitor_id)
        self.assertEqual(tasks_res['tasks'][0]['status'], TASK_STATES['PENDING'])

    @patch.object(playlist_monitor_manager, 'fetch_playlist_details', side_effect=RuntimeError("mock offline"))
    @patch.object(playlist_monitor_manager, '_run_check_async')
    @patch.object(playlist_monitor_manager, '_get_youtube_client')
    @patch('modules.playlist_monitor.youtube_monitor._execute_with_retry')
    def test_check_playlist_videos_api_error_gracefully_falls_back(
        self, mock_execute, mock_get_client, mock_run_async, mock_fetch_details
    ):
        pid = "PL_LongVideo_ApiFallback_Test_01"
        self.test_playlists.append(pid)
        _cleanup_playlist(pid)

        mon = playlist_monitor_manager.create_monitor(
            playlist_id_input=pid,
            custom_title="时长查询异常降级测试",
            max_duration_minutes=90,
        )
        monitor_id = mon['id']
        mock_get_client.return_value = MagicMock()

        def _fake_execute(req, desc=''):
            if desc.startswith('playlistItems.list'):
                return {
                    'items': [
                        {
                            'snippet': {'title': 'Video With API Error', 'publishedAt': '2025-01-01T00:00:00Z'},
                            'contentDetails': {'videoId': 'vid_err', 'videoPublishedAt': '2025-01-01T00:00:00Z'},
                        }
                    ]
                }
            raise RuntimeError("videos.list temporary failure")

        mock_execute.side_effect = _fake_execute

        res = playlist_monitor_manager.check_playlist(monitor_id, auto_add=True)
        self.assertTrue(res['success'])
        self.assertEqual(res['new_tasks_count'], 1)
        self.assertEqual(res['skipped_long_count'], 0)


class TestLongVideoFallbackAndRestart(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()

    def setUp(self):
        self.processor = TaskProcessor(config={
            "YOUTUBE_COOKIES_PATH": "cookies/yt_cookies.txt",
            "MAX_CONCURRENT_TASKS": 1,
            "MAX_CONCURRENT_UPLOADS": 1,
        })
        self.mock_logger = MagicMock()
        self.created_task_ids = []
        self.test_playlists = []

    def tearDown(self):
        if hasattr(self.processor, "scheduler") and self.processor.scheduler.running:
            self.processor.scheduler.shutdown(wait=False)
        for tid in self.created_task_ids:
            try:
                delete_task(tid, delete_files=False)
            except Exception:
                pass
        for pid in self.test_playlists:
            _cleanup_playlist(pid)

    @patch.object(playlist_monitor_manager, 'fetch_playlist_details', side_effect=RuntimeError("mock offline"))
    @patch.object(playlist_monitor_manager, '_run_check_async')
    def test_fetch_video_info_fallback_skips_long_video_and_allows_manual_restart(self, mock_run_async, mock_fetch_details):
        pid = "PL_LongVideo_Fallback_Test_01"
        self.test_playlists.append(pid)
        _cleanup_playlist(pid)

        mon = playlist_monitor_manager.create_monitor(
            playlist_id_input=pid,
            custom_title="执行期兜底测试",
            max_duration_minutes=90,
        )
        task_id = add_task(
            "https://www.youtube.com/watch?v=vid_fallback_long",
            upload_target="bilibili",
            playlist_id=pid,
            playlist_monitor_id=mon['id'],
        )
        self.created_task_ids.append(task_id)

        with tempfile.TemporaryDirectory() as tmpdir:
            meta_path = os.path.join(tmpdir, "metadata.json")
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({
                    "title": "Long Lecture 120m",
                    "description": "Long lecture desc",
                    "duration": 7200,  # 120 分钟 > 90 分钟
                }, f)

            fake_result = {"metadata_path": meta_path, "cover_path": ""}
            with patch.object(
                self.processor,
                "_download_video_data_with_cookie_fallback",
                return_value=(True, fake_result),
            ):
                self.processor._fetch_video_info(
                    task_id, "https://www.youtube.com/watch?v=vid_fallback_long", self.mock_logger
                )

            task = get_task(task_id)
            self.assertEqual(task["status"], TASK_STATES["COMPLETED"])
            self.assertEqual(task["bilibili_upload_response"], LONG_VIDEO_SKIP_MARKER)
            self.assertEqual(task["video_title_original"], "Long Lecture 120m")
            self.assertIsNone(task["error_message"])
            self.assertTrue(is_long_video_skipped_task(task))
            self.assertTrue(is_skipped_task(task))

            # 手动重启该长视频任务：应清除 long-video 标记并设置 ignore_duration_limit=1
            mock_proc = MagicMock()
            mock_proc.schedule_task.return_value = f"thread_{task_id}"
            with patch("modules.task_manager.get_global_task_processor", return_value=mock_proc):
                ok = start_task(task_id, config={})

            self.assertTrue(ok)
            mock_proc.schedule_task.assert_called_once_with(task_id, ignore_interval=True)

            restarted = get_task(task_id)
            self.assertEqual(restarted["status"], TASK_STATES["PENDING"])
            self.assertIsNone(restarted["bilibili_upload_response"])
            self.assertEqual(restarted["ignore_duration_limit"], 1)

            # 重启后再次执行 _fetch_video_info，不应再次被时长规则跳过
            with patch.object(
                self.processor,
                "_download_video_data_with_cookie_fallback",
                return_value=(True, fake_result),
            ):
                self.processor._fetch_video_info(
                    task_id, "https://www.youtube.com/watch?v=vid_fallback_long", self.mock_logger
                )

            after_restart_fetch = get_task(task_id)
            self.assertEqual(after_restart_fetch["status"], "info_fetched")
            self.assertIsNone(after_restart_fetch["bilibili_upload_response"])

    def test_manual_task_without_monitor_not_skipped(self):
        task_id = add_task(
            "https://www.youtube.com/watch?v=vid_manual_3h",
            upload_target="bilibili",
        )
        self.created_task_ids.append(task_id)

        with tempfile.TemporaryDirectory() as tmpdir:
            meta_path = os.path.join(tmpdir, "metadata.json")
            with open(meta_path, "w", encoding="utf-8") as f:
                json.dump({"title": "Manual 3h Video", "description": "", "duration": 10800}, f)

            with patch.object(
                self.processor,
                "_download_video_data_with_cookie_fallback",
                return_value=(True, {"metadata_path": meta_path, "cover_path": ""}),
            ):
                self.processor._fetch_video_info(
                    task_id, "https://www.youtube.com/watch?v=vid_manual_3h", self.mock_logger
                )

        task = get_task(task_id)
        self.assertEqual(task["status"], "info_fetched")
        self.assertFalse(is_long_video_skipped_task(task))

    def test_start_task_rolls_back_long_video_when_schedule_fails(self):
        task_id = add_task("https://www.youtube.com/watch?v=vid_rollback_long", upload_target="both")
        self.created_task_ids.append(task_id)

        checkpoint = json.dumps({
            "version": 1,
            "completed": [PIPELINE_STAGE_FETCH_INFO, PIPELINE_STAGE_UPLOAD_TO_ACFUN],
        })
        update_task(
            task_id,
            silent=True,
            emit_notification=False,
            **{PIPELINE_CHECKPOINT_FIELD: checkpoint},
        )
        mark_task_long_video_skipped(task_id, duration_seconds=7200, max_duration_minutes=90, emit_notification=False)

        mock_proc = MagicMock()
        mock_proc.schedule_task.return_value = None
        with patch("modules.task_manager.get_global_task_processor", return_value=mock_proc), \
             patch("modules.task_manager.emit_notification_event") as mock_notify:
            ok = start_task(task_id, config={})

        self.assertFalse(ok)
        mock_notify.assert_not_called()
        restored = get_task(task_id)
        self.assertEqual(restored["status"], TASK_STATES["COMPLETED"])
        self.assertEqual(restored["bilibili_upload_response"], LONG_VIDEO_SKIP_MARKER)
        self.assertEqual(restored["acfun_upload_response"], LONG_VIDEO_SKIP_MARKER)
        self.assertEqual(restored["ignore_duration_limit"], 0)

    def test_notification_payload_and_render_long_video(self):
        task_dict = {
            "id": "task-test-long-video",
            "youtube_url": "https://www.youtube.com/watch?v=vid_long_notify",
            "upload_target": "bilibili",
            "status": "completed",
            "video_title_original": "Two Hour Podcast",
            "bilibili_upload_response": LONG_VIDEO_SKIP_MARKER,
        }
        payload = _build_task_notification_payload(task_dict)
        self.assertTrue(payload["long_video_skipped"])
        self.assertFalse(payload["members_only"])
        self.assertFalse(payload["bilibili_uploaded"])

        event = NotificationEvent(event_type=EVENT_TASK_COMPLETED, payload=payload)
        msg = build_notification_message(event)
        self.assertIn("long-video", msg.summary)
        self.assertIn("long-video", msg.markdown)

    @patch.object(playlist_monitor_manager, 'fetch_playlist_details', side_effect=RuntimeError("mock offline"))
    @patch.object(playlist_monitor_manager, '_run_check_async')
    def test_api_endpoints_for_max_duration_and_long_video_restart(self, mock_run_async, mock_fetch_details):
        import app as web_app

        pid = "PL_LongVideo_API_Test_01"
        self.test_playlists.append(pid)
        _cleanup_playlist(pid)

        web_app.app.config["TESTING"] = True
        client = web_app.app.test_client()

        with patch("modules.config_manager.load_config", return_value={"PASSWORD_PROTECTION_ENABLED": False}), \
             patch.object(web_app, "load_config", return_value={"PASSWORD_PROTECTION_ENABLED": False}):
            # 1. 创建监控（不传 max_duration_minutes 默认 90）
            resp_create = client.post("/api/playlist-monitors", json={
                "playlist_id": pid,
                "custom_title": "API 默认时长测试",
            })
            self.assertEqual(resp_create.status_code, 201)
            created_mon = resp_create.get_json()["monitor"]
            self.assertEqual(created_mon["max_duration_minutes"], 90)

            # 2. 更新 max_duration_minutes 为 120 和 0
            resp_upd = client.put(f"/api/playlist-monitors/{created_mon['id']}", json={
                "max_duration_minutes": 120,
            })
            self.assertEqual(resp_upd.status_code, 200)
            self.assertEqual(resp_upd.get_json()["monitor"]["max_duration_minutes"], 120)

            resp_upd_zero = client.put(f"/api/playlist-monitors/{created_mon['id']}", json={
                "max_duration_minutes": 0,
            })
            self.assertEqual(resp_upd_zero.status_code, 200)
            self.assertEqual(resp_upd_zero.get_json()["monitor"]["max_duration_minutes"], 0)

            # 3. API 重启 long-video 任务
            long_task_id = add_task(
                "https://www.youtube.com/watch?v=vid_api_restart",
                upload_target="bilibili",
                playlist_id=pid,
                playlist_monitor_id=created_mon["id"],
                video_title_original="Long Video API Restart",
                initial_skip_marker=LONG_VIDEO_SKIP_MARKER,
            )
            self.created_task_ids.append(long_task_id)

            with patch.object(web_app, "start_task", return_value=True) as mock_start:
                resp_start = client.post(f"/api/tasks/{long_task_id}/start")
                self.assertEqual(resp_start.status_code, 200)
                body = resp_start.get_json()
                self.assertTrue(body["success"])
                self.assertIn("长视频", body["message"])
                mock_start.assert_called_once()

                resp_route = client.post(f"/tasks/{long_task_id}/start")
                self.assertEqual(resp_route.status_code, 302)
                self.assertEqual(mock_start.call_count, 2)


if __name__ == "__main__":
    unittest.main()

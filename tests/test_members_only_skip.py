import json
import os
import unittest
from unittest.mock import MagicMock, patch

from modules.task_manager import (
    TaskProcessor,
    TASK_STATES,
    get_task,
    add_task,
    delete_task,
    update_task,
    start_task,
    is_members_only_error,
    is_members_only_task,
    PIPELINE_CHECKPOINT_FIELD,
    PIPELINE_STAGE_FETCH_INFO,
    PIPELINE_STAGE_UPLOAD_TO_ACFUN,
)
from modules.notifications import (
    build_notification_message,
    NotificationEvent,
    EVENT_TASK_COMPLETED,
)
from modules.task_manager import _build_task_notification_payload


class MembersOnlyDetectionTests(unittest.TestCase):
    def test_members_only_indicators(self):
        cases = [
            "yt-dlp执行错误: ERROR: [youtube] od1fYxQqtM4: Join this channel to get access to members-only content like this video, and other exclusive perks.",
            "ERROR: [youtube] abc123xyz: Join this channel to get access to members-only content",
            "This video is available to this channel's members on level VIP",
            "members-only content",
            "members only",
            "join this channel to get access",
            "仅限会员观看",
            "会员专享内容",
            "这是会员专属视频",
        ]
        for msg in cases:
            with self.subTest(msg=msg):
                self.assertTrue(is_members_only_error(msg), f"应该被识别为 members-only: {msg}")

    def test_non_members_only_errors(self):
        cases = [
            "ERROR: [youtube] dQw4w9WgXcQ: Video unavailable",
            "HTTP Error 404: Not Found",
            "timed out",
            "Sign in to confirm you're not a bot",
            "Requested format is not available",
            "ffmpeg not found",
            "",
            None,
            {},
        ]
        for msg in cases:
            with self.subTest(msg=msg):
                self.assertFalse(is_members_only_error(msg), f"不应该被误判为 members-only: {msg}")


class MembersOnlyTaskProcessingTests(unittest.TestCase):
    def setUp(self):
        self.processor = TaskProcessor(config={
            "YOUTUBE_COOKIES_PATH": "cookies/yt_cookies.txt",
            "MAX_CONCURRENT_TASKS": 1,
            "MAX_CONCURRENT_UPLOADS": 1,
        })
        self.mock_logger = MagicMock()
        self.created_task_ids = []

    def tearDown(self):
        if hasattr(self.processor, "scheduler") and self.processor.scheduler.running:
            self.processor.scheduler.shutdown(wait=False)
        for tid in self.created_task_ids:
            try:
                delete_task(tid, delete_files=False)
            except Exception:
                pass

    def test_mark_task_members_only_for_bilibili(self):
        task_id = add_task("https://www.youtube.com/watch?v=od1fYxQqtM4", upload_target="bilibili")
        self.created_task_ids.append(task_id)

        self.processor._mark_task_members_only(task_id, self.mock_logger)
        task = get_task(task_id)

        self.assertEqual(task["status"], TASK_STATES["COMPLETED"])
        self.assertEqual(task["bilibili_upload_response"], "members-only")
        self.assertIsNone(task["error_message"])

    def test_mark_task_members_only_for_acfun(self):
        task_id = add_task("https://www.youtube.com/watch?v=od1fYxQqtM4", upload_target="acfun")
        self.created_task_ids.append(task_id)

        self.processor._mark_task_members_only(task_id, self.mock_logger)
        task = get_task(task_id)

        self.assertEqual(task["status"], TASK_STATES["COMPLETED"])
        self.assertEqual(task["acfun_upload_response"], "members-only")
        self.assertIsNone(task["error_message"])

    def test_mark_task_members_only_for_both(self):
        task_id = add_task("https://www.youtube.com/watch?v=od1fYxQqtM4", upload_target="both")
        self.created_task_ids.append(task_id)

        self.processor._mark_task_members_only(task_id, self.mock_logger)
        task = get_task(task_id)

        self.assertEqual(task["status"], TASK_STATES["COMPLETED"])
        self.assertEqual(task["bilibili_upload_response"], "members-only")
        self.assertEqual(task["acfun_upload_response"], "members-only")
        self.assertIsNone(task["error_message"])

    def test_download_video_file_skips_on_members_only(self):
        task_id = add_task("https://www.youtube.com/watch?v=od1fYxQqtM4", upload_target="bilibili")
        self.created_task_ids.append(task_id)

        error_msg = "yt-dlp执行错误: ERROR: [youtube] od1fYxQqtM4: Join this channel to get access to members-only content like this video, and other exclusive perks."
        with patch.object(self.processor, "_download_video_data_with_cookie_fallback", return_value=(False, error_msg)):
            self.processor._download_video_file(task_id, "https://www.youtube.com/watch?v=od1fYxQqtM4", self.mock_logger)

        task = get_task(task_id)
        self.assertEqual(task["status"], TASK_STATES["COMPLETED"])
        self.assertEqual(task["bilibili_upload_response"], "members-only")
        self.assertIsNone(task["error_message"])
        self.assertIsNone(task["upload_progress"])

    def test_fetch_video_info_skips_on_members_only(self):
        task_id = add_task("https://www.youtube.com/watch?v=od1fYxQqtM4", upload_target="bilibili")
        self.created_task_ids.append(task_id)

        error_msg = "yt-dlp执行错误: ERROR: [youtube] od1fYxQqtM4: Join this channel to get access to members-only content like this video, and other exclusive perks."
        with patch.object(self.processor, "_download_video_data_with_cookie_fallback", return_value=(False, error_msg)):
            self.processor._fetch_video_info(task_id, "https://www.youtube.com/watch?v=od1fYxQqtM4", self.mock_logger)

        task = get_task(task_id)
        self.assertEqual(task["status"], TASK_STATES["COMPLETED"])
        self.assertEqual(task["bilibili_upload_response"], "members-only")
        self.assertIsNone(task["error_message"])

    def test_cookie_fallback_no_cookie_returns_without_error_log(self):
        task_id = add_task("https://www.youtube.com/watch?v=od1fYxQqtM4", upload_target="bilibili")
        self.created_task_ids.append(task_id)

        error_msg = "yt-dlp执行错误: ERROR: [youtube] od1fYxQqtM4: Join this channel to get access to members-only content like this video, and other exclusive perks."
        with patch("modules.youtube_handler.download_video_data", return_value=(False, error_msg)), \
             patch.object(self.processor, "_get_valid_youtube_cookies_path", return_value=None):
            success, result = self.processor._download_video_data_with_cookie_fallback(
                task_id=task_id,
                youtube_url="https://www.youtube.com/watch?v=od1fYxQqtM4",
                task_logger=self.mock_logger,
            )

        self.assertFalse(success)
        self.assertTrue(is_members_only_error(result))
        # 应该记录为 info 而不是 error
        self.mock_logger.error.assert_not_called()

    def test_notification_payload_and_render_members_only(self):
        task_dict = {
            "id": "task-test-members",
            "youtube_url": "https://www.youtube.com/watch?v=od1fYxQqtM4",
            "upload_target": "bilibili",
            "status": "completed",
            "video_title_original": "Members Only Video Title",
            "bilibili_upload_response": "members-only",
        }
        payload = _build_task_notification_payload(task_dict)
        self.assertTrue(payload["members_only"])
        self.assertFalse(payload["bilibili_uploaded"])

        event = NotificationEvent(event_type=EVENT_TASK_COMPLETED, payload=payload)
        msg = build_notification_message(event)
        self.assertIn("members-only", msg.summary)
        self.assertIn("members-only", msg.markdown)


class MembersOnlyTemplateRenderingTests(unittest.TestCase):
    def setUp(self):
        import app as web_app
        self.web_app = web_app
        self.web_app.app.config['TESTING'] = True
        self.app_context = self.web_app.app.test_request_context()
        self.app_context.push()

    def tearDown(self):
        self.app_context.pop()

    def test_task_row_renders_members_only_badge(self):
        from flask import render_template
        task = {
            "id": "test-task-row-members",
            "youtube_url": "https://www.youtube.com/watch?v=od1fYxQqtM4",
            "upload_target": "bilibili",
            "status": "completed",
            "video_title_original": "Members Only Video Title",
            "video_title_translated": "会员专属视频",
            "bilibili_upload_response": "members-only",
            "acfun_upload_response": None,
            "error_message": None,
            "upload_progress": None,
            "subtitle_qc_score": None,
            "subtitle_qc_reason": None,
            "tags_generated": None,
        }
        html = render_template('partials/task_row.html', task=task, config={})
        self.assertIn("members-only", html)
        self.assertIn("badge bg-warning text-dark", html)
        self.assertIn("已完成", html)
        self.assertIn("/tasks/test-task-row-members/start", html)
        self.assertIn("members-only-restart-btn", html)

    def test_task_card_renders_members_only_badge(self):
        from flask import render_template
        task = {
            "id": "test-task-card-members",
            "youtube_url": "https://www.youtube.com/watch?v=od1fYxQqtM4",
            "upload_target": "bilibili",
            "status": "completed",
            "video_title_original": "Members Only Video Title",
            "video_title_translated": "会员专属视频",
            "bilibili_upload_response": "members-only",
            "acfun_upload_response": None,
            "error_message": None,
            "upload_progress": None,
            "subtitle_qc_score": None,
            "subtitle_qc_reason": None,
            "tags_generated": None,
        }
        html = render_template('partials/task_card.html', task=task, config={})
        self.assertIn("members-only", html)
        self.assertIn("badge bg-warning text-dark", html)
        self.assertIn("已完成", html)
        self.assertIn("/tasks/test-task-card-members/start", html)
        self.assertIn("members-only-restart-btn", html)


class MembersOnlyRestartTests(unittest.TestCase):
    def setUp(self):
        self.created_task_ids = []

    def tearDown(self):
        for tid in self.created_task_ids:
            try:
                delete_task(tid, delete_files=False)
            except Exception:
                pass

    def test_is_members_only_task(self):
        self.assertTrue(is_members_only_task({"bilibili_upload_response": "members-only"}))
        self.assertTrue(is_members_only_task({"acfun_upload_response": "members-only"}))
        self.assertFalse(is_members_only_task({"bilibili_upload_response": '{"bvid": "BV1xx"}'}))
        self.assertFalse(is_members_only_task({"status": "completed"}))
        self.assertFalse(is_members_only_task(None))

    def test_start_task_restarts_members_only_and_clears_state(self):
        task_id = add_task("https://www.youtube.com/watch?v=od1fYxQqtM4", upload_target="both")
        self.created_task_ids.append(task_id)

        checkpoint = json.dumps({
            "version": 1,
            "completed": [PIPELINE_STAGE_FETCH_INFO, PIPELINE_STAGE_UPLOAD_TO_ACFUN],
        })
        update_task(
            task_id,
            silent=True,
            emit_notification=False,
            status=TASK_STATES["COMPLETED"],
            acfun_upload_response="members-only",
            bilibili_upload_response="members-only",
            **{PIPELINE_CHECKPOINT_FIELD: checkpoint},
        )

        mock_processor = MagicMock()
        mock_processor.schedule_task.return_value = f"thread_{task_id}"

        with patch("modules.task_manager.get_global_task_processor", return_value=mock_processor):
            ok = start_task(task_id, config={})

        self.assertTrue(ok)
        mock_processor.schedule_task.assert_called_once_with(task_id, ignore_interval=True)

        updated = get_task(task_id)
        self.assertEqual(updated["status"], TASK_STATES["PENDING"])
        self.assertIsNone(updated["acfun_upload_response"])
        self.assertIsNone(updated["bilibili_upload_response"])
        cp_data = json.loads(updated[PIPELINE_CHECKPOINT_FIELD])
        self.assertEqual(cp_data["completed"], [PIPELINE_STAGE_FETCH_INFO])

    def test_start_task_rolls_back_members_only_when_schedule_fails(self):
        task_id = add_task("https://www.youtube.com/watch?v=od1fYxQqtM4", upload_target="bilibili")
        self.created_task_ids.append(task_id)

        update_task(
            task_id,
            silent=True,
            emit_notification=False,
            status=TASK_STATES["COMPLETED"],
            bilibili_upload_response="members-only",
        )

        mock_processor = MagicMock()
        mock_processor.schedule_task.return_value = None

        with patch("modules.task_manager.get_global_task_processor", return_value=mock_processor), \
             patch("modules.task_manager.emit_notification_event") as mock_notify:
            ok = start_task(task_id, config={})

        self.assertFalse(ok)
        mock_notify.assert_not_called()

        restored = get_task(task_id)
        self.assertEqual(restored["status"], TASK_STATES["COMPLETED"])
        self.assertEqual(restored["bilibili_upload_response"], "members-only")

    def test_start_task_rejects_normal_completed_task(self):
        task_id = add_task("https://www.youtube.com/watch?v=dQw4w9WgXcQ", upload_target="bilibili")
        self.created_task_ids.append(task_id)

        update_task(
            task_id,
            silent=True,
            emit_notification=False,
            status=TASK_STATES["COMPLETED"],
            bilibili_upload_response=json.dumps({"bvid": "BV1xx411c7mD"}),
        )

        with patch("modules.task_manager.get_global_task_processor") as mock_get_proc:
            ok = start_task(task_id, config={})

        self.assertFalse(ok)
        mock_get_proc.assert_not_called()

    def test_api_start_task_allows_members_only_and_rejects_normal_completed(self):
        import app as web_app

        web_app.app.config["TESTING"] = True
        client = web_app.app.test_client()

        members_task_id = add_task("https://www.youtube.com/watch?v=od1fYxQqtM4", upload_target="bilibili")
        normal_task_id = add_task("https://www.youtube.com/watch?v=dQw4w9WgXcQ", upload_target="bilibili")
        self.created_task_ids.extend([members_task_id, normal_task_id])

        update_task(
            members_task_id,
            silent=True,
            emit_notification=False,
            status=TASK_STATES["COMPLETED"],
            bilibili_upload_response="members-only",
        )
        update_task(
            normal_task_id,
            silent=True,
            emit_notification=False,
            status=TASK_STATES["COMPLETED"],
            bilibili_upload_response=json.dumps({"bvid": "BV1xx411c7mD"}),
        )

        with patch("modules.config_manager.load_config", return_value={"PASSWORD_PROTECTION_ENABLED": False}), \
             patch.object(web_app, "load_config", return_value={"PASSWORD_PROTECTION_ENABLED": False}), \
             patch.object(web_app, "start_task", return_value=True) as mock_start:
            resp_ok = client.post(f"/api/tasks/{members_task_id}/start")
            self.assertEqual(resp_ok.status_code, 200)
            payload = resp_ok.get_json()
            self.assertTrue(payload["success"])
            mock_start.assert_called_once()

            resp_bad = client.post(f"/api/tasks/{normal_task_id}/start")
            self.assertEqual(resp_bad.status_code, 400)
            self.assertFalse(resp_bad.get_json()["success"])

            resp_route = client.post(f"/tasks/{members_task_id}/start")
            self.assertEqual(resp_route.status_code, 302)
            self.assertEqual(mock_start.call_count, 2)


if __name__ == "__main__":
    unittest.main()

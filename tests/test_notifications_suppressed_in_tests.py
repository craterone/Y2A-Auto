#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
单元测试：确保在自动化测试环境中不会触发真实的 Webhook / 外部通知提醒
"""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from modules.notifications import (
    CHANNEL_MESSAGE_PUSHER,
    CHANNEL_SERVERCHAN,
    CHANNEL_WECOM,
    EVENT_TASK_ADDED,
    EVENT_TASK_COMPLETED,
    EVENT_TASK_FAILED,
    NotificationEvent,
    NotificationMessage,
    NotificationService,
    are_notifications_suppressed,
    emit_notification_event,
    get_global_notification_service,
    shutdown_global_notification_service,
)
from modules.notifications.adapters import (
    MessagePusherNotifier,
    ServerChanNotifier,
    WeComNotifier,
    is_test_environment,
)
from modules import task_manager as tm_module


def _enabled_notification_config():
    return {
        "NOTIFY_ENABLED": True,
        "NOTIFY_EVENT_TASK_ADDED": True,
        "NOTIFY_EVENT_TASK_COMPLETED": True,
        "NOTIFY_EVENT_TASK_FAILED": True,
        "NOTIFY_WECOM_ENABLED": True,
        "NOTIFY_WECOM_WEBHOOK_URL": "https://qyapi.weixin.qq.com/cgi-bin/webhook/send?key=fake-key",
        "NOTIFY_SERVERCHAN_ENABLED": True,
        "NOTIFY_SERVERCHAN_SENDKEY": "fake-sendkey",
        "NOTIFY_MESSAGE_PUSHER_ENABLED": True,
        "NOTIFY_MESSAGE_PUSHER_SERVER": "https://push.example.com",
        "NOTIFY_MESSAGE_PUSHER_USERNAME": "tester",
        "NOTIFY_MESSAGE_PUSHER_TOKEN": "fake-token",
    }


class TestNotificationsSuppressedInTests(unittest.TestCase):
    def tearDown(self):
        shutdown_global_notification_service()

    def test_detects_test_environment_and_suppresses_by_default(self):
        """在 unittest 运行期间应自动识别测试环境并默认静默通知"""
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("Y2A_DISABLE_NOTIFICATIONS", "Y2A_ALLOW_NOTIFICATIONS_IN_TESTS")
        }
        with patch.dict(os.environ, clean_env, clear=True):
            self.assertTrue(is_test_environment())
            self.assertTrue(are_notifications_suppressed())

    def test_emit_notification_event_is_noop_in_tests(self):
        """测试环境中调用 emit_notification_event 不写入队列、不发请求"""
        with patch("modules.notifications.adapters.requests.post") as mock_post, \
             patch("modules.notifications.service.get_global_notification_service") as mock_get_svc:
            count = emit_notification_event(
                NotificationEvent(
                    event_type=EVENT_TASK_FAILED,
                    payload={"task_id": "t-1", "error_message": "boom"},
                )
            )
            self.assertEqual(count, 0)
            mock_get_svc.assert_not_called()
            mock_post.assert_not_called()

    def test_notification_service_skips_worker_emit_and_test_message(self):
        """测试环境中 NotificationService 不启动发送线程、不入队、不发送测试 Webhook"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "notify_test.db")
            cfg = _enabled_notification_config()

            with patch("modules.notifications.adapters.requests.post") as mock_post:
                service = NotificationService(config=cfg, db_path=db_path, start_worker=True)
                self.assertIsNone(service._worker_thread)

                created = service.emit(
                    NotificationEvent(
                        event_type=EVENT_TASK_COMPLETED,
                        payload={"task_id": "t-2"},
                    )
                )
                self.assertEqual(created, 0)

                with sqlite3.connect(db_path) as conn:
                    row_count = conn.execute("SELECT COUNT(*) FROM notification_outbox").fetchone()[0]
                self.assertEqual(row_count, 0)

                # 配置完整时 send_test_message 应静默跳过，不发出 HTTP 请求
                service.send_test_message(CHANNEL_WECOM)
                service.send_test_message(CHANNEL_SERVERCHAN)
                service.send_test_message(CHANNEL_MESSAGE_PUSHER)
                mock_post.assert_not_called()

                # 配置缺失时仍应正常抛出校验异常
                empty_service = NotificationService(config={}, db_path=db_path, start_worker=False)
                with self.assertRaises(ValueError):
                    empty_service.send_test_message(CHANNEL_WECOM)

    def test_global_service_does_not_start_worker_in_tests(self):
        """测试环境中获取全局通知服务不应启动后台发送线程"""
        shutdown_global_notification_service()
        with patch("modules.notifications.adapters.requests.post") as mock_post:
            service = get_global_notification_service(_enabled_notification_config())
            self.assertIsNone(service._worker_thread)
            self.assertEqual(
                service.emit(NotificationEvent(event_type=EVENT_TASK_ADDED, payload={"task_id": "t-3"})),
                0,
            )
            mock_post.assert_not_called()

    def test_all_notifier_adapters_skip_http_in_tests(self):
        """直接调用各渠道 Notifier.send 在测试环境下也不得发起真实 HTTP 请求"""
        cfg = _enabled_notification_config()
        msg = NotificationMessage(title="标题", summary="摘要", markdown="**正文**")

        with patch("modules.notifications.adapters.requests.post") as mock_post:
            WeComNotifier().send(msg, cfg)
            ServerChanNotifier().send(msg, cfg)
            MessagePusherNotifier().send(msg, cfg)
            mock_post.assert_not_called()

    def test_task_lifecycle_does_not_send_webhook_in_tests(self):
        """测试环境中 add_task / update_task 完成或失败不会发出任何 Webhook"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "tasks_test.db")
            with patch.object(tm_module, "DB_PATH", db_path), \
                 patch.object(tm_module, "trigger_check_pending_tasks_debounced"), \
                 patch("modules.notifications.adapters.requests.post") as mock_post:
                tm_module.init_db()
                task_id = tm_module.add_task("https://www.youtube.com/watch?v=test_no_webhook_1")
                self.assertIsNotNone(task_id)
                tm_module.update_task(task_id, status=tm_module.TASK_STATES["FAILED"], error_message="test error")
                tm_module.update_task(task_id, status=tm_module.TASK_STATES["COMPLETED"])
                mock_post.assert_not_called()

    def test_explicit_allow_env_enables_delivery_with_mocked_http(self):
        """显式设置 Y2A_ALLOW_NOTIFICATIONS_IN_TESTS=1 时可正常执行通知逻辑（配合 mock）"""
        with tempfile.TemporaryDirectory() as tmp_dir:
            db_path = os.path.join(tmp_dir, "notify_allow.db")
            cfg = _enabled_notification_config()
            cfg["NOTIFY_SERVERCHAN_ENABLED"] = False
            cfg["NOTIFY_MESSAGE_PUSHER_ENABLED"] = False

            mock_resp = MagicMock()
            mock_resp.raise_for_status.return_value = None
            mock_resp.json.return_value = {"errcode": 0, "errmsg": "ok"}

            with patch.dict(
                os.environ,
                {"Y2A_ALLOW_NOTIFICATIONS_IN_TESTS": "1", "Y2A_DISABLE_NOTIFICATIONS": "0"},
                clear=False,
            ), patch("modules.notifications.adapters.requests.post", return_value=mock_resp) as mock_post:
                self.assertFalse(are_notifications_suppressed())
                service = NotificationService(config=cfg, db_path=db_path, start_worker=False)
                created = service.emit(
                    NotificationEvent(event_type=EVENT_TASK_COMPLETED, payload={"task_id": "t-allow"})
                )
                self.assertEqual(created, 1)
                processed = service._process_due_messages()
                self.assertEqual(processed, 1)
                mock_post.assert_called_once()

    def test_explicit_disable_env_overrides_allow_and_non_test_mode(self):
        """Y2A_DISABLE_NOTIFICATIONS=1 优先级最高，非测试环境同样禁用通知"""
        with patch.dict(
            os.environ,
            {"Y2A_DISABLE_NOTIFICATIONS": "1", "Y2A_ALLOW_NOTIFICATIONS_IN_TESTS": "1"},
            clear=False,
        ), patch("modules.notifications.adapters.is_test_environment", return_value=False):
            self.assertTrue(are_notifications_suppressed())

    def test_non_test_python_process_is_not_suppressed(self):
        """普通生产 Python 进程（导入 app）不应被误判为测试环境"""
        repo_root = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
        clean_env = {
            k: v
            for k, v in os.environ.items()
            if k not in ("PYTEST_CURRENT_TEST", "Y2A_DISABLE_NOTIFICATIONS", "Y2A_ALLOW_NOTIFICATIONS_IN_TESTS")
        }
        code = (
            "import app; "
            "from modules.notifications import is_test_environment, are_notifications_suppressed; "
            "print(is_test_environment(), are_notifications_suppressed())"
        )
        proc = subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo_root,
            env=clean_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        last_line = proc.stdout.strip().splitlines()[-1]
        self.assertEqual(last_line, "False False")

        # 而在非测试进程中显式设置 Y2A_DISABLE_NOTIFICATIONS=1 应返回 False True
        disabled_env = dict(clean_env)
        disabled_env["Y2A_DISABLE_NOTIFICATIONS"] = "1"
        proc_disabled = subprocess.run(
            [sys.executable, "-c", code],
            cwd=repo_root,
            env=disabled_env,
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        last_line_disabled = proc_disabled.stdout.strip().splitlines()[-1]
        self.assertEqual(last_line_disabled, "False True")


if __name__ == "__main__":
    unittest.main()

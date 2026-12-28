from __future__ import annotations

from dataclasses import dataclass
import logging
import os
import sys
from typing import Any

import requests

from .models import NotificationMessage


logger = logging.getLogger("notifications")


CHANNEL_WECOM = "wecom"
CHANNEL_SERVERCHAN = "serverchan"
CHANNEL_MESSAGE_PUSHER = "message_pusher"

ALL_CHANNELS = (
    CHANNEL_WECOM,
    CHANNEL_SERVERCHAN,
    CHANNEL_MESSAGE_PUSHER,
)

CHANNEL_LABELS = {
    CHANNEL_WECOM: "企业微信",
    CHANNEL_SERVERCHAN: "Server酱",
    CHANNEL_MESSAGE_PUSHER: "message-pusher",
}

CHANNEL_ENABLE_KEY_MAP = {
    CHANNEL_WECOM: "NOTIFY_WECOM_ENABLED",
    CHANNEL_SERVERCHAN: "NOTIFY_SERVERCHAN_ENABLED",
    CHANNEL_MESSAGE_PUSHER: "NOTIFY_MESSAGE_PUSHER_ENABLED",
}

CHANNEL_REQUIRED_CONFIG_MAP = {
    CHANNEL_WECOM: ("NOTIFY_WECOM_WEBHOOK_URL",),
    CHANNEL_SERVERCHAN: ("NOTIFY_SERVERCHAN_SENDKEY",),
    CHANNEL_MESSAGE_PUSHER: (
        "NOTIFY_MESSAGE_PUSHER_SERVER",
        "NOTIFY_MESSAGE_PUSHER_USERNAME",
        "NOTIFY_MESSAGE_PUSHER_TOKEN",
    ),
}


def _as_bool(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return value != 0
    return str(value or "").strip().lower() in ("true", "1", "on", "yes")


def _is_path_under_dir(path: str, base_dir: str) -> bool:
    if not path or not base_dir:
        return False
    try:
        abs_path = os.path.abspath(path)
        abs_base = os.path.abspath(base_dir)
        return os.path.commonpath([abs_path, abs_base]) == abs_base
    except Exception:
        return False


def _is_test_script_path(path: str, tests_dir: str) -> bool:
    if not path:
        return False
    normalized = path.replace("\\", "/")
    basename = os.path.basename(normalized).lower()
    if basename.startswith("test_") or basename.endswith("_test.py"):
        return True
    if any(token in basename for token in ("pytest", "_jb_unittest_runner", "_jb_pytest_runner")):
        return True
    if normalized.endswith("unittest/__main__.py") or "/unittest/" in normalized:
        return True
    if _is_path_under_dir(path, tests_dir):
        return True
    return False


def is_test_environment() -> bool:
    """检测当前进程是否处于自动化测试环境中。"""
    if os.environ.get("PYTEST_CURRENT_TEST"):
        return True
    if "pytest" in sys.modules or "_pytest" in sys.modules:
        return True

    flask_mod = sys.modules.get("flask")
    if flask_mod is not None:
        try:
            has_ctx = getattr(flask_mod, "has_app_context", None)
            current_app = getattr(flask_mod, "current_app", None)
            if callable(has_ctx) and has_ctx() and current_app is not None:
                if bool(current_app.config.get("TESTING")):
                    return True
        except Exception:
            pass
    app_mod = sys.modules.get("app")
    if app_mod is not None:
        flask_app = getattr(app_mod, "app", None)
        if flask_app is not None and getattr(flask_app, "testing", False):
            return True

    tests_dir = os.path.abspath(
        os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "..", "tests")
    )

    main_mod = sys.modules.get("__main__")
    if main_mod is not None:
        main_spec = getattr(main_mod, "__spec__", None)
        main_spec_name = str(getattr(main_spec, "name", "") or "")
        if main_spec_name == "unittest.__main__" or main_spec_name.startswith("pytest"):
            return True
        main_file = str(getattr(main_mod, "__file__", "") or "")
        if _is_test_script_path(main_file, tests_dir):
            return True

    argv0 = str(sys.argv[0] or "") if sys.argv else ""
    if _is_test_script_path(argv0, tests_dir):
        return True

    if os.path.isdir(tests_dir):
        for mod in list(sys.modules.values()):
            mod_file = getattr(mod, "__file__", None)
            if isinstance(mod_file, str) and _is_path_under_dir(mod_file, tests_dir):
                return True

    return False


def are_notifications_suppressed() -> bool:
    """判断当前是否应静默跳过外部通知/Webhook 发送。"""
    if _as_bool(os.environ.get("Y2A_DISABLE_NOTIFICATIONS", "")):
        return True
    if _as_bool(os.environ.get("Y2A_ALLOW_NOTIFICATIONS_IN_TESTS", "")):
        return False
    return is_test_environment()


def iter_enabled_channel_ids(config: dict[str, Any] | None) -> list[str]:
    normalized = dict(config or {})
    result = []
    for channel_id in ALL_CHANNELS:
        if _as_bool(normalized.get(CHANNEL_ENABLE_KEY_MAP[channel_id], False)):
            result.append(channel_id)
    return result


def validate_channel_config_fields(channel_id: str, config: dict[str, Any] | None) -> list[str]:
    normalized = dict(config or {})
    missing = []
    for key in CHANNEL_REQUIRED_CONFIG_MAP.get(channel_id, ()):
        if not str(normalized.get(key) or "").strip():
            missing.append(key)
    return missing


class NotificationSendError(RuntimeError):
    pass


@dataclass
class Notifier:
    channel_id: str
    label: str

    def validate_config(self, config: dict[str, Any]) -> list[str]:
        return validate_channel_config_fields(self.channel_id, config)

    def send(self, message: NotificationMessage, config: dict[str, Any]) -> None:
        raise NotImplementedError

    @staticmethod
    def _raise_for_http_error(response) -> None:
        try:
            response.raise_for_status()
        except requests.RequestException as exc:
            raise NotificationSendError(str(exc)) from exc


class WeComNotifier(Notifier):
    def __init__(self) -> None:
        super().__init__(channel_id=CHANNEL_WECOM, label=CHANNEL_LABELS[CHANNEL_WECOM])

    def send(self, message: NotificationMessage, config: dict[str, Any]) -> None:
        if are_notifications_suppressed():
            logger.debug("测试环境或禁用开关生效，跳过企业微信 Webhook 发送: %s", message.title)
            return
        webhook = str(config.get("NOTIFY_WECOM_WEBHOOK_URL") or "").strip()
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "content": message.markdown,
            },
        }
        try:
            response = requests.post(webhook, json=payload, timeout=10)
            self._raise_for_http_error(response)
            data = response.json()
            if int(data.get("errcode", -1)) == 0:
                return
            raise NotificationSendError(str(data.get("errmsg") or "企业微信 Markdown 推送失败"))
        except NotificationSendError:
            raise
        except Exception as original_exc:
            fallback_text = f"{message.title}\n{message.summary}"
            fallback = {
                "msgtype": "text",
                "text": {
                    "content": fallback_text,
                },
            }
            try:
                response = requests.post(webhook, json=fallback, timeout=10)
                self._raise_for_http_error(response)
                data = response.json()
                if int(data.get("errcode", -1)) != 0:
                    raise NotificationSendError(str(data.get("errmsg") or "企业微信推送失败")) from original_exc
            except NotificationSendError:
                raise
            except Exception as fallback_exc:
                raise NotificationSendError(f"企业微信推送失败(含回退): {fallback_exc}") from original_exc


class ServerChanNotifier(Notifier):
    def __init__(self) -> None:
        super().__init__(channel_id=CHANNEL_SERVERCHAN, label=CHANNEL_LABELS[CHANNEL_SERVERCHAN])

    def send(self, message: NotificationMessage, config: dict[str, Any]) -> None:
        if are_notifications_suppressed():
            logger.debug("测试环境或禁用开关生效，跳过 Server酱 通知发送: %s", message.title)
            return
        sendkey = str(config.get("NOTIFY_SERVERCHAN_SENDKEY") or "").strip()
        url = f"https://sctapi.ftqq.com/{sendkey}.send"
        response = requests.post(
            url,
            data={
                "title": message.title,
                "desp": message.markdown,
            },
            timeout=10,
        )
        self._raise_for_http_error(response)
        data = response.json()
        if int(data.get("code", -1)) != 0:
            raise NotificationSendError(str(data.get("message") or "Server酱推送失败"))


class MessagePusherNotifier(Notifier):
    def __init__(self) -> None:
        super().__init__(channel_id=CHANNEL_MESSAGE_PUSHER, label=CHANNEL_LABELS[CHANNEL_MESSAGE_PUSHER])

    def send(self, message: NotificationMessage, config: dict[str, Any]) -> None:
        if are_notifications_suppressed():
            logger.debug("测试环境或禁用开关生效，跳过 message-pusher 通知发送: %s", message.title)
            return
        server = str(config.get("NOTIFY_MESSAGE_PUSHER_SERVER") or "").strip().rstrip("/")
        username = str(config.get("NOTIFY_MESSAGE_PUSHER_USERNAME") or "").strip()
        token = str(config.get("NOTIFY_MESSAGE_PUSHER_TOKEN") or "").strip()
        channel = str(config.get("NOTIFY_MESSAGE_PUSHER_CHANNEL") or "").strip()
        payload = {
            "title": message.title,
            "description": message.summary,
            "content": message.markdown,
            "token": token,
        }
        if channel:
            payload["channel"] = channel
        response = requests.post(
            f"{server}/push/{username}",
            json=payload,
            timeout=10,
        )
        self._raise_for_http_error(response)
        data = response.json()
        if not bool(data.get("success")):
            raise NotificationSendError(str(data.get("message") or "message-pusher 推送失败"))


def build_notifier_registry() -> dict[str, Notifier]:
    return {
        CHANNEL_WECOM: WeComNotifier(),
        CHANNEL_SERVERCHAN: ServerChanNotifier(),
        CHANNEL_MESSAGE_PUSHER: MessagePusherNotifier(),
    }

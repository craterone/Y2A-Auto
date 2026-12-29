#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
单元测试：Bilibili 合集读取、选择与配置功能测试
"""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

from modules.task_manager import init_db, get_db_connection, add_task, get_task, update_task
from modules.playlist_monitor import playlist_monitor_manager
from modules.bilibili_season import (
    get_user_seasons,
    add_video_to_season,
    create_season,
    upload_season_cover,
    invalidate_seasons_cache,
    _SEASONS_CACHE,
)
import app as flask_app_module


class TestBilibiliSeason(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        init_db()
        flask_app_module.app.config['TESTING'] = True
        cls.client = flask_app_module.app.test_client()

    def setUp(self):
        # 登录 session mock
        with self.client.session_transaction() as sess:
            sess['logged_in'] = True

    def test_01_database_columns_tasks(self):
        """测试 tasks 表是否已正确新增合集相关字段"""
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(tasks)")
        cols = {r[1] for r in cursor.fetchall()}
        conn.close()

        self.assertIn("bilibili_season_id", cols)
        self.assertIn("bilibili_section_id", cols)
        self.assertIn("bilibili_season_title", cols)

    def test_02_database_columns_playlist_monitors(self):
        """测试 playlist_monitors 表是否已正确新增合集相关字段"""
        conn = get_db_connection()
        cursor = conn.cursor()
        cursor.execute("PRAGMA table_info(playlist_monitors)")
        cols = {r[1] for r in cursor.fetchall()}
        conn.close()

        self.assertIn("bilibili_season_id", cols)
        self.assertIn("bilibili_section_id", cols)
        self.assertIn("bilibili_season_title", cols)

    def test_03_add_task_with_season(self):
        """测试创建任务时保存合集字段并在获取时正确返回"""
        task_id = add_task(
            youtube_url="https://www.youtube.com/watch?v=test_season_123",
            upload_target="bilibili",
            bilibili_season_id=98765,
            bilibili_section_id=54321,
            bilibili_season_title="我的测试合集",
        )
        self.assertIsNotNone(task_id)

        task = get_task(task_id)
        self.assertEqual(task["bilibili_season_id"], 98765)
        self.assertEqual(task["bilibili_section_id"], 54321)
        self.assertEqual(task["bilibili_season_title"], "我的测试合集")

        # 测试 update_task 更新合集
        update_task(task_id, bilibili_season_title="已更名合集")
        updated_task = get_task(task_id)
        self.assertEqual(updated_task["bilibili_season_title"], "已更名合集")

    def test_04_playlist_monitor_with_season(self):
        """测试创建与更新 Playlist 监控时保存合集字段"""
        test_pid = "PL_Test_Season_Monitor_001"
        with get_db_connection() as conn:
            conn.execute("DELETE FROM playlist_monitors WHERE playlist_id = ?", (test_pid,))
            conn.commit()

        mon = playlist_monitor_manager.create_monitor(
            playlist_id_input=test_pid,
            check_interval_minutes=30,
            max_concurrency=1,
            upload_target='bilibili',
            enabled=True,
            custom_title="合集监控测试",
            bilibili_season_id=112233,
            bilibili_section_id=445566,
            bilibili_season_title="自动入库合集",
        )
        self.assertEqual(mon["bilibili_season_id"], 112233)
        self.assertEqual(mon["bilibili_section_id"], 445566)
        self.assertEqual(mon["bilibili_season_title"], "自动入库合集")

        # 更新合集信息
        mon_updated = playlist_monitor_manager.update_monitor(mon["id"], {
            "bilibili_season_id": 998877,
            "bilibili_season_title": "更新后的合集"
        })
        self.assertEqual(mon_updated["bilibili_season_id"], 998877)
        self.assertEqual(mon_updated["bilibili_season_title"], "更新后的合集")

    @patch("modules.bilibili_season.load_cookie_dict")
    @patch("modules.bilibili_season.requests.get")
    def test_05_get_user_seasons_parsing(self, mock_get, mock_cookies):
        """测试从创作中心接口读取合集列表的结构化解析"""
        mock_cookies.return_value = {
            "SESSDATA": "mock_sessdata",
            "bili_jct": "mock_jct",
            "DedeUserID": "12345678"
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "code": 0,
            "data": {
                "seasons": [
                    {
                        "season": {
                            "id": 88888,
                            "title": "计算机系统导论",
                            "desc": "深入理解计算机系统",
                            "cover": "https://i0.hdslb.com/cover.jpg",
                            "ep_num": 10,
                        },
                        "sections": {
                            "sections": [
                                {
                                    "id": 99999,
                                    "title": "正片",
                                    "order": 1,
                                    "epCount": 10
                                }
                            ]
                        }
                    }
                ],
                "total": 1
            }
        }
        mock_get.return_value = mock_resp

        # 强制跳过缓存刷新
        seasons = get_user_seasons(cookie_file="/mock/cookie.json", force_refresh=True)
        self.assertEqual(len(seasons), 1)
        self.assertEqual(seasons[0]["season_id"], 88888)
        self.assertEqual(seasons[0]["title"], "计算机系统导论")
        self.assertEqual(seasons[0]["ep_num"], 10)
        self.assertEqual(len(seasons[0]["sections"]), 1)
        self.assertEqual(seasons[0]["sections"][0]["section_id"], 99999)

    @patch("modules.bilibili_season.get_video_cid")
    @patch("modules.bilibili_season.load_cookie_dict")
    @patch("modules.bilibili_season.requests.post")
    def test_06_add_video_to_season(self, mock_post, mock_cookies, mock_get_cid):
        """测试调用接口将视频加入合集小节（符合 B 站规范）"""
        mock_cookies.return_value = {
            "SESSDATA": "mock_sessdata",
            "bili_jct": "mock_jct",
        }
        mock_get_cid.return_value = 88990011

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "code": 0,
            "message": "0"
        }
        mock_post.return_value = mock_resp

        ok, msg = add_video_to_season(
            season_id=88888,
            section_id=99999,
            aid=1234567,
            bvid="BV1mocktest",
            cid=88990011,
            title="测试视频",
            cookie_file="/mock/cookie.json"
        )
        self.assertTrue(ok)
        self.assertIn("成功", msg)

        # 验证 post 请求参数
        called_args, called_kwargs = mock_post.call_args
        self.assertEqual(called_kwargs["json"]["sectionId"], 99999)
        self.assertEqual(called_kwargs["json"]["episodes"][0]["aid"], 1234567)
        self.assertEqual(called_kwargs["json"]["episodes"][0]["cid"], 88990011)
        self.assertEqual(called_kwargs["json"]["episodes"][0]["charging_pay"], 0)
        self.assertEqual(called_kwargs["json"]["csrf"], "mock_jct")
        self.assertIn("csrf=mock_jct", called_args[0])

    @patch("modules.bilibili_season.get_user_seasons")
    def test_07_restful_api_get_seasons(self, mock_get_seasons):
        """测试 RESTful API: GET /api/bilibili/seasons"""
        mock_get_seasons.return_value = [
            {
                "season_id": 1001,
                "title": "API测试合集",
                "desc": "测试描述",
                "ep_num": 5,
                "sections": [{"section_id": 2001, "title": "第一章", "ep_count": 5}]
            }
        ]

        resp = self.client.get("/api/bilibili/seasons")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["count"], 1)
        self.assertEqual(data["seasons"][0]["title"], "API测试合集")

    def test_08_restful_api_create_task_with_season(self):
        """测试 RESTful API: POST /api/tasks 携带合集信息"""
        resp = self.client.post("/api/tasks", json={
            "youtube_url": "https://www.youtube.com/watch?v=api_season_test",
            "upload_target": "bilibili",
            "auto_start": False,
            "bilibili_season_id": 5566,
            "bilibili_section_id": 7788,
            "bilibili_season_title": "通过API创建的任务合集"
        })
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertTrue(data["success"])
        task_id = data["task_id"]

        task = get_task(task_id)
        self.assertEqual(task["bilibili_season_id"], 5566)
        self.assertEqual(task["bilibili_section_id"], 7788)
        self.assertEqual(task["bilibili_season_title"], "通过API创建的任务合集")

    @patch("modules.bilibili_season.load_cookie_dict")
    @patch("modules.bilibili_season.requests.post")
    @patch("modules.bilibili_season.requests.get")
    def test_09_upload_season_cover(self, mock_get, mock_post, mock_cookies):
        """测试下载远端封面并上传至 Bilibili 图床，以及 B 站图床地址直通"""
        # 已是 B 站 CDN 地址时直接标准化返回，不发请求
        cdn_url = upload_season_cover("//i0.hdslb.com/bfs/archive/existing.jpg", cookie_file="/mock/cookie.json")
        self.assertEqual(cdn_url, "https://i0.hdslb.com/bfs/archive/existing.jpg")
        mock_get.assert_not_called()
        mock_post.assert_not_called()

        mock_cookies.return_value = {
            "SESSDATA": "mock_sessdata",
            "bili_jct": "mock_jct",
        }
        mock_img_resp = MagicMock()
        mock_img_resp.status_code = 200
        mock_img_resp.content = b"\xff\xd8\xff\xe0mockjpegdata"
        mock_img_resp.headers = {"Content-Type": "image/jpeg"}
        mock_img_resp.raise_for_status.return_value = None
        mock_get.return_value = mock_img_resp

        mock_up_resp = MagicMock()
        mock_up_resp.status_code = 200
        mock_up_resp.raise_for_status.return_value = None
        mock_up_resp.json.return_value = {
            "code": 0,
            "data": {"url": "//i0.hdslb.com/bfs/archive/uploaded_cover.jpg"},
        }
        mock_post.return_value = mock_up_resp

        result_url = upload_season_cover(
            "https://i.ytimg.com/vi/abc123/hqdefault.jpg",
            cookie_file="/mock/cookie.json",
            proxy_url="http://127.0.0.1:7890",
        )
        self.assertEqual(result_url, "https://i0.hdslb.com/bfs/archive/uploaded_cover.jpg")
        mock_get.assert_called_once()
        self.assertEqual(mock_get.call_args.kwargs["proxies"], {
            "http": "http://127.0.0.1:7890",
            "https": "http://127.0.0.1:7890",
        })
        mock_post.assert_called_once()
        self.assertIn("cover/up", mock_post.call_args.args[0])
        self.assertTrue(mock_post.call_args.kwargs["data"]["cover"].startswith("data:image/jpeg;base64,"))

    @patch("modules.bilibili_season.get_user_seasons")
    @patch("modules.bilibili_season.upload_season_cover")
    @patch("modules.bilibili_season.load_cookie_dict")
    @patch("modules.bilibili_season.requests.post")
    def test_10_create_season_success_and_long_title_retry(
        self, mock_post, mock_cookies, mock_upload_cover, mock_get_seasons
    ):
        """测试创建 Bilibili 合集：长标题自动截断重试 + 自动刷新获取默认小节 ID"""
        mock_cookies.return_value = {
            "SESSDATA": "mock_sessdata",
            "bili_jct": "mock_jct",
        }
        mock_upload_cover.return_value = "https://i0.hdslb.com/bfs/archive/pl_cover.jpg"

        # 第一次因标题超过 20 字失败，第二次截断后成功
        resp_too_long = MagicMock()
        resp_too_long.raise_for_status.return_value = None
        resp_too_long.json.return_value = {"code": 20001, "message": "合集标题长度不能超过20字"}

        resp_ok = MagicMock()
        resp_ok.raise_for_status.return_value = None
        resp_ok.json.return_value = {"code": 0, "message": "0", "data": 334455}

        mock_post.side_effect = [resp_too_long, resp_ok]
        mock_get_seasons.return_value = [
            {
                "season_id": 334455,
                "title": "CS50 Introduction to",
                "cover": "https://i0.hdslb.com/bfs/archive/pl_cover.jpg",
                "sections": [{"section_id": 667788, "title": "正片", "order": 1, "ep_count": 0}],
            }
        ]

        created = create_season(
            title="CS50 Introduction to Computer Science Full Course",
            desc="哈佛大学计算机科学导论合集",
            cover_url="https://i.ytimg.com/vi/cs50/maxresdefault.jpg",
            cookie_file="/mock/cookie.json",
        )
        self.assertEqual(created["season_id"], 334455)
        self.assertEqual(created["section_id"], 667788)
        self.assertEqual(created["cover"], "https://i0.hdslb.com/bfs/archive/pl_cover.jpg")
        self.assertEqual(mock_post.call_count, 2)
        second_payload = mock_post.call_args_list[1].kwargs["data"]
        self.assertLessEqual(len(second_payload["title"]), 20)
        self.assertEqual(second_payload["csrf"], "mock_jct")
        mock_get_seasons.assert_called_once_with(cookie_file="/mock/cookie.json", force_refresh=True)

    @patch("modules.bilibili_season.get_user_seasons")
    @patch("modules.bilibili_season.get_video_cid")
    @patch("modules.bilibili_season.load_cookie_dict")
    @patch("modules.bilibili_season.requests.post")
    def test_11_add_video_to_season_refreshes_cache_on_miss(
        self, mock_post, mock_cookies, mock_get_cid, mock_get_seasons
    ):
        """测试加入新建合集时若缓存未命中则强制刷新列表获取小节 ID"""
        mock_cookies.return_value = {"SESSDATA": "mock_sessdata", "bili_jct": "mock_jct"}
        mock_get_cid.return_value = 99887766
        mock_get_seasons.side_effect = [
            [],  # 首次走缓存未命中
            [{"season_id": 555111, "title": "新合集", "sections": [{"section_id": 666222}]}],
        ]
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"code": 0, "message": "0"}
        mock_post.return_value = mock_resp

        ok, _ = add_video_to_season(
            season_id=555111,
            aid=111222,
            bvid="BV1newseason",
            cid=99887766,
            title="第1集",
            cookie_file="/mock/cookie.json",
        )
        self.assertTrue(ok)
        self.assertEqual(mock_get_seasons.call_count, 2)
        self.assertEqual(mock_post.call_args.kwargs["json"]["sectionId"], 666222)

    @patch("modules.playlist_monitor.threading.Thread")
    @patch("modules.bilibili_season.create_season")
    @patch.object(playlist_monitor_manager, "fetch_playlist_details")
    def test_12_create_monitor_auto_creates_bilibili_season_and_propagates_to_tasks(
        self, mock_fetch_pl, mock_create_season, mock_thread
    ):
        """测试创建 YouTube 监控时勾选自动创建 Bilibili 合集，并确保任务继承新合集"""
        test_pid = "PL_Auto_Create_Bili_Season_001"
        with get_db_connection() as conn:
            conn.execute("DELETE FROM playlist_monitors WHERE playlist_id = ?", (test_pid,))
            conn.execute("DELETE FROM tasks WHERE playlist_id = ?", (test_pid,))
            conn.commit()

        mock_fetch_pl.return_value = {
            "source_type": "playlist",
            "playlist_id": test_pid,
            "source_input": test_pid,
            "channel_id": "UC_test_channel_12345678",
            "title": "Python 实战教程",
            "description": "完整 Python 播放列表简介",
            "channel_title": "Tech Channel",
            "thumbnail_url": "https://i.ytimg.com/vi/py01/maxresdefault.jpg",
            "item_count": 12,
        }
        mock_create_season.return_value = {
            "season_id": 700001,
            "section_id": 800001,
            "title": "Python 实战教程",
            "desc": "完整 Python 播放列表简介",
            "cover": "https://i0.hdslb.com/bfs/archive/py_cover.jpg",
            "sections": [{"section_id": 800001, "title": "正片"}],
        }

        monitor = playlist_monitor_manager.create_monitor(
            playlist_id_input=f"https://www.youtube.com/playlist?list={test_pid}",
            create_bilibili_season=True,
            enabled=False,
        )

        # 验证已用 YouTube 播放列表信息调用创建合集
        mock_create_season.assert_called_once()
        call_kwargs = mock_create_season.call_args.kwargs
        self.assertEqual(call_kwargs["title"], "Python 实战教程")
        self.assertEqual(call_kwargs["desc"], "完整 Python 播放列表简介")
        self.assertEqual(call_kwargs["cover_url"], "https://i.ytimg.com/vi/py01/maxresdefault.jpg")

        # 验证监控已绑定新建的 Bilibili 合集
        self.assertEqual(monitor["bilibili_season_id"], 700001)
        self.assertEqual(monitor["bilibili_section_id"], 800001)
        self.assertEqual(monitor["bilibili_season_title"], "Python 实战教程")

        # 验证通过该监控生成的任务参数自动携带新建的合集信息（确保投稿加入新合集）
        task_opts = playlist_monitor_manager.get_task_creation_options(monitor["id"])
        self.assertEqual(task_opts["bilibili_season_id"], 700001)
        self.assertEqual(task_opts["bilibili_section_id"], 800001)
        self.assertEqual(task_opts["bilibili_season_title"], "Python 实战教程")

        # 清理
        playlist_monitor_manager.delete_monitor(monitor["id"], delete_tasks=True)

    @patch("modules.bilibili_season.create_season")
    @patch.object(playlist_monitor_manager, "fetch_playlist_details")
    def test_13_create_monitor_aborts_if_season_creation_fails(self, mock_fetch_pl, mock_create_season):
        """测试创建 Bilibili 合集失败时不会写入孤儿监控记录"""
        test_pid = "PL_Auto_Create_Fail_002"
        with get_db_connection() as conn:
            conn.execute("DELETE FROM playlist_monitors WHERE playlist_id = ?", (test_pid,))
            conn.commit()

        mock_fetch_pl.return_value = {
            "source_type": "playlist",
            "playlist_id": test_pid,
            "source_input": test_pid,
            "title": "测试失败合集",
            "description": "简介",
            "channel_title": "Channel",
            "thumbnail_url": "https://i.ytimg.com/vi/fail/hqdefault.jpg",
            "item_count": 3,
        }
        mock_create_season.side_effect = ValueError("创建 Bilibili 合集失败: 账号未开通合集权限 (code=-403)")

        with self.assertRaises(ValueError) as ctx:
            playlist_monitor_manager.create_monitor(
                playlist_id_input=test_pid,
                create_bilibili_season=True,
                enabled=False,
            )
        self.assertIn("未开通合集权限", str(ctx.exception))

        # 确认数据库未写入该监控
        with get_db_connection() as conn:
            row = conn.execute("SELECT id FROM playlist_monitors WHERE playlist_id = ?", (test_pid,)).fetchone()
        self.assertIsNone(row)

    @patch("modules.playlist_monitor.threading.Thread")
    @patch("modules.bilibili_season.create_season")
    @patch.object(playlist_monitor_manager, "fetch_playlist_details")
    def test_14_restful_api_create_monitor_and_create_season(
        self, mock_fetch_pl, mock_create_season, mock_thread
    ):
        """测试 RESTful API: POST /api/playlist-monitors (create_bilibili_season=true) 与 POST /api/bilibili/seasons"""
        test_pid = "PL_API_Create_Season_003"
        with get_db_connection() as conn:
            conn.execute("DELETE FROM playlist_monitors WHERE playlist_id = ?", (test_pid,))
            conn.commit()

        mock_fetch_pl.return_value = {
            "source_type": "playlist",
            "playlist_id": test_pid,
            "source_input": test_pid,
            "title": "API合集演示",
            "description": "来自 YouTube 的简介",
            "channel_title": "Demo",
            "thumbnail_url": "https://i.ytimg.com/vi/demo/hqdefault.jpg",
            "item_count": 5,
        }
        mock_create_season.return_value = {
            "season_id": 910001,
            "section_id": 920001,
            "title": "API合集演示",
            "desc": "来自 YouTube 的简介",
            "cover": "https://i0.hdslb.com/bfs/archive/demo.jpg",
            "sections": [{"section_id": 920001, "title": "正片"}],
        }

        # 1. POST /api/playlist-monitors 勾选 create_bilibili_season=True
        resp = self.client.post("/api/playlist-monitors", json={
            "source_input": f"https://www.youtube.com/playlist?list={test_pid}",
            "create_bilibili_season": True,
            "enabled": False,
        })
        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertTrue(data["success"])
        self.assertEqual(data["monitor"]["bilibili_season_id"], 910001)
        self.assertEqual(data["monitor"]["bilibili_section_id"], 920001)
        self.assertEqual(data["monitor"]["bilibili_season_title"], "API合集演示")
        self.assertIn("已创建并绑定 Bilibili 合集", data["message"])

        monitor_id = data["monitor"]["id"]

        # 2. PUT /api/playlist-monitors/<id> 也支持 create_bilibili_season=True
        mock_create_season.return_value = {
            "season_id": 910002,
            "section_id": 920002,
            "title": "自定义新合集名",
            "desc": "来自 YouTube 的简介",
            "cover": "https://i0.hdslb.com/bfs/archive/demo.jpg",
            "sections": [{"section_id": 920002, "title": "正片"}],
        }
        resp_upd = self.client.put(f"/api/playlist-monitors/{monitor_id}", json={
            "create_bilibili_season": True,
            "bilibili_season_title": "自定义新合集名",
        })
        self.assertEqual(resp_upd.status_code, 200)
        upd_data = resp_upd.get_json()
        self.assertTrue(upd_data["success"])
        self.assertEqual(upd_data["monitor"]["bilibili_season_id"], 910002)
        self.assertEqual(upd_data["monitor"]["bilibili_section_id"], 920002)
        self.assertEqual(upd_data["monitor"]["bilibili_season_title"], "自定义新合集名")

        # 3. POST /api/bilibili/seasons 支持直接传入 YouTube 播放列表创建合集
        resp_s = self.client.post("/api/bilibili/seasons", json={
            "source_input": f"https://www.youtube.com/playlist?list={test_pid}",
        })
        self.assertEqual(resp_s.status_code, 201)
        s_data = resp_s.get_json()
        self.assertTrue(s_data["success"])
        self.assertEqual(s_data["season"]["season_id"], 910002)

        # 清理
        playlist_monitor_manager.delete_monitor(monitor_id, delete_tasks=True)


if __name__ == '__main__':
    unittest.main()

#!/usr/bin/env python
# -*- coding: utf-8 -*-

"""
单元测试：新建任务 Pattern 模式（复用 Playlist 监控配置）
"""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), '..')))

import app as web_app
from modules import playlist_monitor as pm_module
from modules import task_manager as tm_module


class TestAddTaskPlaylistPattern(unittest.TestCase):
    def setUp(self):
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tmp_dir.name, 'test_pattern.db')

        self.patchers = [
            patch.object(tm_module, 'DB_PATH', self.db_path),
            patch.object(pm_module, 'DB_PATH', self.db_path),
            patch.object(tm_module, 'trigger_check_pending_tasks_debounced'),
            patch.object(pm_module.playlist_monitor_manager, '_register_job'),
        ]
        for p in self.patchers:
            p.start()

        tm_module.init_db()
        pm_module.playlist_monitor_manager._init_db()
        web_app.app.config['TESTING'] = True
        web_app.app.config['SECRET_KEY'] = 'test-secret-key'
        self.client = web_app.app.test_client()

    def tearDown(self):
        for p in reversed(self.patchers):
            p.stop()
        self.tmp_dir.cleanup()

    def _create_sample_monitor(self):
        with patch('threading.Thread'):
            return pm_module.playlist_monitor_manager.create_monitor(
                playlist_id_input='PL_PATTERN_TEST_001',
                upload_target='bilibili',
                enabled=True,
                custom_title='测试 Pattern 监控',
                auto_upload=False,
                custom_description='统一测试简介',
                bilibili_season_id=123456,
                bilibili_section_id=654321,
                bilibili_season_title='我的合集',
                title_pattern=r'^Ep\.(\d+)\s+(.*)$',
                title_template='第\\1集 \\2',
                translate_title=True,
                custom_tags=['教程', '搬运'],
            )

    def test_get_task_creation_options(self):
        """测试 get_task_creation_options 完整提取监控配置参数"""
        mon = self._create_sample_monitor()
        opts = pm_module.playlist_monitor_manager.get_task_creation_options(mon['id'])

        self.assertIsNotNone(opts)
        self.assertEqual(opts['upload_target'], 'bilibili')
        self.assertEqual(opts['playlist_id'], 'PL_PATTERN_TEST_001')
        self.assertEqual(opts['playlist_monitor_id'], mon['id'])
        self.assertEqual(opts['custom_description'], '统一测试简介')
        self.assertFalse(opts['auto_upload'])
        self.assertEqual(opts['bilibili_season_id'], 123456)
        self.assertEqual(opts['bilibili_section_id'], 654321)
        self.assertEqual(opts['bilibili_season_title'], '我的合集')
        self.assertTrue(opts['translate_title'])
        self.assertEqual(json.loads(opts['custom_tags']), ['教程', '搬运'])

        self.assertIsNone(pm_module.playlist_monitor_manager.get_task_creation_options(999999))

    def test_api_add_single_task_with_playlist_pattern(self):
        """测试 POST /api/tasks 传入 playlist_monitor_id 创建单个视频任务"""
        mon = self._create_sample_monitor()
        fake_config = {'password_protection_enabled': False, 'AUTO_MODE_ENABLED': False}

        with patch.object(web_app, 'load_config', return_value=fake_config):
            resp = self.client.post('/api/tasks', json={
                'youtube_url': 'https://www.youtube.com/watch?v=patternVid1',
                'upload_target': 'acfun',
                'auto_start': False,
                'playlist_monitor_id': mon['id'],
            })

        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertTrue(data['success'])
        self.assertFalse(data['is_playlist'])
        self.assertEqual(data['playlist_monitor_id'], mon['id'])
        self.assertEqual(data['upload_target'], 'bilibili')

        task = tm_module.get_task(data['task_id'])
        self.assertIsNotNone(task)
        self.assertEqual(task['playlist_monitor_id'], mon['id'])
        self.assertEqual(task['playlist_id'], 'PL_PATTERN_TEST_001')
        self.assertEqual(task['upload_target'], 'bilibili')
        self.assertEqual(task['custom_description'], '统一测试简介')
        self.assertEqual(task['auto_upload'], 0)
        self.assertEqual(task['bilibili_season_id'], 123456)
        self.assertEqual(task['bilibili_section_id'], 654321)
        self.assertEqual(task['bilibili_season_title'], '我的合集')
        self.assertEqual(task['translate_title'], 1)
        self.assertEqual(json.loads(task['tags_generated']), ['教程', '搬运'])

    def test_api_add_playlist_tasks_with_playlist_pattern(self):
        """测试 POST /api/tasks 传入播放列表 URL 与 playlist_monitor_id 批量创建任务"""
        mon = self._create_sample_monitor()
        fake_config = {'password_protection_enabled': False, 'AUTO_MODE_ENABLED': False}
        extracted_urls = [
            'https://www.youtube.com/watch?v=vidA',
            'https://www.youtube.com/watch?v=vidB',
        ]

        with patch.object(web_app, 'load_config', return_value=fake_config), \
             patch.object(web_app, 'extract_video_urls_from_playlist', return_value=extracted_urls):
            resp = self.client.post('/api/tasks', json={
                'youtube_url': 'https://www.youtube.com/playlist?list=PL_OTHER',
                'auto_start': False,
                'playlist_monitor_id': mon['id'],
            })

        self.assertEqual(resp.status_code, 201)
        data = resp.get_json()
        self.assertTrue(data['success'])
        self.assertTrue(data['is_playlist'])
        self.assertEqual(data['count'], 2)
        self.assertEqual(data['playlist_monitor_id'], mon['id'])

        for tid in data['task_ids']:
            task = tm_module.get_task(tid)
            self.assertEqual(task['playlist_monitor_id'], mon['id'])
            self.assertEqual(task['translate_title'], 1)
            self.assertEqual(task['bilibili_season_id'], 123456)
            self.assertEqual(json.loads(task['tags_generated']), ['教程', '搬运'])

    def test_api_add_task_invalid_playlist_monitor_id(self):
        """测试传入非法或不存在的 playlist_monitor_id 返回错误"""
        fake_config = {'password_protection_enabled': False}

        with patch.object(web_app, 'load_config', return_value=fake_config):
            resp_bad = self.client.post('/api/tasks', json={
                'youtube_url': 'https://www.youtube.com/watch?v=abc',
                'playlist_monitor_id': 'not_an_int',
            })
            self.assertEqual(resp_bad.status_code, 400)

            resp_missing = self.client.post('/api/tasks', json={
                'youtube_url': 'https://www.youtube.com/watch?v=abc',
                'playlist_monitor_id': 999999,
            })
            self.assertEqual(resp_missing.status_code, 404)


if __name__ == '__main__':
    unittest.main()

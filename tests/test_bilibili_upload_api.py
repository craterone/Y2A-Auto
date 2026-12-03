"""
Bilibili 直传视频 API 测试
测试内容包括：
1. 参数校验（缺少必填字段、格式不支持等）
2. 未登录时返回 401
3. Cookie 文件不存在时返回 400
4. 同步上传成功/失败
5. 异步上传流程（提交 -> 轮询状态）
6. 分区列表接口
"""
import io
import json
import os
import time
import unittest
from unittest.mock import patch, MagicMock

import app as web_app
import api as api_module


def _make_fake_video(name='test.mp4', content=b'fake video content'):
    """创建一个模拟视频文件"""
    return (io.BytesIO(content), name)


def _make_fake_cover(name='cover.jpg', content=b'fake cover content'):
    """创建一个模拟封面文件"""
    return (io.BytesIO(content), name)


def _login_session(client):
    """在无密码保护模式下模拟登录"""
    with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}):
        client.post('/api/login', json={})


class BilibiliUploadApiParamValidationTest(unittest.TestCase):
    """参数校验测试"""

    def setUp(self):
        web_app.app.config['TESTING'] = True
        web_app.app.config['SECRET_KEY'] = 'test-secret-key'
        self.client = web_app.app.test_client()

    def test_upload_requires_login(self):
        """未登录时返回 401"""
        fake_config = {'password_protection_enabled': True, 'password': 'secret'}
        with patch.object(web_app, 'load_config', return_value=fake_config):
            resp = self.client.post('/api/bilibili/upload', content_type='multipart/form-data')
            self.assertEqual(resp.status_code, 401)

    def test_upload_missing_all_params(self):
        """缺少全部必填参数"""
        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}):
            resp = self.client.post(
                '/api/bilibili/upload',
                content_type='multipart/form-data',
                data={},
            )
            self.assertEqual(resp.status_code, 400)
            data = resp.get_json()
            self.assertFalse(data['success'])
            self.assertIn('errors', data)
            errors_text = ' '.join(data['errors'])
            self.assertIn('title', errors_text)
            self.assertIn('partition_id', errors_text)
            self.assertIn('video', errors_text)
            self.assertIn('cover', errors_text)

    def test_upload_title_too_long(self):
        """标题超出最大长度"""
        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}):
            resp = self.client.post(
                '/api/bilibili/upload',
                content_type='multipart/form-data',
                data={
                    'title': 'x' * 100,
                    'partition_id': '17',
                    'video': _make_fake_video(),
                    'cover': _make_fake_cover(),
                },
            )
            self.assertEqual(resp.status_code, 400)
            data = resp.get_json()
            self.assertTrue(any('最大长度' in e for e in data.get('errors', [])))

    def test_upload_unsupported_video_format(self):
        """不支持的视频格式"""
        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}):
            resp = self.client.post(
                '/api/bilibili/upload',
                content_type='multipart/form-data',
                data={
                    'title': '测试视频',
                    'partition_id': '17',
                    'video': _make_fake_video('test.txt'),
                    'cover': _make_fake_cover(),
                },
            )
            self.assertEqual(resp.status_code, 400)
            data = resp.get_json()
            self.assertTrue(any('video' in e and '不受支持' in e for e in data.get('errors', [])))

    def test_upload_unsupported_cover_format(self):
        """不支持的封面格式"""
        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}):
            resp = self.client.post(
                '/api/bilibili/upload',
                content_type='multipart/form-data',
                data={
                    'title': '测试视频',
                    'partition_id': '17',
                    'video': _make_fake_video(),
                    'cover': _make_fake_cover('cover.gif'),
                },
            )
            self.assertEqual(resp.status_code, 400)
            data = resp.get_json()
            self.assertTrue(any('cover' in e and '不受支持' in e for e in data.get('errors', [])))


class BilibiliUploadApiSyncTest(unittest.TestCase):
    """同步上传测试"""

    def setUp(self):
        web_app.app.config['TESTING'] = True
        web_app.app.config['SECRET_KEY'] = 'test-secret-key'
        self.client = web_app.app.test_client()

    def test_sync_upload_cookie_not_found(self):
        """Cookie 文件不存在时返回 400"""
        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={
            'password_protection_enabled': False,
            'BILIBILI_COOKIES_PATH': '/nonexistent/cookies.json',
        }), \
        patch('modules.bilibili_zones.collect_valid_tids', return_value={'17'}):
            resp = self.client.post(
                '/api/bilibili/upload',
                content_type='multipart/form-data',
                data={
                    'title': '测试视频',
                    'partition_id': '17',
                    'video': _make_fake_video(),
                    'cover': _make_fake_cover(),
                },
            )
            self.assertEqual(resp.status_code, 400)
            data = resp.get_json()
            self.assertIn('Cookie', data['message'])

    @patch('api._do_bilibili_upload')
    @patch('api._resolve_bilibili_cookie_file')
    @patch('api._save_upload_files')
    @patch('api._cleanup_temp_dir')
    def test_sync_upload_success(self, mock_cleanup, mock_save, mock_cookie, mock_upload):
        """同步上传成功"""
        mock_cookie.return_value = ('/fake/cookies.json', None)
        mock_save.return_value = ('/tmp/test', '/tmp/test/video.mp4', '/tmp/test/cover.jpg')
        mock_upload.return_value = (True, {
            'bvid': 'BV1test123',
            'aid': 12345,
            'url': 'https://www.bilibili.com/video/BV1test123',
        })

        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}), \
             patch('modules.bilibili_zones.collect_valid_tids', return_value={'17'}):
            resp = self.client.post(
                '/api/bilibili/upload',
                content_type='multipart/form-data',
                data={
                    'title': '测试视频',
                    'partition_id': '17',
                    'video': _make_fake_video(),
                    'cover': _make_fake_cover(),
                },
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data['success'])
            self.assertEqual(data['data']['bvid'], 'BV1test123')
            self.assertIn('url', data['data'])
            mock_cleanup.assert_called_once()

    @patch('api._do_bilibili_upload')
    @patch('api._resolve_bilibili_cookie_file')
    @patch('api._save_upload_files')
    @patch('api._cleanup_temp_dir')
    def test_sync_upload_failure(self, mock_cleanup, mock_save, mock_cookie, mock_upload):
        """同步上传失败"""
        mock_cookie.return_value = ('/fake/cookies.json', None)
        mock_save.return_value = ('/tmp/test', '/tmp/test/video.mp4', '/tmp/test/cover.jpg')
        mock_upload.return_value = (False, 'bilibili上传异常: 接口返回错误代码：21070')

        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}), \
             patch('modules.bilibili_zones.collect_valid_tids', return_value={'17'}):
            resp = self.client.post(
                '/api/bilibili/upload',
                content_type='multipart/form-data',
                data={
                    'title': '测试视频',
                    'partition_id': '17',
                    'video': _make_fake_video(),
                    'cover': _make_fake_cover(),
                },
            )
            self.assertEqual(resp.status_code, 500)
            data = resp.get_json()
            self.assertFalse(data['success'])
            self.assertIn('上传失败', data['message'])
            mock_cleanup.assert_called_once()


class BilibiliUploadApiAsyncTest(unittest.TestCase):
    """异步上传测试"""

    def setUp(self):
        web_app.app.config['TESTING'] = True
        web_app.app.config['SECRET_KEY'] = 'test-secret-key'
        self.client = web_app.app.test_client()

    @patch('api._do_bilibili_upload')
    @patch('api._resolve_bilibili_cookie_file')
    @patch('api._save_upload_files')
    def test_async_upload_submit_and_poll(self, mock_save, mock_cookie, mock_upload):
        """异步上传提交后通过轮询获取结果"""
        mock_cookie.return_value = ('/fake/cookies.json', None)
        mock_save.return_value = ('/tmp/test', '/tmp/test/video.mp4', '/tmp/test/cover.jpg')
        mock_upload.return_value = (True, {
            'bvid': 'BV1async456',
            'aid': 67890,
            'url': 'https://www.bilibili.com/video/BV1async456',
        })

        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}), \
             patch('modules.bilibili_zones.collect_valid_tids', return_value={'17'}), \
             patch('api._cleanup_temp_dir'):
            # 提交异步任务
            resp = self.client.post(
                '/api/bilibili/upload/async',
                content_type='multipart/form-data',
                data={
                    'title': '异步测试视频',
                    'partition_id': '17',
                    'video': _make_fake_video(),
                    'cover': _make_fake_cover(),
                },
            )
            self.assertEqual(resp.status_code, 202)
            data = resp.get_json()
            self.assertTrue(data['success'])
            self.assertIn('operation_id', data)
            self.assertIn('status_url', data)

            operation_id = data['operation_id']

            # 等待后台线程完成
            import time
            for _ in range(50):
                time.sleep(0.1)
                status_resp = self.client.get(f'/api/bilibili/upload/status/{operation_id}')
                status_data = status_resp.get_json()
                if status_data.get('done'):
                    break

            # 查询状态 - 应已完成
            status_resp = self.client.get(f'/api/bilibili/upload/status/{operation_id}')
            self.assertEqual(status_resp.status_code, 200)
            status_data = status_resp.get_json()
            self.assertTrue(status_data['success'])
            self.assertTrue(status_data['done'])
            self.assertTrue(status_data['upload_success'])
            self.assertEqual(status_data['data']['bvid'], 'BV1async456')

    def test_status_nonexistent_operation(self):
        """查询不存在的操作返回 404"""
        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}):
            resp = self.client.get('/api/bilibili/upload/status/nonexistent-id')
            self.assertEqual(resp.status_code, 404)


class BilibiliPartitionsApiTest(unittest.TestCase):
    """分区列表接口测试"""

    def setUp(self):
        web_app.app.config['TESTING'] = True
        web_app.app.config['SECRET_KEY'] = 'test-secret-key'
        self.client = web_app.app.test_client()

    def test_get_partitions(self):
        """获取分区列表"""
        _login_session(self.client)
        fake_partitions = [
            {
                'category': '知识',
                'partitions': [{
                    'id': '36',
                    'name': '知识',
                    'sub_partitions': [
                        {'id': '201', 'name': '科学科普'},
                        {'id': '124', 'name': '社科·法律·心理'},
                    ]
                }]
            }
        ]
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}), \
             patch.object(web_app, '_build_bilibili_partition_mapping', return_value=fake_partitions):
            resp = self.client.get('/api/bilibili/partitions')
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data['success'])
            self.assertEqual(len(data['partitions']), 1)
            self.assertEqual(data['partitions'][0]['category'], '知识')


class BilibiliUploadTagsParsingTest(unittest.TestCase):
    """标签解析测试"""

    def test_validate_tags_comma_separated(self):
        """逗号分隔标签"""
        errors, params = api_module._validate_upload_params(
            {
                'title': '测试',
                'partition_id': '17',
                'tags': '标签1,标签2,标签3',
            },
            {'video': MagicMock(filename='test.mp4'), 'cover': MagicMock(filename='cover.jpg')}
        )
        self.assertEqual(params['tags'], ['标签1', '标签2', '标签3'])

    def test_validate_tags_json_array(self):
        """JSON 数组标签"""
        errors, params = api_module._validate_upload_params(
            {
                'title': '测试',
                'partition_id': '17',
                'tags': '["科技", "数码"]',
            },
            {'video': MagicMock(filename='test.mp4'), 'cover': MagicMock(filename='cover.jpg')}
        )
        self.assertEqual(params['tags'], ['科技', '数码'])

    def test_validate_tags_max_limit(self):
        """标签超过 12 个时截断"""
        many_tags = ','.join([f'tag{i}' for i in range(20)])
        errors, params = api_module._validate_upload_params(
            {
                'title': '测试',
                'partition_id': '17',
                'tags': many_tags,
            },
            {'video': MagicMock(filename='test.mp4'), 'cover': MagicMock(filename='cover.jpg')}
        )
        self.assertEqual(len(params['tags']), 12)


class BilibiliUploadSeasonTest(unittest.TestCase):
    """上传接口合集参数与加入合集逻辑测试"""

    def setUp(self):
        web_app.app.config['TESTING'] = True
        web_app.app.config['SECRET_KEY'] = 'test-secret-key'
        self.client = web_app.app.test_client()

    def test_validate_season_params_invalid(self):
        """非法的 season_id / section_id 应返回校验错误"""
        fake_files = {
            'video': MagicMock(filename='test.mp4'),
            'cover': MagicMock(filename='cover.jpg'),
        }
        with patch('modules.bilibili_zones.collect_valid_tids', return_value={'17'}):
            for bad_val in ('abc', '0', '-5'):
                errors, _ = api_module._validate_upload_params(
                    {'title': '测试', 'partition_id': '17', 'season_id': bad_val},
                    fake_files,
                )
                self.assertTrue(any('season_id' in e for e in errors), f'期望 {bad_val} 报错')

            errors, _ = api_module._validate_upload_params(
                {'title': '测试', 'partition_id': '17', 'season_id': '100', 'section_id': 'bad'},
                fake_files,
            )
            self.assertTrue(any('section_id' in e for e in errors))

            errors, _ = api_module._validate_upload_params(
                {'title': '测试', 'partition_id': '17', 'section_id': '200'},
                fake_files,
            )
            self.assertTrue(any('同时提供 season_id' in e for e in errors))

    def test_validate_season_params_valid_and_compat(self):
        """正常解析 season_id / section_id 及兼容参数名"""
        fake_files = {
            'video': MagicMock(filename='test.mp4'),
            'cover': MagicMock(filename='cover.jpg'),
        }
        with patch('modules.bilibili_zones.collect_valid_tids', return_value={'17'}):
            errors, params = api_module._validate_upload_params(
                {'title': '测试', 'partition_id': '17', 'season_id': '88888', 'section_id': '99999'},
                fake_files,
            )
            self.assertEqual(errors, [])
            self.assertEqual(params['season_id'], 88888)
            self.assertEqual(params['section_id'], 99999)

            errors2, params2 = api_module._validate_upload_params(
                {
                    'title': '测试',
                    'partition_id': '17',
                    'bilibili_season_id': '12345',
                    'bilibili_section_id': '67890',
                },
                fake_files,
            )
            self.assertEqual(errors2, [])
            self.assertEqual(params2['season_id'], 12345)
            self.assertEqual(params2['section_id'], 67890)

    @patch('modules.bilibili_season.add_video_to_season')
    @patch('modules.bilibili_uploader.BilibiliUploader')
    def test_do_bilibili_upload_with_season_success(self, mock_uploader_cls, mock_add_season):
        """上传成功后自动加入指定合集"""
        mock_uploader = mock_uploader_cls.return_value
        mock_uploader.upload_video.return_value = (True, {
            'bvid': 'BV1season01',
            'aid': 111222,
            'cid': 333444,
            'url': 'https://www.bilibili.com/video/BV1season01',
        })
        mock_add_season.return_value = (True, '成功加入合集')

        params = {
            'title': '合集视频',
            'description': '简介',
            'tags': ['测试'],
            'partition_id': '17',
            'source': '',
            'season_id': 88888,
            'section_id': 99999,
        }
        success, result = api_module._do_bilibili_upload('/tmp/v.mp4', '/tmp/c.jpg', params, '/fake/cookie.json')

        self.assertTrue(success)
        self.assertTrue(result['season_added'])
        self.assertEqual(result['season_id'], 88888)
        self.assertEqual(result['section_id'], 99999)
        self.assertEqual(result['season_message'], '成功加入合集')
        mock_add_season.assert_called_once_with(
            season_id=88888,
            aid=111222,
            bvid='BV1season01',
            cid=333444,
            title='合集视频',
            section_id=99999,
            cookie_file='/fake/cookie.json',
        )

    @patch('modules.bilibili_season.add_video_to_season')
    @patch('modules.bilibili_uploader.BilibiliUploader')
    def test_do_bilibili_upload_season_failure_does_not_fail_upload(self, mock_uploader_cls, mock_add_season):
        """加入合集失败时不影响视频上传成功状态"""
        mock_uploader = mock_uploader_cls.return_value
        mock_uploader.upload_video.return_value = (True, {
            'bvid': 'BV1season02',
            'aid': 555666,
            'cid': 777888,
            'url': 'https://www.bilibili.com/video/BV1season02',
        })
        mock_add_season.return_value = (False, '合集不存在')

        params = {
            'title': '合集视频2',
            'description': '',
            'tags': [],
            'partition_id': '17',
            'source': '',
            'season_id': 12345,
            'section_id': None,
        }
        success, result = api_module._do_bilibili_upload('/tmp/v.mp4', '/tmp/c.jpg', params, '/fake/cookie.json')

        self.assertTrue(success)
        self.assertFalse(result['season_added'])
        self.assertEqual(result['season_id'], 12345)
        self.assertNotIn('section_id', result)
        self.assertEqual(result['season_message'], '合集不存在')

    @patch('api._do_bilibili_upload')
    @patch('api._resolve_bilibili_cookie_file')
    @patch('api._save_upload_files')
    @patch('api._cleanup_temp_dir')
    def test_sync_upload_passes_season_params(self, mock_cleanup, mock_save, mock_cookie, mock_upload):
        """同步上传接口正确解析并传递 season_id 和 section_id"""
        mock_cookie.return_value = ('/fake/cookies.json', None)
        mock_save.return_value = ('/tmp/test', '/tmp/test/video.mp4', '/tmp/test/cover.jpg')
        mock_upload.return_value = (True, {
            'bvid': 'BV1sync999',
            'aid': 999,
            'cid': 888,
            'url': 'https://www.bilibili.com/video/BV1sync999',
            'season_added': True,
            'season_id': 77777,
            'section_id': 66666,
            'season_message': '成功加入合集',
        })

        _login_session(self.client)
        with patch.object(web_app, 'load_config', return_value={'password_protection_enabled': False}), \
             patch('modules.bilibili_zones.collect_valid_tids', return_value={'17'}):
            resp = self.client.post(
                '/api/bilibili/upload',
                content_type='multipart/form-data',
                data={
                    'title': '同步合集测试',
                    'partition_id': '17',
                    'season_id': '77777',
                    'section_id': '66666',
                    'video': _make_fake_video(),
                    'cover': _make_fake_cover(),
                },
            )
            self.assertEqual(resp.status_code, 200)
            data = resp.get_json()
            self.assertTrue(data['success'])
            self.assertTrue(data['data']['season_added'])
            self.assertEqual(data['data']['season_id'], 77777)
            passed_params = mock_upload.call_args[0][2]
            self.assertEqual(passed_params['season_id'], 77777)
            self.assertEqual(passed_params['section_id'], 66666)


if __name__ == '__main__':
    unittest.main()

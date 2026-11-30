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


if __name__ == '__main__':
    unittest.main()

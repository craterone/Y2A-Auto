"""
RESTful API 模块
包含登录认证、任务管理等 RESTful API 端点
"""
import logging
import os
import threading
import time
import uuid
from functools import wraps
from flask import Blueprint, request, jsonify, session

logger = logging.getLogger(__name__)

# 创建 API 蓝图，统一前缀为 /api
api_bp = Blueprint('api', __name__, url_prefix='/api')


def _get_app_module():
    import app as web_app
    return web_app


def api_login_required(f):
    """API 专用的登录验证装饰器，委托给主应用的 login_required"""
    @wraps(f)
    def decorated_function(*args, **kwargs):
        web_app = _get_app_module()
        return web_app.login_required(f)(*args, **kwargs)
    return decorated_function


# ==========================================
# 认证相关 API
# ==========================================

@api_bp.route('/login', methods=['POST'])
@api_bp.route('/auth/login', methods=['POST'])
def api_login():
    """
    RESTful API: 用户登录
    支持 JSON 格式: {"password": "xxx"} 或表单格式
    """
    web_app = _get_app_module()
    config = web_app.load_config()

    # 如果密码保护未启用，直接返回登录成功
    if not config.get('password_protection_enabled'):
        session['logged_in'] = True
        session.permanent = True
        return jsonify({
            'success': True,
            'message': '系统未启用密码保护，登录成功',
            'logged_in': True,
            'password_protection_enabled': False
        }), 200

    sec = web_app._load_security_state()
    now_ts = time.time()

    # 检查是否处于锁定期
    if sec.get('locked_until', 0) and now_ts < sec['locked_until']:
        remaining = int(sec['locked_until'] - now_ts)
        minutes = remaining // 60
        seconds = remaining % 60
        return jsonify({
            'success': False,
            'message': f'登录已被临时锁定，请 {minutes} 分 {seconds} 秒后重试。',
            'locked': True,
            'remaining_seconds': remaining
        }), 423

    # 解析密码字段
    data = request.get_json(silent=True) or {}
    password = None
    if isinstance(data, dict):
        password = data.get('password')
    if not password and request.form:
        password = request.form.get('password')

    stored_password = config.get('password')
    if not stored_password:
        return jsonify({
            'success': False,
            'message': '系统尚未设置密码，无法登录。请在系统设置中设置密码。'
        }), 400

    if not password:
        return jsonify({
            'success': False,
            'message': '密码不能为空'
        }), 400

    if password == stored_password:
        session['logged_in'] = True
        session.permanent = True
        sec.update({'failed_attempts': 0, 'locked_until': 0, 'last_attempt': now_ts})
        web_app._save_security_state(sec)
        web_app._emit_login_event(
            web_app.EVENT_LOGIN_SUCCESS,
            {
                'ip_address': web_app._get_request_ip_address(),
            }
        )
        return jsonify({
            'success': True,
            'message': '登录成功',
            'logged_in': True
        }), 200
    else:
        max_attempts = int(config.get('LOGIN_MAX_FAILED_ATTEMPTS', 5) or 5)
        lock_minutes = int(config.get('LOGIN_LOCKOUT_MINUTES', 15) or 15)
        failed = int(sec.get('failed_attempts', 0) or 0) + 1
        sec['failed_attempts'] = failed
        sec['last_attempt'] = now_ts
        if failed >= max_attempts:
            sec['locked_until'] = now_ts + lock_minutes * 60
            web_app._save_security_state(sec)
            web_app._emit_login_event(
                web_app.EVENT_LOGIN_LOCKED,
                {
                    'ip_address': web_app._get_request_ip_address(),
                    'failed_attempts': failed,
                    'max_attempts': max_attempts,
                    'lock_minutes': lock_minutes,
                }
            )
            return jsonify({
                'success': False,
                'message': f'密码错误次数过多（{failed}/{max_attempts}），已锁定 {lock_minutes} 分钟。',
                'locked': True,
                'remaining_seconds': lock_minutes * 60,
                'remaining_attempts': 0
            }), 423
        else:
            web_app._save_security_state(sec)
            remain = max_attempts - failed
            return jsonify({
                'success': False,
                'message': f'密码错误。还可尝试 {remain} 次后将被锁定。',
                'locked': False,
                'remaining_attempts': remain
            }), 401


@api_bp.route('/logout', methods=['POST'])
@api_bp.route('/auth/logout', methods=['POST'])
def api_logout():
    """RESTful API: 用户注销"""
    session.clear()
    return jsonify({
        'success': True,
        'message': '您已成功退出登录'
    }), 200


@api_bp.route('/auth/status', methods=['GET'])
@api_bp.route('/login/status', methods=['GET'])
def api_auth_status():
    """RESTful API: 查询当前认证状态"""
    web_app = _get_app_module()
    config = web_app.load_config()
    protection_enabled = bool(config.get('password_protection_enabled', False))
    is_logged = ('logged_in' in session) if protection_enabled else True
    return jsonify({
        'success': True,
        'logged_in': is_logged,
        'password_protection_enabled': protection_enabled
    }), 200


# ==========================================
# 任务相关 API
# ==========================================

@api_bp.route('/tasks', methods=['POST'])
@api_bp.route('/tasks/add', methods=['POST'])
@api_login_required
def api_add_task():
    """
    RESTful API: 添加新任务
    支持 JSON 格式:
    {
        "youtube_url": "https://www.youtube.com/watch?v=...",
        "upload_target": "acfun" | "bilibili" | "both",   # 可选，默认使用配置
        "auto_start": true | false                         # 可选，是否添加后立即处理
    }
    同时也兼容 form 提交
    """
    web_app = _get_app_module()
    try:
        data = request.get_json(silent=True) or {}
        if not data and request.form:
            data = request.form.to_dict()

        youtube_url = str(data.get('youtube_url') or '').strip()
        upload_target = data.get('upload_target')
        auto_start = data.get('auto_start')

        if not youtube_url:
            return jsonify({'success': False, 'message': 'YouTube URL不能为空'}), 400

        config = web_app.load_config()
        if not upload_target:
            upload_target = config.get('UPLOAD_TARGET_DEFAULT', 'acfun')
        else:
            upload_target = str(upload_target).strip().lower()

        if upload_target not in ('acfun', 'bilibili', 'both'):
            return jsonify({'success': False, 'message': '无效的投稿平台参数，支持: acfun, bilibili, both'}), 400

        # 判断是否立即启动
        if auto_start is not None:
            if isinstance(auto_start, str):
                should_start = auto_start.lower() in ('true', '1', 'yes')
            else:
                should_start = bool(auto_start)
        else:
            should_start = bool(config.get('AUTO_MODE_ENABLED', False))

        bilibili_season_id = data.get('bilibili_season_id')
        bilibili_section_id = data.get('bilibili_section_id')
        bilibili_season_title = data.get('bilibili_season_title')
        raw_monitor_id = data.get('playlist_monitor_id')

        task_extra_kwargs = {
            'upload_target': upload_target,
            'bilibili_season_id': bilibili_season_id,
            'bilibili_section_id': bilibili_section_id,
            'bilibili_season_title': bilibili_season_title,
        }
        applied_monitor_id = None

        if raw_monitor_id not in (None, ''):
            try:
                applied_monitor_id = int(raw_monitor_id)
            except (TypeError, ValueError):
                return jsonify({'success': False, 'message': '无效的 playlist_monitor_id 参数'}), 400

            from modules.playlist_monitor import playlist_monitor_manager
            monitor_options = playlist_monitor_manager.get_task_creation_options(applied_monitor_id)
            if not monitor_options:
                return jsonify({'success': False, 'message': f'指定的 Playlist 监控不存在: {applied_monitor_id}'}), 404

            task_extra_kwargs = monitor_options
            upload_target = monitor_options['upload_target']

        # 判断是否为播放列表URL
        if 'youtube.com/playlist' in youtube_url or 'youtu.be/playlist' in youtube_url:
            cookies_path = web_app.resolve_cookie_file_path(config.get('YOUTUBE_COOKIES_PATH'), 'youtube')
            video_urls = web_app.extract_video_urls_from_playlist(youtube_url, cookies_path)
            if not video_urls:
                return jsonify({'success': False, 'message': '未能提取到播放列表中的视频'}), 400

            added_count = 0
            task_ids = []
            for url in video_urls:
                task_id = web_app.add_task(url, **task_extra_kwargs)
                if task_id:
                    added_count += 1
                    task_ids.append(task_id)
                    if should_start:
                        web_app.start_task(task_id, config)

            return jsonify({
                'success': True,
                'message': f'已批量添加 {added_count} 个视频任务（来自播放列表）',
                'is_playlist': True,
                'count': added_count,
                'task_ids': task_ids,
                'started': should_start,
                'upload_target': upload_target,
                'playlist_monitor_id': applied_monitor_id,
            }), 201

        # 单个视频
        task_id = web_app.add_task(youtube_url, **task_extra_kwargs)
        if task_id:
            if should_start:
                logger.info(f"API添加任务并立即启动处理: {task_id}")
                web_app.start_task(task_id, config)
                return jsonify({
                    'success': True,
                    'message': '任务已添加并开始处理',
                    'is_playlist': False,
                    'task_id': task_id,
                    'started': True,
                    'upload_target': upload_target,
                    'playlist_monitor_id': applied_monitor_id,
                }), 201
            else:
                return jsonify({
                    'success': True,
                    'message': '任务已添加',
                    'is_playlist': False,
                    'task_id': task_id,
                    'started': False,
                    'upload_target': upload_target,
                    'playlist_monitor_id': applied_monitor_id,
                }), 201
        else:
            return jsonify({'success': False, 'message': '添加任务失败'}), 500

    except Exception as e:
        logger.error(f"API添加任务异常: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'服务器内部错误: {str(e)}'}), 500


def _enrich_task_display(task, web_app):
    if not task or not isinstance(task, dict):
        return task
    if hasattr(web_app, 'get_partition_name'):
        try:
            bili_pid = (
                task.get('selected_partition_id_bilibili') or
                task.get('recommended_partition_id_bilibili') or
                task.get('selected_partition_id') or
                task.get('recommended_partition_id')
            )
            if bili_pid:
                name = web_app.get_partition_name(bili_pid, 'bilibili')
                if name:
                    task['partition_name_bilibili'] = name

            ac_pid = (
                task.get('selected_partition_id_acfun') or
                task.get('recommended_partition_id_acfun') or
                task.get('selected_partition_id') or
                task.get('recommended_partition_id')
            )
            if ac_pid:
                name = web_app.get_partition_name(ac_pid, 'acfun')
                if name:
                    task['partition_name_acfun'] = name
        except Exception as e:
            logger.debug(f"解析分区名称异常: {str(e)}")
    return task


@api_bp.route('/tasks', methods=['GET'])
@api_login_required
def api_get_tasks():
    """
    RESTful API: 获取任务列表（支持分页）
    参数: page (int), per_page (int)
    """
    web_app = _get_app_module()
    try:
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 20, type=int)
        per_page = max(1, min(per_page, 100))  # 限制每页1-100条
        pagination_data = web_app.get_tasks_paginated(page=page, per_page=per_page)
        tasks = pagination_data.get('tasks', [])
        for task in tasks:
            _enrich_task_display(task, web_app)
        return jsonify({
            'success': True,
            'tasks': tasks,
            'total': pagination_data.get('total', 0),
            'page': pagination_data.get('page', page),
            'per_page': pagination_data.get('per_page', per_page),
            'total_pages': pagination_data.get('total_pages', 0)
        }), 200
    except Exception as e:
        logger.error(f"API获取任务列表异常: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'获取任务列表失败: {str(e)}'}), 500


@api_bp.route('/tasks/<task_id>', methods=['GET'])
@api_login_required
def api_get_task(task_id):
    """
    RESTful API: 获取单个任务详情
    """
    web_app = _get_app_module()
    try:
        task = web_app.get_task(task_id)
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'}), 404
        _enrich_task_display(task, web_app)
        return jsonify({
            'success': True,
            'task': task
        }), 200
    except Exception as e:
        logger.error(f"API获取任务详情异常: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'获取任务详情失败: {str(e)}'}), 500


@api_bp.route('/tasks/<task_id>', methods=['DELETE'])
@api_login_required
def api_delete_task(task_id):
    """
    RESTful API: 删除指定任务
    参数: delete_files (bool, 默认 true)
    """
    web_app = _get_app_module()
    try:
        task = web_app.get_task(task_id)
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'}), 404

        delete_files = True
        if request.is_json and request.get_json(silent=True) is not None:
            delete_files = bool(request.get_json().get('delete_files', True))
        elif 'delete_files' in request.args:
            delete_files = request.args.get('delete_files', 'true').lower() in ('true', 'yes', '1', 'on')

        success = web_app.delete_task(task_id, delete_files=delete_files)
        if success:
            return jsonify({
                'success': True,
                'message': '任务已成功删除'
            }), 200
        else:
            return jsonify({
                'success': False,
                'message': '删除任务失败'
            }), 500
    except Exception as e:
        logger.error(f"API删除任务异常: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'删除任务失败: {str(e)}'}), 500


@api_bp.route('/tasks/<task_id>/start', methods=['POST'])
@api_login_required
def api_start_task(task_id):
    """
    RESTful API: 手动启动/重新开始任务（失败任务重启不受风控间隔限制）
    """
    web_app = _get_app_module()
    try:
        task = web_app.get_task(task_id)
        if not task:
            return jsonify({'success': False, 'message': '任务不存在'}), 404

        is_members_only = (
            web_app.is_members_only_task(task)
            if hasattr(web_app, 'is_members_only_task')
            else (
                str(task.get('acfun_upload_response') or '').strip() == 'members-only'
                or str(task.get('bilibili_upload_response') or '').strip() == 'members-only'
            )
        )
        is_long_video = (
            web_app.is_long_video_skipped_task(task)
            if hasattr(web_app, 'is_long_video_skipped_task')
            else (
                str(task.get('acfun_upload_response') or '').strip() == 'long-video'
                or str(task.get('bilibili_upload_response') or '').strip() == 'long-video'
            )
        )
        is_skipped = is_members_only or is_long_video
        allowed = ('pending', 'failed')
        if task['status'] not in allowed and not (is_skipped and task['status'] == 'completed'):
            return jsonify({
                'success': False,
                'message': f'当前任务状态为 {task["status"]}，只有排队中、失败或跳过（members-only / long-video）的任务可以手动启动'
            }), 400

        from modules.config_manager import load_config
        config = load_config()
        success = web_app.start_task(task_id, config, ignore_interval=True)

        if success:
            if is_long_video:
                restart_msg = '已重新启动长视频跳过任务，将忽略时长限制重新处理'
            elif is_members_only:
                restart_msg = '已重新启动 members-only 任务'
            else:
                restart_msg = '任务已重新启动'
            return jsonify({
                'success': True,
                'message': restart_msg
            }), 200
        else:
            return jsonify({
                'success': False,
                'message': '启动任务失败，可能已达并发上限，请稍后再试'
            }), 500
    except Exception as e:
        logger.error(f"API启动任务异常: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'启动任务失败: {str(e)}'}), 500


@api_bp.route('/tasks/batch-delete', methods=['POST'])
@api_login_required
def api_batch_delete_tasks():
    """
    RESTful API: 批量删除指定任务（例如清除当前页任务）
    JSON Body:
      - task_ids (list[str], 必填): 需要删除的任务ID列表
      - delete_files (bool, 可选, 默认 true): 是否同时清理关联文件
    """
    web_app = _get_app_module()
    try:
        data = request.get_json(silent=True)
        if not isinstance(data, dict):
            return jsonify({'success': False, 'message': '请求体必须为 JSON 对象'}), 400

        raw_task_ids = data.get('task_ids')
        if not isinstance(raw_task_ids, list):
            return jsonify({'success': False, 'message': 'task_ids 必须为非空数组'}), 400

        task_ids = []
        seen = set()
        for item in raw_task_ids:
            if not isinstance(item, str):
                continue
            tid = item.strip()
            if tid and tid not in seen:
                seen.add(tid)
                task_ids.append(tid)

        if not task_ids:
            return jsonify({'success': False, 'message': '请提供至少一个有效的任务 ID'}), 400

        if 'delete_files' in data:
            delete_files = bool(data.get('delete_files', True))
        elif 'delete_files' in request.args:
            delete_files = request.args.get('delete_files', 'true').lower() in ('true', 'yes', '1', 'on')
        else:
            delete_files = True

        result = web_app.delete_tasks(task_ids, delete_files=delete_files)
        if result.get('success'):
            deleted_count = result.get('deleted_count', 0)
            deleted_ids = result.get('deleted_ids', [])
            missing_ids = result.get('missing_ids', [])
            if deleted_count == 0:
                message = '所选任务均不存在或已被删除'
            elif missing_ids:
                message = f'已成功删除 {deleted_count} 个任务（{len(missing_ids)} 个不存在或已删除）'
            else:
                message = f'已成功删除 {deleted_count} 个任务'
            return jsonify({
                'success': True,
                'message': message,
                'deleted_count': deleted_count,
                'deleted_ids': deleted_ids,
                'missing_ids': missing_ids,
            }), 200

        return jsonify({
            'success': False,
            'message': f"批量删除任务失败: {result.get('error', '未知错误')}",
        }), 500
    except Exception as e:
        logger.error(f"API批量删除任务异常: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'批量删除任务失败: {str(e)}'}), 500


@api_bp.route('/tasks', methods=['DELETE'])
@api_bp.route('/tasks/clear', methods=['POST', 'DELETE'])
@api_login_required
def api_clear_all_tasks():
    """
    RESTful API: 清空所有任务
    参数: delete_files (bool, 默认 true)
    """
    web_app = _get_app_module()
    try:
        delete_files = True
        if request.is_json and request.get_json(silent=True) is not None:
            delete_files = bool(request.get_json().get('delete_files', True))
        elif 'delete_files' in request.args:
            delete_files = request.args.get('delete_files', 'true').lower() in ('true', 'yes', '1', 'on')

        success = web_app.clear_all_tasks(delete_files=delete_files)
        if success:
            return jsonify({
                'success': True,
                'message': '所有任务已成功清空'
            }), 200
        else:
            return jsonify({
                'success': False,
                'message': '清空任务失败'
            }), 500
    except Exception as e:
        logger.error(f"API清空所有任务异常: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'清空任务失败: {str(e)}'}), 500




# ==========================================
# YouTube 监控 RESTful API
# ==========================================

@api_bp.route('/playlist-monitors', methods=['POST'])
@api_login_required
def api_create_playlist_monitor():
    """
    RESTful API: 创建新的 YouTube 监控（支持播放列表与频道）
    Body (JSON):
    {
        "playlist_id": "PL... / @handle / UC... / URL", # 必填（也支持 source_input / url），播放列表或频道链接/ID
        "check_interval_minutes": 30,                   # 可选，检测时间间隔（分钟），默认30
        "max_concurrency": 1,                           # 可选，最大并发运行任务数，默认1
        "auto_upload": true,                            # 可选，是否自动投稿，默认true
        "custom_description": "统一简介",                # 可选，所有视频投稿时统一使用的简介
        "name_filter_pattern": "Part\\s+\\d+",          # 可选，视频名称正则匹配（仅处理匹配到的视频）
        "name_filter_case_sensitive": false,            # 可选，名称正则是否区分大小写，默认false（忽略大小写）
        "max_duration_minutes": 90,                     # 可选，长视频跳过上限（分钟），默认90，0表示不限制
        "create_bilibili_season": false,                # 可选，是否直接使用 YouTube 播放列表信息创建并绑定新的 Bilibili 合集
        "bilibili_season_title": "可选覆盖合集标题",     # 可选，创建合集时自定义标题（留空则使用 YouTube 播放列表标题）
        "bilibili_season_desc": "可选覆盖合集简介",      # 可选，创建合集时自定义简介（留空则使用 YouTube 播放列表简介）
        "enabled": true,                                # 可选，是否启用监控，默认true
        "custom_title": "我的监控"                       # 可选，自定义名称
    }
    """
    try:
        from modules.playlist_monitor import playlist_monitor_manager
        data = request.get_json(silent=True) or {}
        if not data and request.form:
            data = request.form.to_dict()

        playlist_id_input = data.get('source_input') or data.get('playlist_id') or data.get('url') or ''
        if not playlist_id_input:
            return jsonify({'success': False, 'message': 'YouTube 播放列表或频道链接 / ID 不能为空'}), 400

        check_interval = data.get('check_interval_minutes', 30)
        max_concurrency = data.get('max_concurrency', 1)
        upload_target = 'bilibili'  # 默认固定为 bilibili
        enabled = data.get('enabled', True)
        custom_title = data.get('custom_title') or data.get('title')
        auto_upload = data.get('auto_upload', True)
        custom_description = data.get('custom_description', '')
        bilibili_season_id = data.get('bilibili_season_id')
        bilibili_section_id = data.get('bilibili_section_id')
        bilibili_season_title = data.get('bilibili_season_title')
        bilibili_season_desc = data.get('bilibili_season_desc')
        raw_create_season = data.get('create_bilibili_season', False)
        if isinstance(raw_create_season, str):
            create_bilibili_season = raw_create_season.lower() in ('1', 'true', 'yes')
        else:
            create_bilibili_season = bool(raw_create_season) if raw_create_season is not None else False
        task_interval_minutes = data.get('task_interval_minutes', 15)
        max_import_per_check = data.get('max_import_per_check', 10)
        import_order = data.get('import_order', 'asc')
        max_duration_minutes = data.get('max_duration_minutes', 90)
        title_pattern = data.get('title_pattern', '')
        title_template = data.get('title_template', '')
        name_filter_pattern = data.get('name_filter_pattern', '')
        raw_name_filter_cs = data.get('name_filter_case_sensitive', False)
        if isinstance(raw_name_filter_cs, str):
            name_filter_case_sensitive = raw_name_filter_cs.lower() in ('1', 'true', 'yes')
        else:
            name_filter_case_sensitive = bool(raw_name_filter_cs) if raw_name_filter_cs is not None else False
        custom_tags = data.get('custom_tags') if 'custom_tags' in data else data.get('tags')
        raw_translate_title = data.get('translate_title', False)
        if isinstance(raw_translate_title, str):
            translate_title = raw_translate_title.lower() in ('1', 'true', 'yes')
        else:
            translate_title = bool(raw_translate_title) if raw_translate_title is not None else False

        monitor = playlist_monitor_manager.create_monitor(
            playlist_id_input=playlist_id_input,
            check_interval_minutes=check_interval,
            max_concurrency=max_concurrency,
            upload_target=upload_target,
            enabled=enabled,
            custom_title=custom_title,
            auto_upload=bool(auto_upload),
            custom_description=str(custom_description or '').strip(),
            bilibili_season_id=bilibili_season_id,
            bilibili_section_id=bilibili_section_id,
            bilibili_season_title=bilibili_season_title,
            create_bilibili_season=create_bilibili_season,
            bilibili_season_desc=bilibili_season_desc,
            task_interval_minutes=task_interval_minutes,
            max_import_per_check=max_import_per_check,
            import_order=import_order,
            max_duration_minutes=max_duration_minutes,
            title_pattern=str(title_pattern or '').strip(),
            title_template=str(title_template or '').strip(),
            translate_title=translate_title,
            custom_tags=custom_tags,
            name_filter_pattern=str(name_filter_pattern or '').strip(),
            name_filter_case_sensitive=name_filter_case_sensitive,
        )

        msg = f"成功添加 YouTube 监控：{monitor.get('title', '')}"
        if create_bilibili_season and monitor.get('bilibili_season_id'):
            msg = f"{msg}，已创建并绑定 Bilibili 合集：{monitor.get('bilibili_season_title') or monitor.get('bilibili_season_id')}"

        return jsonify({
            'success': True,
            'message': msg,
            'monitor': monitor
        }), 201

    except ValueError as ve:
        return jsonify({'success': False, 'message': str(ve)}), 400
    except Exception as e:
        logger.error(f"创建 YouTube 监控失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'创建监控失败: {str(e)}'}), 500


@api_bp.route('/playlist-monitors', methods=['GET'])
@api_login_required
def api_get_playlist_monitors():
    """
    RESTful API: 获取所有 Playlist 监控配置列表及实时任务统计
    """
    try:
        from modules.playlist_monitor import playlist_monitor_manager
        monitors = playlist_monitor_manager.get_monitors()
        return jsonify({
            'success': True,
            'monitors': monitors,
            'total': len(monitors)
        }), 200
    except Exception as e:
        logger.error(f"获取 Playlist 监控列表失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'获取监控列表失败: {str(e)}'}), 500


@api_bp.route('/playlist-monitors/<int:monitor_id>', methods=['GET'])
@api_login_required
def api_get_playlist_monitor(monitor_id):
    """
    RESTful API: 获取单个 Playlist 监控配置详情
    """
    try:
        from modules.playlist_monitor import playlist_monitor_manager
        monitor = playlist_monitor_manager.get_monitor(monitor_id)
        if not monitor:
            return jsonify({'success': False, 'message': '监控配置不存在'}), 404
        return jsonify({
            'success': True,
            'monitor': monitor
        }), 200
    except Exception as e:
        logger.error(f"获取 Playlist 监控详情失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'获取详情失败: {str(e)}'}), 500


@api_bp.route('/playlist-monitors/<int:monitor_id>', methods=['PUT', 'PATCH'])
@api_login_required
def api_update_playlist_monitor(monitor_id):
    """
    RESTful API: 修改 Playlist 监控配置（检测周期、最大并发、启用状态等）
    """
    try:
        from modules.playlist_monitor import playlist_monitor_manager
        data = request.get_json(silent=True) or {}
        if not data and request.form:
            data = request.form.to_dict()

        updated = playlist_monitor_manager.update_monitor(monitor_id, data)
        raw_create_season = data.get('create_bilibili_season', False)
        created_flag = (
            raw_create_season.lower() in ('1', 'true', 'yes')
            if isinstance(raw_create_season, str)
            else bool(raw_create_season)
        )
        msg = '监控配置已更新'
        if created_flag and updated.get('bilibili_season_id'):
            msg = f"监控配置已更新，已创建并绑定 Bilibili 合集：{updated.get('bilibili_season_title') or updated.get('bilibili_season_id')}"
        return jsonify({
            'success': True,
            'message': msg,
            'monitor': updated
        }), 200
    except ValueError as ve:
        return jsonify({'success': False, 'message': str(ve)}), 400
    except Exception as e:
        logger.error(f"更新 Playlist 监控失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'更新监控配置失败: {str(e)}'}), 500


@api_bp.route('/playlist-monitors/<int:monitor_id>', methods=['DELETE'])
@api_login_required
def api_delete_playlist_monitor(monitor_id):
    """
    RESTful API: 删除 Playlist 监控配置
    Query/Body: delete_tasks (bool, 可选，是否级联删除生成的任务)
    """
    try:
        from modules.playlist_monitor import playlist_monitor_manager
        delete_tasks = request.args.get('delete_tasks', '').lower() in ('1', 'true', 'yes')
        success = playlist_monitor_manager.delete_monitor(monitor_id, delete_tasks=delete_tasks)
        if not success:
            return jsonify({'success': False, 'message': '监控配置不存在或已删除'}), 404
        return jsonify({
            'success': True,
            'message': '监控已成功删除'
        }), 200
    except Exception as e:
        logger.error(f"删除 Playlist 监控失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'删除监控失败: {str(e)}'}), 500


@api_bp.route('/playlist-monitors/<int:monitor_id>/check', methods=['POST'])
@api_login_required
def api_check_playlist_monitor_now(monitor_id):
    """
    RESTful API: 立即手动触发一次 YouTube Playlist 检测
    """
    try:
        from modules.playlist_monitor import playlist_monitor_manager
        res = playlist_monitor_manager.check_playlist(monitor_id, auto_add=True)
        return jsonify(res), 200
    except ValueError as ve:
        return jsonify({'success': False, 'message': str(ve)}), 400
    except Exception as e:
        logger.error(f"即时检测 Playlist 失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'即时检测失败: {str(e)}'}), 500


@api_bp.route('/playlist-monitors/<int:monitor_id>/tasks', methods=['GET'])
@api_login_required
def api_get_playlist_monitor_tasks(monitor_id):
    """
    RESTful API: 查看该 Playlist 下的所有 Task
    Query 参数:
      - order: 'desc' (时间倒序，最新优先，默认) 或 'asc' (时间顺序，最早优先)
      - page: 页码 (默认1)
      - per_page: 每页数量 (默认20)
      - status: 可选，按任务状态筛选 (pending, downloading, completed, failed 等)
    """
    try:
        from modules.playlist_monitor import playlist_monitor_manager
        order = request.args.get('order', 'desc')
        page = request.args.get('page', 1, type=int)
        per_page = request.args.get('per_page', 20, type=int)
        status = request.args.get('status', type=str)

        result = playlist_monitor_manager.get_playlist_tasks(
            monitor_id=monitor_id,
            order=order,
            status=status,
            page=page,
            per_page=per_page
        )
        return jsonify({
            'success': True,
            **result
        }), 200
    except ValueError as ve:
        return jsonify({'success': False, 'message': str(ve)}), 404
    except Exception as e:
        logger.error(f"获取 Playlist 任务列表失败: {str(e)}", exc_info=True)
        return jsonify({'success': False, 'message': f'获取任务列表失败: {str(e)}'}), 500


@api_bp.route('/playlist-monitors/preview', methods=['POST'])
@api_login_required
def api_preview_playlist():
    """
    RESTful API: 预览 YouTube 监控目标信息（同时支持播放列表和频道，校验链接/ID 并获取标题和封面）
    """
    try:
        from modules.playlist_monitor import playlist_monitor_manager
        data = request.get_json(silent=True) or {}
        raw_input = data.get('source_input') or data.get('playlist_id') or data.get('url') or ''
        if not str(raw_input).strip():
            return jsonify({'success': False, 'message': '请输入 YouTube 播放列表或频道链接 / ID'}), 400

        details = playlist_monitor_manager.resolve_source_details(raw_input)
        return jsonify({
            'success': True,
            'preview': details
        }), 200
    except Exception as e:
        return jsonify({'success': False, 'message': f'解析失败: {str(e)}'}), 400


# ==========================================
# Bilibili 业务扩展 RESTful API
# ==========================================

@api_bp.route('/bilibili/seasons', methods=['GET'])
@api_login_required
def api_get_bilibili_seasons():
    """
    RESTful API: 获取当前登录 UP 主的 Bilibili 稿件合集列表
    Query 参数:
        refresh: 可选，'true' / '1' 强制跳过缓存刷新
    """
    try:
        from modules.bilibili_season import get_user_seasons
        web_app = _get_app_module()
        config = web_app.load_config()
        cookie_file = web_app.resolve_cookie_file_path(config.get('BILIBILI_COOKIES_PATH'), 'bilibili')

        refresh = request.args.get('refresh', '').lower() in ('true', '1', 'yes')
        seasons = get_user_seasons(cookie_file=cookie_file, force_refresh=refresh)
        return jsonify({
            'success': True,
            'seasons': seasons,
            'count': len(seasons)
        }), 200
    except FileNotFoundError:
        return jsonify({
            'success': False,
            'message': '未找到 Bilibili Cookie 文件，请在系统设置中登录 Bilibili'
        }), 404
    except ValueError as ve:
        return jsonify({
            'success': False,
            'message': str(ve)
        }), 400
    except Exception as e:
        logger.error(f"获取 Bilibili 合集失败: {e}", exc_info=True)
        return jsonify({
            'success': False,
            'message': f"获取合集失败: {str(e)}"
        }), 500


@api_bp.route('/bilibili/seasons', methods=['POST'])
@api_login_required
def api_create_bilibili_season():
    """
    RESTful API: 创建新的 Bilibili 稿件合集
    Body (JSON):
    {
        "title": "合集标题",            # 若提供 source_input / playlist_id 则可省略，自动读取 YouTube 播放列表标题
        "desc": "合集简介",             # 可选，留空时若提供 YouTube 源则自动读取简介
        "cover_url": "https://...",    # 可选，远端封面图链接（自动下载并上传到 B 站图床）
        "source_input": "PL... / URL"  # 可选，直接传入 YouTube 播放列表或频道链接/ID，自动读取标题、简介、封面创建合集
    }
    """
    try:
        from modules.bilibili_season import create_season
        from modules.playlist_monitor import playlist_monitor_manager

        data = request.get_json(silent=True) or {}
        if not data and request.form:
            data = request.form.to_dict()

        source_input = str(data.get('source_input') or data.get('playlist_id') or data.get('url') or '').strip()
        title = str(data.get('title') or '').strip()
        desc = data.get('desc') if 'desc' in data else data.get('description')
        cover = str(data.get('cover') or '').strip()
        cover_url = str(data.get('cover_url') or '').strip()

        if source_input:
            details = playlist_monitor_manager.resolve_source_details(source_input)
            if not title:
                title = str(details.get('title') or '').strip()
            if desc is None or not str(desc).strip():
                desc = str(details.get('description') or '').strip()
            if not cover and not cover_url:
                cover_url = str(details.get('thumbnail_url') or '').strip()

        if not title:
            return jsonify({
                'success': False,
                'message': '合集标题不能为空（或请提供有效的 YouTube 播放列表链接/ID）'
            }), 400

        cookie_file, proxy_url = playlist_monitor_manager._resolve_bilibili_cookie_and_proxy()
        season = create_season(
            title=title,
            desc=str(desc or '').strip(),
            cover=cover,
            cover_url=cover_url or None,
            cookie_file=cookie_file,
            proxy_url=proxy_url,
        )
        return jsonify({
            'success': True,
            'message': f"成功创建 Bilibili 合集：{season.get('title', '')}",
            'season': season,
        }), 201
    except FileNotFoundError:
        return jsonify({
            'success': False,
            'message': '未找到 Bilibili Cookie 文件，请在系统设置中登录 Bilibili'
        }), 404
    except ValueError as ve:
        return jsonify({
            'success': False,
            'message': str(ve)
        }), 400
    except Exception as e:
        logger.error(f"创建 Bilibili 合集失败: {e}", exc_info=True)
        return jsonify({
            'success': False,
            'message': f"创建合集失败: {str(e)}"
        }), 500


# ==========================================
# Bilibili 分区列表 API
# ==========================================

@api_bp.route('/bilibili/partitions', methods=['GET'])
@api_login_required
def api_get_bilibili_partitions():
    """
    RESTful API: 获取 Bilibili 视频分区列表
    返回所有可用的视频分区（含子分区），供 upload 接口的 partition_id 参数使用
    """
    try:
        web_app = _get_app_module()
        partitions = web_app._build_bilibili_partition_mapping()
        return jsonify({
            'success': True,
            'partitions': partitions,
        }), 200
    except Exception as e:
        logger.error(f"获取 Bilibili 分区列表失败: {e}", exc_info=True)
        return jsonify({
            'success': False,
            'message': f'获取分区列表失败: {str(e)}'
        }), 500


# ==========================================
# Bilibili 直传视频 API
# ==========================================

# 异步上传操作的内存状态存储
_BILIBILI_UPLOAD_OPERATIONS = {}
_BILIBILI_UPLOAD_OPERATIONS_LOCK = threading.Lock()
_BILIBILI_UPLOAD_OPERATION_TTL_SECONDS = 1800  # 30分钟过期

_BILIBILI_UPLOAD_ALLOWED_VIDEO_EXTENSIONS = {
    '.mp4', '.flv', '.avi', '.wmv', '.mov', '.webm', '.mkv',
}
_BILIBILI_UPLOAD_ALLOWED_COVER_EXTENSIONS = {
    '.jpg', '.jpeg', '.png', '.webp',
}
_BILIBILI_UPLOAD_MAX_TITLE_LENGTH = 80
_BILIBILI_UPLOAD_MAX_DESC_LENGTH = 1000
_BILIBILI_UPLOAD_MAX_TAGS = 12
_BILIBILI_UPLOAD_MAX_TAG_LENGTH = 20


def _cleanup_upload_operations():
    """清理过期的上传操作状态"""
    now_ts = time.time()
    with _BILIBILI_UPLOAD_OPERATIONS_LOCK:
        stale_ids = [
            op_id for op_id, state in _BILIBILI_UPLOAD_OPERATIONS.items()
            if state.get('expires_at') and now_ts >= float(state['expires_at'])
        ]
        for op_id in stale_ids:
            # 清理临时文件
            temp_dir = _BILIBILI_UPLOAD_OPERATIONS[op_id].get('temp_dir')
            if temp_dir and os.path.isdir(temp_dir):
                try:
                    import shutil
                    shutil.rmtree(temp_dir, ignore_errors=True)
                except Exception:
                    pass
            _BILIBILI_UPLOAD_OPERATIONS.pop(op_id, None)


def _update_upload_operation(operation_id, **fields):
    """更新上传操作的状态"""
    _cleanup_upload_operations()
    with _BILIBILI_UPLOAD_OPERATIONS_LOCK:
        state = _BILIBILI_UPLOAD_OPERATIONS.get(operation_id, {})
        state.update(fields)
        state['updated_at'] = time.time()
        if state.get('done') and not state.get('expires_at'):
            state['expires_at'] = state['updated_at'] + _BILIBILI_UPLOAD_OPERATION_TTL_SECONDS
        _BILIBILI_UPLOAD_OPERATIONS[operation_id] = state
        return dict(state)


def _get_upload_operation(operation_id):
    """获取上传操作的状态"""
    _cleanup_upload_operations()
    with _BILIBILI_UPLOAD_OPERATIONS_LOCK:
        state = _BILIBILI_UPLOAD_OPERATIONS.get(operation_id)
        return dict(state) if state else None


def _validate_upload_params(form_data, files):
    """校验直传 Bilibili 参数，返回 (errors_list, parsed_params_dict)"""
    errors = []

    # 标题（必填）
    title = str(form_data.get('title') or '').strip()
    if not title:
        errors.append('title（视频标题）不能为空')
    elif len(title) > _BILIBILI_UPLOAD_MAX_TITLE_LENGTH:
        errors.append(f'title 超过最大长度 {_BILIBILI_UPLOAD_MAX_TITLE_LENGTH} 字符')

    # 分区 ID（必填）
    partition_id = str(form_data.get('partition_id') or '').strip()
    if not partition_id:
        errors.append('partition_id（分区ID）不能为空')
    else:
        try:
            from modules.bilibili_zones import collect_valid_tids
            valid_tids = collect_valid_tids()
            if valid_tids and partition_id not in valid_tids:
                errors.append(f'partition_id（{partition_id}）不是有效的 Bilibili 分区ID，请通过 GET /api/bilibili/partitions 查询可用分区')
        except Exception:
            pass  # 校验失败不阻断

    # 视频文件（必填）
    video_file = files.get('video')
    if not video_file or not getattr(video_file, 'filename', ''):
        errors.append('video（视频文件）不能为空')
    else:
        ext = os.path.splitext(video_file.filename)[1].lower()
        if ext not in _BILIBILI_UPLOAD_ALLOWED_VIDEO_EXTENSIONS:
            errors.append(
                f'video 格式不受支持（{ext}），支持: {", ".join(sorted(_BILIBILI_UPLOAD_ALLOWED_VIDEO_EXTENSIONS))}'
            )

    # 封面图片（必填）
    cover_file = files.get('cover')
    if not cover_file or not getattr(cover_file, 'filename', ''):
        errors.append('cover（封面图片）不能为空')
    else:
        ext = os.path.splitext(cover_file.filename)[1].lower()
        if ext not in _BILIBILI_UPLOAD_ALLOWED_COVER_EXTENSIONS:
            errors.append(
                f'cover 格式不受支持（{ext}），支持: {", ".join(sorted(_BILIBILI_UPLOAD_ALLOWED_COVER_EXTENSIONS))}'
            )

    # 描述（可选）
    description = str(form_data.get('description') or '').strip()
    if len(description) > _BILIBILI_UPLOAD_MAX_DESC_LENGTH:
        errors.append(f'description 超过最大长度 {_BILIBILI_UPLOAD_MAX_DESC_LENGTH} 字符')

    # 标签（可选，逗号分隔或 JSON 数组）
    tags_raw = form_data.get('tags', '')
    tags = []
    if tags_raw:
        import json as json_mod
        if isinstance(tags_raw, list):
            tags = tags_raw
        else:
            try:
                parsed = json_mod.loads(tags_raw)
                if isinstance(parsed, list):
                    tags = parsed
                else:
                    tags = [str(t).strip() for t in str(tags_raw).split(',') if str(t).strip()]
            except (json_mod.JSONDecodeError, ValueError):
                tags = [str(t).strip() for t in str(tags_raw).split(',') if str(t).strip()]

    tags = [str(t).strip()[:_BILIBILI_UPLOAD_MAX_TAG_LENGTH] for t in tags if str(t).strip()]
    tags = tags[:_BILIBILI_UPLOAD_MAX_TAGS]

    # 来源 URL（可选，转载来源）
    source = str(form_data.get('source') or '').strip()

    # 合集 ID 与小节 ID（可选）
    season_id = _parse_optional_positive_int(
        form_data.get('season_id') or form_data.get('bilibili_season_id'),
        'season_id（合集ID）',
        errors,
    )
    section_id = _parse_optional_positive_int(
        form_data.get('section_id') or form_data.get('bilibili_section_id'),
        'section_id（小节ID）',
        errors,
    )
    if section_id is not None and season_id is None:
        errors.append('指定 section_id 时必须同时提供 season_id')

    parsed = {
        'title': title,
        'partition_id': partition_id,
        'description': description,
        'tags': tags,
        'source': source,
        'season_id': season_id,
        'section_id': section_id,
    }
    return errors, parsed


def _parse_optional_positive_int(raw_value, field_label, errors):
    """解析可选的正整数表单参数，非法时向 errors 追加错误信息"""
    text = str(raw_value or '').strip()
    if not text:
        return None
    try:
        val = int(text)
    except (ValueError, TypeError):
        errors.append(f'{field_label}必须为正整数')
        return None
    if val <= 0:
        errors.append(f'{field_label}必须为正整数')
        return None
    return val


def _save_upload_files(video_file, cover_file):
    """将上传文件保存到临时目录，返回 (temp_dir, video_path, cover_path)"""
    from modules.utils import get_app_subdir
    temp_base = get_app_subdir('temp')
    temp_dir = os.path.join(temp_base, f'bilibili_upload_{uuid.uuid4().hex[:12]}')
    os.makedirs(temp_dir, exist_ok=True)

    video_ext = os.path.splitext(video_file.filename)[1].lower()
    video_path = os.path.join(temp_dir, f'video{video_ext}')
    video_file.save(video_path)

    cover_ext = os.path.splitext(cover_file.filename)[1].lower()
    cover_path = os.path.join(temp_dir, f'cover{cover_ext}')
    cover_file.save(cover_path)

    return temp_dir, video_path, cover_path


def _cleanup_temp_dir(temp_dir):
    """安全清理临时目录"""
    if temp_dir and os.path.isdir(temp_dir):
        try:
            import shutil
            shutil.rmtree(temp_dir, ignore_errors=True)
        except Exception:
            pass


def _do_bilibili_upload(video_path, cover_path, params, cookie_file):
    """执行 Bilibili 上传，并在指定合集时尝试加入合集，返回 (success, result_or_error)"""
    from modules.bilibili_uploader import BilibiliUploader

    uploader = BilibiliUploader(cookie_file=cookie_file)
    success, result = uploader.upload_video(
        video_file_path=video_path,
        cover_file_path=cover_path,
        title=params['title'],
        description=params['description'],
        tags=params['tags'],
        partition_id=params['partition_id'],
        youtube_url=params['source'],
        task_id=f'api_upload_{uuid.uuid4().hex[:8]}',
    )

    season_id = params.get('season_id')
    section_id = params.get('section_id')
    if success and isinstance(result, dict) and season_id:
        try:
            from modules.bilibili_season import add_video_to_season
            add_ok, add_msg = add_video_to_season(
                season_id=season_id,
                aid=result.get('aid'),
                bvid=result.get('bvid'),
                cid=result.get('cid'),
                title=params['title'],
                section_id=section_id,
                cookie_file=cookie_file,
            )
            result['season_added'] = bool(add_ok)
            result['season_id'] = season_id
            if section_id:
                result['section_id'] = section_id
            result['season_message'] = add_msg
            if add_ok:
                logger.info(
                    f"直传视频 ({result.get('bvid') or result.get('aid')}) "
                    f"已成功加入 Bilibili 合集 (ID: {season_id})"
                )
            else:
                logger.warning(f"直传视频加入 Bilibili 合集失败 (ID: {season_id}): {add_msg}")
        except Exception as s_exc:
            logger.warning(f"直传视频加入 Bilibili 合集异常 (ID: {season_id}): {s_exc}", exc_info=True)
            result['season_added'] = False
            result['season_id'] = season_id
            if section_id:
                result['section_id'] = section_id
            result['season_message'] = f'添加视频到合集异常: {str(s_exc)}'

    return success, result


def _resolve_bilibili_cookie_file():
    """解析并校验 Bilibili Cookie 文件路径"""
    web_app = _get_app_module()
    config = web_app.load_config()
    cookie_file = web_app.resolve_cookie_file_path(
        config.get('BILIBILI_COOKIES_PATH', 'cookies/bili_cookies.json'),
        'bilibili',
    )
    if not cookie_file or not os.path.isfile(cookie_file):
        return None, '未找到 Bilibili Cookie 文件，请先在设置页登录 Bilibili'
    return cookie_file, None


@api_bp.route('/bilibili/upload', methods=['POST'])
@api_login_required
def api_bilibili_upload():
    """
    RESTful API: 直传视频到 Bilibili（同步，等待上传完成后返回结果）

    请求格式: multipart/form-data
    参数:
        video:        (file, 必填) 视频文件，支持 mp4/flv/avi/wmv/mov/webm/mkv
        cover:        (file, 必填) 封面图片，支持 jpg/jpeg/png/webp
        title:        (string, 必填) 视频标题，最长 80 字符
        partition_id: (string, 必填) Bilibili 分区ID，可通过 GET /api/bilibili/partitions 获取
        description:  (string, 可选) 视频描述，最长 1000 字符
        tags:         (string, 可选) 标签，逗号分隔或 JSON 数组，最多 12 个，每个最长 20 字符
        source:       (string, 可选) 转载来源 URL
        season_id:    (int, 可选) 目标 Bilibili 合集 ID，可通过 GET /api/bilibili/seasons 获取
        section_id:   (int, 可选) 目标合集小节 ID，需与 season_id 配合使用；不传则默认加入第一个小节

    成功返回:
        {
            "success": true,
            "message": "视频上传成功",
            "data": {
                "bvid": "BV1xx...",
                "aid": 123456,
                "url": "https://www.bilibili.com/video/BV1xx..."
            }
        }
    """
    temp_dir = None
    try:
        # 校验参数
        errors, params = _validate_upload_params(request.form, request.files)
        if errors:
            return jsonify({
                'success': False,
                'message': '参数校验失败',
                'errors': errors,
            }), 400

        # 校验 Cookie
        cookie_file, cookie_error = _resolve_bilibili_cookie_file()
        if cookie_error:
            return jsonify({'success': False, 'message': cookie_error}), 400

        # 保存上传文件到临时目录
        temp_dir, video_path, cover_path = _save_upload_files(
            request.files['video'], request.files['cover']
        )

        # 执行上传
        success, result = _do_bilibili_upload(video_path, cover_path, params, cookie_file)

        if success:
            return jsonify({
                'success': True,
                'message': '视频上传成功',
                'data': result,
            }), 200
        else:
            return jsonify({
                'success': False,
                'message': f'上传失败: {result}',
            }), 500

    except Exception as e:
        logger.error(f"Bilibili 直传 API 异常: {e}", exc_info=True)
        return jsonify({
            'success': False,
            'message': f'服务器内部错误: {str(e)}'
        }), 500
    finally:
        _cleanup_temp_dir(temp_dir)


@api_bp.route('/bilibili/upload/async', methods=['POST'])
@api_login_required
def api_bilibili_upload_async():
    """
    RESTful API: 异步直传视频到 Bilibili（立即返回 operation_id，后台上传）

    请求格式: multipart/form-data（参数同 /api/bilibili/upload）

    成功返回:
        {
            "success": true,
            "message": "上传任务已提交",
            "operation_id": "xxxxxxxx-xxxx-...",
            "status_url": "/api/bilibili/upload/status/<operation_id>"
        }

    通过 GET /api/bilibili/upload/status/<operation_id> 轮询上传状态
    """
    try:
        # 校验参数
        errors, params = _validate_upload_params(request.form, request.files)
        if errors:
            return jsonify({
                'success': False,
                'message': '参数校验失败',
                'errors': errors,
            }), 400

        # 校验 Cookie
        cookie_file, cookie_error = _resolve_bilibili_cookie_file()
        if cookie_error:
            return jsonify({'success': False, 'message': cookie_error}), 400

        # 保存上传文件到临时目录
        temp_dir, video_path, cover_path = _save_upload_files(
            request.files['video'], request.files['cover']
        )

        # 创建操作 ID 并初始化状态
        operation_id = str(uuid.uuid4())
        _update_upload_operation(
            operation_id,
            stage='uploading',
            message='上传任务已提交，正在后台处理',
            progress=None,
            done=False,
            success=None,
            data=None,
            error=None,
            temp_dir=temp_dir,
            created_at=time.time(),
        )

        # 后台线程执行上传
        def _background_upload():
            try:
                _update_upload_operation(
                    operation_id,
                    stage='uploading',
                    message='正在上传视频到 Bilibili',
                )
                success, result = _do_bilibili_upload(video_path, cover_path, params, cookie_file)
                if success:
                    _update_upload_operation(
                        operation_id,
                        stage='completed',
                        message='视频上传成功',
                        done=True,
                        success=True,
                        data=result,
                    )
                else:
                    _update_upload_operation(
                        operation_id,
                        stage='failed',
                        message=f'上传失败: {result}',
                        done=True,
                        success=False,
                        error=str(result),
                    )
            except Exception as exc:
                logger.error(f"Bilibili 异步上传失败 [{operation_id}]: {exc}", exc_info=True)
                _update_upload_operation(
                    operation_id,
                    stage='failed',
                    message=f'上传异常: {str(exc)}',
                    done=True,
                    success=False,
                    error=str(exc),
                )
            finally:
                _cleanup_temp_dir(temp_dir)

        upload_thread = threading.Thread(
            target=_background_upload,
            daemon=True,
            name=f'bilibili-api-upload-{operation_id[:8]}'
        )
        upload_thread.start()

        return jsonify({
            'success': True,
            'message': '上传任务已提交',
            'operation_id': operation_id,
            'status_url': f'/api/bilibili/upload/status/{operation_id}',
        }), 202

    except Exception as e:
        logger.error(f"Bilibili 异步上传 API 异常: {e}", exc_info=True)
        return jsonify({
            'success': False,
            'message': f'服务器内部错误: {str(e)}'
        }), 500


@api_bp.route('/bilibili/upload/status/<operation_id>', methods=['GET'])
@api_login_required
def api_bilibili_upload_status(operation_id):
    """
    RESTful API: 查询异步上传操作的状态

    返回:
        {
            "success": true,
            "operation_id": "...",
            "stage": "uploading" | "completed" | "failed",
            "message": "...",
            "done": false,
            "upload_success": null | true | false,
            "data": null | { "bvid": "...", "aid": ..., "url": "..." },
            "error": null | "错误信息"
        }
    """
    state = _get_upload_operation(operation_id)
    if not state:
        return jsonify({
            'success': False,
            'message': '上传操作不存在或已过期',
        }), 404

    return jsonify({
        'success': True,
        'operation_id': operation_id,
        'stage': state.get('stage', 'unknown'),
        'message': state.get('message', ''),
        'done': bool(state.get('done')),
        'upload_success': state.get('success'),
        'data': state.get('data'),
        'error': state.get('error'),
    }), 200



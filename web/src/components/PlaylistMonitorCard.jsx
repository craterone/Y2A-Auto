import React, { useState, useEffect, useCallback, useRef } from 'react';
import { api } from '../api';
import { PlaylistTagInput } from './PlaylistTagInput';

const CREATE_NEW_SEASON_VALUE = '__create_bilibili_season__';

export function PlaylistMonitorCard({ onMonitorCreated, showToast }) {
  const [playlistId, setPlaylistId] = useState('');
  const [checkInterval, setCheckInterval] = useState(30);
  const [maxConcurrency, setMaxConcurrency] = useState(1);
  const [taskIntervalMinutes, setTaskIntervalMinutes] = useState(15);
  const [maxImportPerCheck, setMaxImportPerCheck] = useState(10);
  const [importOrder, setImportOrder] = useState('asc');
  const [maxDurationMinutes, setMaxDurationMinutes] = useState(90);
  const [autoUpload, setAutoUpload] = useState(true);
  const [translateTitle, setTranslateTitle] = useState(false);
  const [customDescription, setCustomDescription] = useState('');
  const [customTags, setCustomTags] = useState([]);
  const [customTitle, setCustomTitle] = useState('');
  const [nameFilterPattern, setNameFilterPattern] = useState('');
  const [nameFilterCaseSensitive, setNameFilterCaseSensitive] = useState(false);
  const [titlePattern, setTitlePattern] = useState('');
  const [titleTemplate, setTitleTemplate] = useState('');
  
  // Bilibili 合集状态
  const [seasons, setSeasons] = useState([]);
  const [loadingSeasons, setLoadingSeasons] = useState(false);
  const [selectedSeasonId, setSelectedSeasonId] = useState('');
  const [newSeasonTitle, setNewSeasonTitle] = useState('');
  const [newSeasonDesc, setNewSeasonDesc] = useState('');
  const hasFetchedRef = useRef(false);

  const [previewData, setPreviewData] = useState(null);
  const [isPreviewing, setIsPreviewing] = useState(false);
  const [isSubmitting, setIsSubmitting] = useState(false);

  // 加载用户已创建的合集列表
  const loadSeasons = useCallback(async (forceRefresh = false) => {
    setLoadingSeasons(true);
    try {
      const res = await api.getBilibiliSeasons(forceRefresh);
      if (res.success && Array.isArray(res.seasons)) {
        setSeasons(res.seasons);
      }
    } catch {
      // 忽略未登录等非阻断错误
    } finally {
      setLoadingSeasons(false);
    }
  }, []);

  useEffect(() => {
    if (!hasFetchedRef.current) {
      hasFetchedRef.current = true;
      loadSeasons(false);
    }
  }, [loadSeasons]);

  // 尝试自动提取播放列表ID
  const handleInputChange = (e) => {
    const val = e.target.value;
    setPlaylistId(val);
    setPreviewData(null);
  };

  // 预览 YouTube 监控目标信息（播放列表或频道）
  const handlePreview = async () => {
    if (!playlistId.trim()) {
      showToast('请输入 YouTube 播放列表或频道链接 / ID', 'warning');
      return;
    }
    setIsPreviewing(true);
    try {
      const res = await api.previewPlaylist(playlistId.trim());
      if (res.success && res.preview) {
        setPreviewData(res.preview);
        if (!customTitle && res.preview.title) {
          setCustomTitle(res.preview.title);
        }
        const typeLabel = res.preview.source_type === 'channel' ? '频道' : '播放列表';
        showToast(`已成功获取${typeLabel}信息: ${res.preview.title}`, 'success');
      }
    } catch (err) {
      showToast(err.message || '预览获取失败，请确认 API Key 及链接/ID 是否正确', 'error');
    } finally {
      setIsPreviewing(false);
    }
  };

  // 提交添加监控
  const handleSubmit = async (e) => {
    e.preventDefault();
    if (!playlistId.trim()) {
      showToast('请输入 YouTube 播放列表或频道链接 / ID', 'warning');
      return;
    }

    const interval = parseInt(checkInterval, 10);
    if (isNaN(interval) || interval < 5) {
      showToast('检测时间间隔不能少于 5 分钟', 'warning');
      return;
    }

    const concurrency = parseInt(maxConcurrency, 10);
    if (isNaN(concurrency) || concurrency < 1) {
      showToast('最大并发任务数至少为 1', 'warning');
      return;
    }

    const taskInterval = parseInt(taskIntervalMinutes, 10);
    const maxImport = parseInt(maxImportPerCheck, 10);
    const maxDuration = parseInt(maxDurationMinutes, 10);
    if (isNaN(maxDuration) || maxDuration < 0) {
      showToast('长视频跳过上限不能小于 0 分钟（0 表示不限制）', 'warning');
      return;
    }

    setIsSubmitting(true);
    try {
      const isCreateNewSeason = selectedSeasonId === CREATE_NEW_SEASON_VALUE;
      const matchedSeason = isCreateNewSeason
        ? null
        : seasons.find((s) => String(s.season_id) === String(selectedSeasonId));
      const firstSection = matchedSeason?.sections?.[0];

      const res = await api.createPlaylistMonitor({
        source_input: playlistId.trim(),
        playlist_id: playlistId.trim(),
        check_interval_minutes: interval,
        max_concurrency: concurrency,
        upload_target: 'bilibili',
        auto_upload: autoUpload,
        translate_title: translateTitle,
        custom_description: customDescription.trim(),
        enabled: true,
        custom_title: customTitle.trim() || undefined,
        create_bilibili_season: isCreateNewSeason,
        bilibili_season_id: matchedSeason ? matchedSeason.season_id : undefined,
        bilibili_section_id: firstSection ? firstSection.section_id : undefined,
        bilibili_season_title: isCreateNewSeason
          ? (newSeasonTitle.trim() || undefined)
          : (matchedSeason ? matchedSeason.title : undefined),
        bilibili_season_desc: isCreateNewSeason
          ? (newSeasonDesc.trim() || undefined)
          : undefined,
        task_interval_minutes: isNaN(taskInterval) ? 15 : Math.max(0, taskInterval),
        max_import_per_check: isNaN(maxImport) ? 10 : Math.max(0, maxImport),
        import_order: importOrder === 'desc' ? 'desc' : 'asc',
        max_duration_minutes: Math.max(0, maxDuration),
        name_filter_pattern: nameFilterPattern.trim() || undefined,
        name_filter_case_sensitive: nameFilterCaseSensitive,
        title_pattern: titlePattern.trim() || undefined,
        title_template: titleTemplate.trim() || undefined,
        custom_tags: customTags,
      });

      if (res.success) {
        showToast(res.message || 'YouTube 监控添加成功，系统将自动检测拉取！', 'success');
        if (isCreateNewSeason) {
          api.invalidateBilibiliSeasonsCache();
          loadSeasons(true);
        }
        setPlaylistId('');
        setCustomTitle('');
        setCustomDescription('');
        setCustomTags([]);
        setNameFilterPattern('');
        setNameFilterCaseSensitive(false);
        setTitlePattern('');
        setTitleTemplate('');
        setAutoUpload(true);
        setTranslateTitle(false);
        setSelectedSeasonId('');
        setNewSeasonTitle('');
        setNewSeasonDesc('');
        setPreviewData(null);
        setCheckInterval(30);
        setMaxConcurrency(1);
        setTaskIntervalMinutes(15);
        setMaxImportPerCheck(10);
        setImportOrder('asc');
        setMaxDurationMinutes(90);
        if (onMonitorCreated) {
          onMonitorCreated(res.monitor);
        }
      }
    } catch (err) {
      showToast(err.message || '创建监控失败', 'error');
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className="card playlist-monitor-card" style={{ marginBottom: '24px' }}>
      <div className="card-header" style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: '10px' }}>
          <span style={{ fontSize: '1.4rem' }}>📡</span>
          <div>
            <h2 style={{ fontSize: '1.15rem', fontWeight: 600, margin: 0 }}>添加 YouTube 监控</h2>
            <p style={{ margin: 0, fontSize: '0.8rem', color: 'var(--text-dim)' }}>
              自动定时轮询 YouTube 播放列表或频道新视频，支持名称正则过滤、并发限流并自动发布投稿
            </p>
          </div>
        </div>
        <span className="badge" style={{ background: 'rgba(56, 189, 248, 0.15)', color: '#38bdf8', border: '1px solid rgba(56, 189, 248, 0.3)' }}>
          YouTube API v3
        </span>
      </div>

      <form onSubmit={handleSubmit} style={{ marginTop: '16px' }}>
        {/* 监控目标输入行 */}
        <div className="form-group" style={{ marginBottom: '16px' }}>
          <label style={{ display: 'block', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
            YouTube 播放列表 / 频道链接或 ID <span style={{ color: '#ef4444' }}>*</span>
          </label>
          <div style={{ display: 'flex', gap: '8px' }}>
            <input
              type="text"
              className="input-field"
              placeholder="支持播放列表链接/PL... 或 频道链接/@handle/UC...（同一源可建多条不同正则监控）"
              value={playlistId}
              onChange={handleInputChange}
              disabled={isSubmitting}
              style={{ flex: 1 }}
            />
            <button
              type="button"
              className="btn btn-secondary"
              onClick={handlePreview}
              disabled={isPreviewing || !playlistId.trim()}
              style={{ whiteSpace: 'nowrap', padding: '0 16px' }}
            >
              {isPreviewing ? '解析中...' : '🔍 解析目标'}
            </button>
          </div>
        </div>

        {/* 预览结果卡片 */}
        {previewData && (
          <div style={{
            background: 'rgba(255, 255, 255, 0.03)',
            border: '1px solid rgba(255, 255, 255, 0.1)',
            borderRadius: '10px',
            padding: '12px 16px',
            marginBottom: '16px',
            display: 'flex',
            gap: '14px',
            alignItems: 'center',
          }}>
            {previewData.thumbnail_url && (
              <img
                src={previewData.thumbnail_url}
                alt="cover"
                style={{ width: '88px', height: '52px', objectFit: 'contain', background: 'rgba(15, 23, 42, 0.7)', borderRadius: '6px' }}
              />
            )}
            <div style={{ flex: 1, minWidth: 0 }}>
              <div style={{ fontSize: '0.9rem', fontWeight: 600, color: '#f1f5f9', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                {previewData.title}
              </div>
              <div style={{ fontSize: '0.75rem', color: 'var(--text-dim)', marginTop: '2px' }}>
                {previewData.source_type === 'channel'
                  ? `频道标识: ${previewData.source_input || previewData.channel_id || '未知'} · 约 ${previewData.item_count || 0} 个视频`
                  : `频道: ${previewData.channel_title || '未知'} · 共计 ${previewData.item_count || 0} 个视频`}
              </div>
            </div>
            <span style={{ fontSize: '0.75rem', padding: '3px 8px', borderRadius: '4px', background: 'rgba(34, 197, 94, 0.15)', color: '#4ade80' }}>
              {previewData.source_type === 'channel' ? '有效频道' : '有效播放列表'}
            </span>
          </div>
        )}

        {/* 自定义名称 */}
        <div className="form-group" style={{ marginBottom: '16px' }}>
          <label style={{ display: 'block', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
            监控标题备注（可选）
          </label>
          <input
            type="text"
            className="input-field"
            placeholder="留空则自动使用播放列表或频道原名称"
            value={customTitle}
            onChange={(e) => setCustomTitle(e.target.value)}
            disabled={isSubmitting}
          />
        </div>

        {/* 视频“名称”正则匹配过滤 */}
        <div className="form-group" style={{
          marginBottom: '16px',
          background: 'rgba(14, 165, 233, 0.05)',
          border: '1px solid rgba(14, 165, 233, 0.25)',
          padding: '14px 16px',
          borderRadius: '8px',
        }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '8px', marginBottom: '8px' }}>
            <label style={{ display: 'flex', alignItems: 'center', gap: '6px', fontSize: '0.85rem', fontWeight: 500, margin: 0 }}>
              <span>🎯</span> 视频“名称”正则匹配（可选）
              <span className="badge" style={{ background: 'rgba(14, 165, 233, 0.2)', color: '#38bdf8', fontSize: '0.65rem', padding: '1px 6px' }}>仅处理匹配视频</span>
            </label>
            <label style={{ display: 'inline-flex', alignItems: 'center', gap: '6px', cursor: 'pointer', fontSize: '0.8rem', color: '#e2e8f0' }}>
              <input
                type="checkbox"
                checked={nameFilterCaseSensitive}
                onChange={(e) => setNameFilterCaseSensitive(e.target.checked)}
                disabled={isSubmitting}
                style={{ width: '15px', height: '15px', cursor: 'pointer' }}
              />
              <span>区分大小写（默认忽略大小写）</span>
            </label>
          </div>
          <input
            type="text"
            className="input-field"
            placeholder={'留空则处理全部视频，例如: Animal Farm|Episode\\s*\\d+'}
            value={nameFilterPattern}
            onChange={(e) => setNameFilterPattern(e.target.value)}
            disabled={isSubmitting}
            style={{ width: '100%', fontFamily: 'monospace', fontSize: '0.85rem' }}
          />
          <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '6px', display: 'block' }}>
            配置后，仅处理 YouTube 原视频名称匹配该正则表达式的视频；不匹配的视频会直接跳过且不写入历史，后续修改正则后可自动补抓。
          </span>
        </div>

        {/* 参数设置栅格：检测时间、最大并发、投稿目标 */}
        <div style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))',
          gap: '16px',
          marginBottom: '20px'
        }}>
          {/* 检测时间 */}
          <div className="form-group">
            <label style={{ display: 'block', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
              ⏱️ 检测时间间隔 (分钟)
            </label>
            <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
              <input
                type="number"
                min="5"
                max="1440"
                className="input-field"
                value={checkInterval}
                onChange={(e) => setCheckInterval(e.target.value)}
                disabled={isSubmitting}
                style={{ width: '100%' }}
              />
            </div>
            <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '4px', display: 'block' }}>
              默认 30 分钟轮询一次新视频
            </span>
          </div>

          {/* 最大并发 */}
          <div className="form-group">
            <label style={{ display: 'block', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
              ⚡ 最大并发任务数
            </label>
            <input
              type="number"
              min="1"
              max="10"
              className="input-field"
              value={maxConcurrency}
              onChange={(e) => setMaxConcurrency(e.target.value)}
              disabled={isSubmitting}
              style={{ width: '100%' }}
            />
            <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '4px', display: 'block' }}>
              该监控下同时处于运行中(Task)的上限
            </span>
          </div>

          {/* 默认投稿平台 */}
          <div className="form-group">
            <label style={{ display: 'block', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
              🎯 投稿目标平台
            </label>
            <div style={{
              display: 'flex',
              alignItems: 'center',
              gap: '8px',
              padding: '8px 12px',
              background: 'rgba(56, 189, 248, 0.08)',
              borderRadius: '6px',
              border: '1px solid rgba(56, 189, 248, 0.2)',
              color: '#38bdf8',
              fontSize: '0.88rem',
              fontWeight: 500,
            }}>
              <span>📺 哔哩哔哩 (Bilibili)</span>
              <span className="badge" style={{ background: 'rgba(56, 189, 248, 0.2)', color: '#38bdf8', fontSize: '0.7rem' }}>
                默认专属
              </span>
            </div>
            <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '4px', display: 'block' }}>
              监控检测到的新视频将默认发布投稿至 B站
            </span>
          </div>
        </div>

        {/* 防风控与分批导入设置 */}
        <div style={{
          display: 'grid',
          gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))',
          gap: '16px',
          marginBottom: '20px',
          padding: '14px 16px',
          background: 'rgba(234, 179, 8, 0.04)',
          borderRadius: '8px',
          border: '1px solid rgba(234, 179, 8, 0.15)'
        }}>
          {/* 任务执行间隔 */}
          <div className="form-group">
            <label style={{ display: 'flex', alignItems: 'center', gap: '6px', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
              <span>🛡️ 任务执行间隔 (分钟)</span>
              <span className="badge" style={{ background: 'rgba(234, 179, 8, 0.2)', color: '#facc15', fontSize: '0.65rem', padding: '1px 5px' }}>防风控</span>
            </label>
            <input
              type="number"
              min="0"
              max="1440"
              className="input-field"
              value={taskIntervalMinutes}
              onChange={(e) => setTaskIntervalMinutes(e.target.value)}
              disabled={isSubmitting}
              style={{ width: '100%' }}
            />
            <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '4px', display: 'block' }}>
              上一任务完成后冷却指定时间再执行下一个（推荐 15~30 分钟，0 为不间隔）
            </span>
          </div>

          {/* 单次导入上限 */}
          <div className="form-group">
            <label style={{ display: 'block', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
              📦 单次检测导入上限 (个)
            </label>
            <input
              type="number"
              min="0"
              max="500"
              className="input-field"
              value={maxImportPerCheck}
              onChange={(e) => setMaxImportPerCheck(e.target.value)}
              disabled={isSubmitting}
              style={{ width: '100%' }}
            />
            <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '4px', display: 'block' }}>
              单次最多导入的任务数（默认 10，0 为全量导入），剩余视频后续轮询分批导入
            </span>
          </div>

          {/* 导入顺序 */}
          <div className="form-group">
            <label style={{ display: 'block', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
              ↕️ 导入视频顺序
            </label>
            <select
              className="input-field"
              value={importOrder}
              onChange={(e) => setImportOrder(e.target.value)}
              disabled={isSubmitting}
              style={{ width: '100%', height: '38px', cursor: 'pointer' }}
            >
              <option value="asc">正序：按发布时间从旧到新 (推荐，适合系列/第1集优先)</option>
              <option value="desc">倒序：按发布时间从新到旧 (最新视频优先)</option>
            </select>
            <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '4px', display: 'block' }}>
              当发现多个新视频时优先入库的顺序
            </span>
          </div>

          {/* 长视频跳过上限 */}
          <div className="form-group">
            <label style={{ display: 'flex', alignItems: 'center', gap: '6px', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
              <span>⏳ 长视频跳过上限 (分钟)</span>
              <span className="badge" style={{ background: 'rgba(234, 179, 8, 0.2)', color: '#facc15', fontSize: '0.65rem', padding: '1px 5px' }}>默认 90 分钟</span>
            </label>
            <input
              type="number"
              min="0"
              max="10080"
              className="input-field"
              value={maxDurationMinutes}
              onChange={(e) => setMaxDurationMinutes(e.target.value)}
              disabled={isSubmitting}
              style={{ width: '100%' }}
            />
            <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '4px', display: 'block' }}>
              超过该时长的视频自动跳过（标记 long-video，默认 90 分钟，0 为不限制）
            </span>
          </div>
        </div>

        {/* 自动投稿开关 */}
        <div className="form-group" style={{
          marginBottom: '16px',
          background: 'rgba(255, 255, 255, 0.02)',
          padding: '12px 16px',
          borderRadius: '8px',
          border: '1px solid rgba(255, 255, 255, 0.06)'
        }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: '10px', cursor: 'pointer', fontSize: '0.88rem', fontWeight: 500 }}>
            <input
              type="checkbox"
              checked={autoUpload}
              onChange={(e) => setAutoUpload(e.target.checked)}
              disabled={isSubmitting}
              style={{ width: '16px', height: '16px', cursor: 'pointer' }}
            />
            <span style={{ color: '#f1f5f9' }}>🚀 启用自动投稿（默认开启）</span>
          </label>
          <span style={{ fontSize: '0.75rem', color: 'var(--text-dim)', marginLeft: '26px', marginTop: '4px', display: 'block' }}>
            开启后，检测到的新视频将在前置处理完成后自动提交投稿至 Bilibili；若关闭，视频处理完毕后将停留在“准备上传”状态待人工确认发布。
          </span>
        </div>

        {/* 自动翻译标题开关 */}
        <div className="form-group" style={{
          marginBottom: '16px',
          background: 'rgba(255, 255, 255, 0.02)',
          padding: '12px 16px',
          borderRadius: '8px',
          border: '1px solid rgba(255, 255, 255, 0.06)'
        }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: '10px', cursor: 'pointer', fontSize: '0.88rem', fontWeight: 500 }}>
            <input
              type="checkbox"
              checked={translateTitle}
              onChange={(e) => setTranslateTitle(e.target.checked)}
              disabled={isSubmitting}
              style={{ width: '16px', height: '16px', cursor: 'pointer' }}
            />
            <span style={{ color: '#f1f5f9' }}>🌐 开启自动翻译标题（默认关闭）</span>
          </label>
          <span style={{ fontSize: '0.75rem', color: 'var(--text-dim)', marginLeft: '26px', marginTop: '4px', display: 'block' }}>
            默认关闭。开启后，检测到的新视频将通过 AI 自动将原外文标题翻译为中文；关闭时保留原标题发布（或优先使用下方设置的正则替换规则）。
          </span>
        </div>

        {/* 关联 Bilibili 合集配置 */}
        <div className="form-group" style={{
          marginBottom: '16px',
          background: 'rgba(56, 189, 248, 0.04)',
          border: '1px solid rgba(56, 189, 248, 0.2)',
          padding: '14px 16px',
          borderRadius: '8px',
        }}>
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
            <label style={{ display: 'flex', alignItems: 'center', gap: '6px', fontSize: '0.85rem', fontWeight: 500, margin: 0 }}>
              <span>📚</span> 绑定 Bilibili 投稿合集（可选）
            </label>
            <button
              type="button"
              className="btn btn-secondary"
              onClick={() => loadSeasons(true)}
              disabled={loadingSeasons || isSubmitting}
              style={{ padding: '2px 8px', fontSize: '0.75rem', height: '26px' }}
              title="重新向 B 站拉取最新合集列表"
            >
              {loadingSeasons ? '加载中...' : '🔄 刷新合集'}
            </button>
          </div>

          <select
            className="input-field"
            value={selectedSeasonId}
            onChange={(e) => {
              const val = e.target.value;
              setSelectedSeasonId(val);
              if (val !== CREATE_NEW_SEASON_VALUE) {
                setNewSeasonTitle('');
                setNewSeasonDesc('');
              }
            }}
            disabled={isSubmitting || loadingSeasons}
            style={{ width: '100%', background: 'rgba(15, 23, 42, 0.6)' }}
          >
            <option value="">不加入合集（普通独立投稿）</option>
            <option value={CREATE_NEW_SEASON_VALUE}>✨ 创建 bilibili合集（使用 YouTube 播放列表信息）</option>
            {seasons.map((s) => (
              <option key={s.season_id} value={s.season_id}>
                {s.title} {s.ep_num !== undefined ? `(已收录 ${s.ep_num} 话)` : ''}
              </option>
            ))}
          </select>

          {selectedSeasonId === CREATE_NEW_SEASON_VALUE && (
            <div style={{
              marginTop: '10px',
              padding: '12px',
              borderRadius: '8px',
              background: 'rgba(168, 85, 247, 0.08)',
              border: '1px solid rgba(168, 85, 247, 0.3)',
              display: 'flex',
              flexDirection: 'column',
              gap: '10px',
            }}>
              <div style={{ fontSize: '0.8rem', color: '#e9d5ff', lineHeight: 1.5 }}>
                ✨ 提交监控时，系统将直接使用该 YouTube 播放列表的<strong>标题、简介与封面图</strong>在 Bilibili 创建新合集，并自动绑定到此监控；后续投稿视频都会自动收录至该新合集中。
              </div>

              {previewData && (
                <div style={{
                  display: 'flex',
                  gap: '10px',
                  alignItems: 'center',
                  padding: '8px 10px',
                  borderRadius: '6px',
                  background: 'rgba(15, 23, 42, 0.5)',
                  border: '1px solid rgba(255, 255, 255, 0.08)',
                }}>
                  {previewData.thumbnail_url && (
                    <img
                      src={previewData.thumbnail_url}
                      alt="season-cover"
                      style={{ width: '64px', height: '40px', objectFit: 'contain', background: 'rgba(15, 23, 42, 0.7)', borderRadius: '4px', flexShrink: 0 }}
                    />
                  )}
                  <div style={{ minWidth: 0, flex: 1 }}>
                    <div style={{ fontSize: '0.78rem', fontWeight: 600, color: '#f8fafc', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                      将创建合集：{newSeasonTitle.trim() || previewData.title}
                    </div>
                    <div style={{ fontSize: '0.72rem', color: 'var(--text-dim)', whiteSpace: 'nowrap', overflow: 'hidden', textOverflow: 'ellipsis' }}>
                      简介：{newSeasonDesc.trim() || previewData.description || '（播放列表无简介）'}
                    </div>
                  </div>
                </div>
              )}

              <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(220px, 1fr))', gap: '10px' }}>
                <div>
                  <label style={{ display: 'block', fontSize: '0.75rem', color: 'var(--text-dim)', marginBottom: '4px' }}>
                    自定义合集标题（可选，留空使用 YouTube 播放列表标题）
                  </label>
                  <input
                    type="text"
                    className="input-field"
                    maxLength={50}
                    placeholder={previewData?.title ? `默认：${previewData.title}` : '留空则自动使用 YouTube 播放列表标题'}
                    value={newSeasonTitle}
                    onChange={(e) => setNewSeasonTitle(e.target.value)}
                    disabled={isSubmitting}
                    style={{ width: '100%', fontSize: '0.82rem' }}
                  />
                </div>
                <div>
                  <label style={{ display: 'block', fontSize: '0.75rem', color: 'var(--text-dim)', marginBottom: '4px' }}>
                    自定义合集简介（可选，留空使用 YouTube 播放列表简介）
                  </label>
                  <input
                    type="text"
                    className="input-field"
                    maxLength={256}
                    placeholder={previewData?.description ? `默认：${previewData.description.slice(0, 40)}` : '留空则自动使用 YouTube 播放列表简介'}
                    value={newSeasonDesc}
                    onChange={(e) => setNewSeasonDesc(e.target.value)}
                    disabled={isSubmitting}
                    style={{ width: '100%', fontSize: '0.82rem' }}
                  />
                </div>
              </div>
            </div>
          )}

          <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '6px', display: 'block' }}>
            {selectedSeasonId === CREATE_NEW_SEASON_VALUE
              ? '✨ 已选择自动创建 bilibili合集：提交后将用 YouTube 播放列表信息建好新合集，后续投稿均自动加入该合集。'
              : selectedSeasonId
                ? '✨ 绑定后，该监控自动拉取并发布的所有视频，都将归入此合集中！'
                : '选择已有合集或“创建 bilibili合集”后，监控自动发布的视频将自动收录入对应合集；未配置则作为独立视频发布。'}
          </span>
        </div>

        {/* 标题替换规则 (title_pattern + title_template) */}
        <div className="form-group" style={{
          marginBottom: '20px',
          background: 'rgba(168, 85, 247, 0.04)',
          border: '1px solid rgba(168, 85, 247, 0.2)',
          padding: '14px 16px',
          borderRadius: '8px',
        }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: '6px', fontSize: '0.85rem', fontWeight: 500, marginBottom: '10px' }}>
            <span>🔤</span> 标题格式替换规则（可选）
            <span className="badge" style={{ background: 'rgba(168, 85, 247, 0.2)', color: '#c084fc', fontSize: '0.65rem', padding: '1px 5px' }}>正则</span>
          </label>

          <div style={{ marginBottom: '10px' }}>
            <label style={{ display: 'block', fontSize: '0.8rem', color: 'var(--text-dim)', marginBottom: '4px' }}>
              匹配模式（正则表达式，留空则全匹配）
            </label>
            <input
              type="text"
              className="input-field"
              placeholder={'留空为全匹配（标题即为{1}），或如: Part (\\d+)'}
              value={titlePattern}
              onChange={(e) => setTitlePattern(e.target.value)}
              disabled={isSubmitting}
              style={{ width: '100%', fontFamily: 'monospace', fontSize: '0.85rem' }}
            />
          </div>

          <div>
            <label style={{ display: 'block', fontSize: '0.8rem', color: 'var(--text-dim)', marginBottom: '4px' }}>
              替换模板（用 {'{1}'} 引用捕获组或完整标题）
            </label>
            <input
              type="text"
              className="input-field"
              placeholder={'例如: 跟着《动物庄园》学英语｜深度精听第 {1} 集'}
              value={titleTemplate}
              onChange={(e) => setTitleTemplate(e.target.value)}
              disabled={isSubmitting}
              style={{ width: '100%', fontSize: '0.85rem' }}
            />
          </div>

          <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '6px', display: 'block' }}>
            可与自动翻译同时开启（先翻译后正则替换）。正则表达式留空时为全匹配，翻译后的标题等于 {'{1}'}。
          </span>
        </div>

        {/* 预设视频标签 (Tags) */}
        <div className="form-group" style={{ marginBottom: '20px' }}>
          <label style={{ display: 'flex', alignItems: 'center', gap: '6px', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
            <span>🏷️ 预设视频标签（可选）</span>
            <span className="badge" style={{ background: 'rgba(56, 189, 248, 0.15)', color: '#38bdf8', fontSize: '0.65rem', padding: '1px 5px' }}>可缓存</span>
          </label>
          <PlaylistTagInput
            tags={customTags}
            onChange={setCustomTags}
            disabled={isSubmitting}
          />
          <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '6px', display: 'block' }}>
            配置后，该监控下检测到的新视频在发布到 B 站时将统一使用上述标签，并自动跳过 AI 标签生成；若留空则由系统自动推荐生成标签。
          </span>
        </div>

        {/* 统一投稿简介 (Description) */}
        <div className="form-group" style={{ marginBottom: '20px' }}>
          <label style={{ display: 'block', fontSize: '0.85rem', fontWeight: 500, marginBottom: '6px' }}>
            📝 统一投稿简介 (Description，可选)
          </label>
          <textarea
            className="input-field"
            rows={3}
            placeholder="可选。配置后，该监控下的所有视频在投稿时都将统一使用此简介，并自动跳过大模型简介翻译"
            value={customDescription}
            onChange={(e) => setCustomDescription(e.target.value)}
            disabled={isSubmitting}
            style={{ width: '100%', resize: 'vertical' }}
          />
          <span style={{ fontSize: '0.72rem', color: 'var(--text-dim)', marginTop: '4px', display: 'block' }}>
            若留空，则使用原视频简介或由 AI 翻译生成简介
          </span>
        </div>

        {/* 底部提交动作 */}
        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: '12px' }}>
          <button
            type="submit"
            className="btn btn-primary"
            disabled={isSubmitting || !playlistId.trim()}
            style={{
              padding: '10px 24px',
              fontSize: '0.9rem',
              display: 'flex',
              alignItems: 'center',
              gap: '8px',
            }}
          >
            {isSubmitting ? (
              <>
                <div className="spinner" style={{ width: '14px', height: '14px' }} />
                <span>{selectedSeasonId === CREATE_NEW_SEASON_VALUE ? '正在创建合集并添加监控...' : '正在添加监控...'}</span>
              </>
            ) : (
              <>
                <span>🚀 添加并启动监控</span>
              </>
            )}
          </button>
        </div>
      </form>
    </div>
  );
}

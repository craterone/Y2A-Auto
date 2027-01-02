# Y2A-Auto RESTful API 接口文档

所有 RESTful API 路由均统一挂载在 `/api` 前缀下，返回 `application/json` 格式数据。

---

## 认证说明

当系统启用了密码保护（`password_protection_enabled: true`）时，除登录/注销/状态查询接口外，所有 `/api/*` 接口均需通过以下任一方式完成鉴权，未认证请求将返回 HTTP `401` JSON：

1. **Session Cookie 鉴权**：先调用 `POST /api/login`（或 `POST /api/auth/login`）登录，后续请求携带服务端返回的 Session Cookie。
2. **Bearer Token 鉴权**：在请求头中传入 `Authorization: Bearer <TG_BOT_API_TOKEN>`（可在系统设置页生成专用 Token）。

未启用密码保护时，无需鉴权即可直接调用。

---

## 1. 认证相关接口

### 1.1 用户登录

- **路径**：`POST /api/login` 或 `POST /api/auth/login`
- **请求体**（JSON 或表单）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `password` | string | 条件必填 | 启用密码保护时必填 |

- **响应示例（200 OK）**：

```json
{
  "success": true,
  "message": "登录成功",
  "logged_in": true
}
```

- **常见错误码**：
  - `400`：系统未设置密码或请求未提供密码
  - `401`：密码错误（响应包含 `remaining_attempts`）
  - `423`：密码错误次数过多，账户已临时锁定（响应包含 `remaining_seconds`）

### 1.2 用户注销

- **路径**：`POST /api/logout` 或 `POST /api/auth/logout`
- **响应示例（200 OK）**：

```json
{
  "success": true,
  "message": "您已成功退出登录"
}
```

### 1.3 查询认证状态

- **路径**：`GET /api/auth/status` 或 `GET /api/login/status`
- **响应示例（200 OK）**：

```json
{
  "success": true,
  "logged_in": true,
  "password_protection_enabled": true
}
```

---

## 2. Bilibili 直传与辅助接口

> 调用直传或合集接口前，需先在系统设置中完成 Bilibili 扫码登录或配置有效的 `BILIBILI_COOKIES_PATH`。

### 2.1 获取 Bilibili 视频分区列表

用于查询可用分区，获取 `partition_id` 供直传接口使用。

- **路径**：`GET /api/bilibili/partitions`
- **鉴权**：需要
- **响应示例（200 OK）**：

```json
{
  "success": true,
  "partitions": [
    {
      "category": "知识",
      "partitions": [
        {
          "id": "36",
          "name": "知识",
          "sub_partitions": [
            { "id": "201", "name": "科学科普" },
            { "id": "124", "name": "社科·法律·心理" }
          ]
        }
      ]
    }
  ]
}
```

### 2.2 获取 Bilibili 稿件合集列表

- **路径**：`GET /api/bilibili/seasons`
- **鉴权**：需要
- **Query 参数**：

| 参数 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `refresh` | string | 否 | 传 `true` / `1` / `yes` 时强制跳过缓存刷新 |

- **响应示例（200 OK）**：

```json
{
  "success": true,
  "seasons": [],
  "count": 0
}
```

- **错误码**：`404`（未找到 Cookie 文件）、`400`（参数/Cookie 校验失败）、`500`（服务端异常）。

### 2.2.1 创建 Bilibili 稿件合集

支持手动指定标题/简介/封面，或直接传入 YouTube 播放列表/频道链接或 ID 自动提取标题、简介与封面图并创建合集。

- **路径**：`POST /api/bilibili/seasons`
- **鉴权**：需要
- **请求体**（JSON）：

| 字段 | 类型 | 必填 | 说明 |
|------|------|------|------|
| `title` | string | 条件必填 | 合集标题；若提供 `source_input` / `playlist_id` 可留空（自动使用 YouTube 播放列表标题） |
| `desc` | string | 否 | 合集简介；留空且提供 YouTube 源时自动使用播放列表简介 |
| `cover_url` | string | 否 | 远端封面图 URL（如 YouTube 缩略图），自动下载并上传至 B 站图床 |
| `source_input` | string | 否 | YouTube 播放列表或频道链接 / ID（亦兼容 `playlist_id` / `url`） |

- **成功响应（201 Created）**：

```json
{
  "success": true,
  "message": "成功创建 Bilibili 合集：示例合集",
  "season": {
    "season_id": 123456,
    "section_id": 654321,
    "title": "示例合集",
    "desc": "合集简介",
    "cover": "https://i0.hdslb.com/bfs/archive/xxxx.jpg",
    "sections": [
      { "section_id": 654321, "title": "正片", "order": 1, "ep_count": 0 }
    ]
  }
}
```

> 在创建或更新 YouTube 监控（`POST /api/playlist-monitors`、`PUT /api/playlist-monitors/<id>`）时，也可直接传入 `"create_bilibili_season": true`（以及可选的 `bilibili_season_title` / `bilibili_season_desc` 覆盖项），自动使用 YouTube 播放列表信息创建新合集并绑定至该监控，后续检测投稿的视频将自动收录入该新合集中。

---

### 2.3 直传视频到 Bilibili（同步）

直接上传本地视频与封面文件到 Bilibili，阻塞等待上传与投稿完成后返回结果。适合小文件或脚本同步调用；大文件建议使用异步接口 `POST /api/bilibili/upload/async`。

- **路径**：`POST /api/bilibili/upload`
- **鉴权**：需要
- **请求格式**：`multipart/form-data`
- **请求参数**：

| 字段 | 类型 | 必填 | 限制与说明 |
|------|------|------|------------|
| `video` | file | 是 | 视频文件，支持 `.mp4`、`.flv`、`.avi`、`.wmv`、`.mov`、`.webm`、`.mkv` |
| `cover` | file | 是 | 封面图片，支持 `.jpg`、`.jpeg`、`.png`、`.webp` |
| `title` | string | 是 | 视频标题，最长 80 字符 |
| `partition_id` | string | 是 | Bilibili 分区 ID，可通过 `GET /api/bilibili/partitions` 查询 |
| `description` | string | 否 | 视频描述，最长 1000 字符 |
| `tags` | string | 否 | 标签，支持逗号分隔字符串（如 `科技,数码`）或 JSON 数组（如 `["科技","数码"]`）；最多 12 个，单个标签超出 20 字符将自动截断 |
| `source` | string | 否 | 转载来源 URL |
| `season_id` | integer | 否 | 目标 Bilibili 合集 ID，可通过 `GET /api/bilibili/seasons` 查询（亦兼容 `bilibili_season_id`） |
| `section_id` | integer | 否 | 目标合集小节 ID，需与 `season_id` 配合使用；不传则默认加入该合集的第一个小节（亦兼容 `bilibili_section_id`） |

- **成功响应（200 OK）**：

```json
{
  "success": true,
  "message": "视频上传成功",
  "data": {
    "bvid": "BV1xx411c7mD",
    "aid": 123456,
    "cid": 654321,
    "url": "https://www.bilibili.com/video/BV1xx411c7mD"
  }
}
```

> 若请求中指定了 `season_id`，视频上传成功后会自动调用合集接口将稿件加入对应合集，并在 `data` 中额外返回 `season_added`（boolean）、`season_id`（integer）、`section_id`（integer，仅在指定时返回）与 `season_message`（string）字段。若加入合集失败或异常，不会影响已上传成功的视频返回状态。

- **参数校验失败（400 Bad Request）**：

```json
{
  "success": false,
  "message": "参数校验失败",
  "errors": [
    "title（视频标题）不能为空",
    "partition_id（分区ID）不能为空"
  ]
}
```

- **未找到 Cookie 文件（400 Bad Request）**：

```json
{
  "success": false,
  "message": "未找到 Bilibili Cookie 文件，请先在设置页登录 Bilibili"
}
```

- **上传失败（500 Internal Server Error）**：

```json
{
  "success": false,
  "message": "上传失败: <具体错误原因>"
}
```

- **调用示例（curl）**：

```bash
curl -X POST http://127.0.0.1:5000/api/bilibili/upload \
  -H "Authorization: Bearer <TOKEN>" \
  -F "video=@/path/to/video.mp4" \
  -F "cover=@/path/to/cover.jpg" \
  -F "title=测试视频标题" \
  -F "partition_id=201" \
  -F "description=视频简介内容" \
  -F "tags=科技,科普"
```

---

### 2.4 直传视频到 Bilibili（异步）

提交视频与封面后立即返回 `operation_id`，在后台线程完成上传并自动清理临时文件。

- **路径**：`POST /api/bilibili/upload/async`
- **鉴权**：需要
- **请求格式**：`multipart/form-data`（字段与校验规则同 `POST /api/bilibili/upload`）
- **成功响应（202 Accepted）**：

```json
{
  "success": true,
  "message": "上传任务已提交",
  "operation_id": "550e8400-e29b-41d4-a716-446655440000",
  "status_url": "/api/bilibili/upload/status/550e8400-e29b-41d4-a716-446655440000"
}
```

- **调用示例（curl）**：

```bash
curl -X POST http://127.0.0.1:5000/api/bilibili/upload/async \
  -H "Authorization: Bearer <TOKEN>" \
  -F "video=@/path/to/video.mp4" \
  -F "cover=@/path/to/cover.jpg" \
  -F "title=测试视频标题" \
  -F "partition_id=201"
```

---

### 2.5 查询异步上传状态

查询 `POST /api/bilibili/upload/async` 提交的任务执行状态。已完成或失败的操作记录会在内存中保留 30 分钟（1800 秒），过期后自动清理。

- **路径**：`GET /api/bilibili/upload/status/<operation_id>`
- **鉴权**：需要
- **响应字段说明**：

| 字段 | 类型 | 说明 |
|------|------|------|
| `success` | boolean | 接口调用是否成功 |
| `operation_id` | string | 上传操作 ID |
| `stage` | string | 当前阶段：`uploading`、`completed`、`failed` |
| `message` | string | 状态描述 |
| `done` | boolean | 是否已结束 |
| `upload_success` | boolean \| null | 上传结果；未完成时为 `null` |
| `data` | object \| null | 上传成功时返回 `{ "bvid", "aid", "cid", "url" }`；若指定了 `season_id`，还会包含 `season_added`、`season_id`、`section_id`（若指定）、`season_message` |
| `error` | string \| null | 上传失败时的错误信息 |

- **响应示例（进行中，200 OK）**：

```json
{
  "success": true,
  "operation_id": "550e8400-e29b-41d4-a716-446655440000",
  "stage": "uploading",
  "message": "正在上传视频到 Bilibili",
  "done": false,
  "upload_success": null,
  "data": null,
  "error": null
}
```

- **响应示例（已完成，200 OK）**：

```json
{
  "success": true,
  "operation_id": "550e8400-e29b-41d4-a716-446655440000",
  "stage": "completed",
  "message": "视频上传成功",
  "done": true,
  "upload_success": true,
  "data": {
    "bvid": "BV1xx411c7mD",
    "aid": 123456,
    "cid": 654321,
    "url": "https://www.bilibili.com/video/BV1xx411c7mD"
  },
  "error": null
}
```

- **操作不存在或已过期（404 Not Found）**：

```json
{
  "success": false,
  "message": "上传操作不存在或已过期"
}
```

---

## 3. 任务管理与播放列表监控接口概览

除 Bilibili 直传接口外，`/api` 蓝图还提供以下资源接口（均需鉴权）：

| 方法 | 路径 | 说明 |
|------|------|------|
| `POST` | `/api/tasks` 或 `/api/tasks/add` | 添加 YouTube 下载搬运任务（支持单视频与播放列表） |
| `GET` | `/api/tasks` | 分页获取任务列表（`page`、`per_page`） |
| `GET` | `/api/tasks/<task_id>` | 获取单个任务详情 |
| `DELETE` | `/api/tasks/<task_id>` | 删除指定任务（支持 `delete_files` 参数） |
| `POST` | `/api/tasks/batch-delete` | 批量删除指定任务（传入 `task_ids` 与可选 `delete_files` 参数） |
| `POST` | `/api/tasks/<task_id>/start` | 手动启动 `pending`、`failed` 或跳过类（`members-only` / `long-video`，重启长视频时自动忽略时长限制）任务 |
| `DELETE` / `POST` | `/api/tasks` / `/api/tasks/clear` | 清空所有任务 |
| `POST` | `/api/playlist-monitors` | 创建 YouTube Playlist / 频道监控（支持 `max_duration_minutes` 长视频跳过上限，默认 `90` 分钟，`0` 为不限制） |
| `GET` | `/api/playlist-monitors` | 获取播放列表监控列表 |
| `GET` | `/api/playlist-monitors/<monitor_id>` | 获取单个监控详情 |
| `PUT` / `PATCH` | `/api/playlist-monitors/<monitor_id>` | 修改监控配置（含 `max_duration_minutes`） |
| `DELETE` | `/api/playlist-monitors/<monitor_id>` | 删除监控配置（支持 `delete_tasks` 查询参数） |
| `POST` | `/api/playlist-monitors/<monitor_id>/check` | 立即触发一次 Playlist 检测 |
| `GET` | `/api/playlist-monitors/<monitor_id>/tasks` | 查看指定监控下的任务列表 |
| `POST` | `/api/playlist-monitors/preview` | 预览 Playlist 信息 |


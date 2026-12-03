---
knowledge_version: 1
last_scanned_at: 2026-06-08
source_commit: dd55df3
confidence: high
---

# 核心业务流程

## 流程：分享链接解析

### 是否已确认

- 状态：已确认
- 证据来源：`web.py:75-95`、`parser/__init__.py:148-173`

### 触发入口

| 类型 | 路径/接口/命令 | 入口代码 |
|---|---|---|
| HTTP API | `GET /video/share/url/parse?url=<share_url>` | `web.py:share_url_parse` |
| CLI | `parse-video-py parse "<url>"` | `cli/__init__.py:parse` → `cli/_parse.py:run_parse` |
| SDK | `asyncio.run(parse_video_share_url(url))` | `parser/__init__.py:148` |

### 执行链路

1. 接收分享链接（URL 参数/CLI 参数/SDK 参数）
2. `utils.py:extract_url()` 从文本中提取 URL
3. `parser/__init__.py:parse_video_share_url()` 遍历 `video_source_info_mapping`，用域名匹配确定平台
4. 实例化对应平台的 Parser 类
5. 调用 `parser.parse_share_url(share_url)` 获取 `VideoInfo`
6. 各平台解析器内部流程：
   - 解析 URL 域名和路径，提取视频 ID
   - 构造平台 API 请求（带 UA 伪装）
   - 解析响应（JSON/HTML），提取视频/图集信息
   - 返回标准 `VideoInfo` 对象
7. Web/API 模式：`dataclasses.asdict(video_info)` 转为 JSON 返回

### 关键代码

| 类/函数/文件 | 职责 | 来源 |
|---|---|---|
| `parse_video_share_url()` | URL→平台路由→调用解析器 | `parser/__init__.py:148` |
| `video_source_info_mapping` | 平台→域名→解析器映射表 | `parser/__init__.py:29-145` |
| `BaseParser.parse_share_url()` | 解析器抽象接口 | `parser/base.py:103` |
| `extract_url()` | 从文本中提取 URL | `utils.py:7` |
| `dataclasses.asdict()` | VideoInfo 序列化 | `web.py:89` |

### 数据流

- 输入：用户分享链接（字符串）
- 处理：域名匹配→平台识别→HTTP 请求→HTML/JSON 解析
- 输出：`VideoInfo`（video_url, cover_url, title, music_url, images, author）
- 存储：无持久化

### 配置项

| 配置项 | 用途 | 读取位置 |
|---|---|---|
| `PARSE_VIDEO_USERNAME` | Basic Auth 用户名 | `web.py:34` |
| `PARSE_VIDEO_PASSWORD` | Basic Auth 密码 | `web.py:35` |
| `fake_useragent` | 随机 UA 伪装 | `parser/base.py:99` |

### 异常处理

- URL 无法识别平台：抛出 `ValueError("share url does not have source config")` → `parser/__init__.py:164`
- 解析器未配置：抛出 `ValueError("source has no video parser")` → `parser/__init__.py:167`
- Web 层捕获所有异常返回 `{"code": 500, "msg": str(err)}` → `web.py:91-95`
- CLI 层区分单条失败和全部失败 → `cli/_parse.py:84-101`

### 修改风险

- 修改 `video_source_info_mapping` 影响所有平台的 URL 路由
- 修改 `BaseParser` 接口影响所有 26 个解析器
- 修改 `VideoInfo` 数据结构影响 Web API 响应格式

### 未确认事项

- 无

---

## 流程：视频 ID 解析

### 是否已确认

- 状态：已确认
- 证据来源：`web.py:98-111`、`parser/__init__.py:176-193`

### 触发入口

| 类型 | 路径/接口/命令 | 入口代码 |
|---|---|---|
| HTTP API | `GET /video/id/parse?source=<VideoSource>&video_id=<id>` | `web.py:video_id_parse` |
| SDK | `asyncio.run(parse_video_id(VideoSource.DouYin, "xxx"))` | `parser/__init__.py:176` |

### 执行链路

1. 接收 VideoSource 枚举和视频 ID
2. 从 `video_source_info_mapping` 查找对应解析器
3. 实例化解析器，调用 `parser.parse_video_id(video_id)`
4. 返回标准 `VideoInfo` 对象

### 关键代码

| 类/函数/文件 | 职责 | 来源 |
|---|---|---|
| `parse_video_id()` | 根据平台枚举和 ID 调用解析器 | `parser/__init__.py:176` |
| `VideoSource` | 平台枚举定义 | `parser/base.py:9-38` |

### 修改风险

- 与分享链接解析共用 `video_source_info_mapping`，修改映射表需同时验证两条链路

### 未确认事项

- 无

---

## 流程：CLI 批量解析

### 是否已确认

- 状态：已确认
- 证据来源：`cli/_parse.py`

### 触发入口

| 类型 | 命令 | 入口代码 |
|---|---|---|
| CLI | `parse-video-py parse "url1" "url2"` | `cli/__init__.py:parse` |
| CLI（文件） | `parse-video-py parse -f urls.txt` | `cli/_parse.py:18-28` |
| CLI（管道） | `echo "url" \| parse-video-py parse -f -` | `cli/_parse.py:20-21` |

### 执行链路

1. 接收 URL 列表（参数/文件/stdin）
2. 单条：`asyncio.run(_parse_single())` → 直接解析
3. 多条：`asyncio.run(_parse_batch())` → `asyncio.Semaphore(10)` 控制并发
4. 格式化输出（text 或 json）

### 关键代码

| 类/函数/文件 | 职责 | 来源 |
|---|---|---|
| `_CONCURRENCY_LIMIT = 10` | 并发限制 | `cli/_parse.py:14` |
| `_limited_parse_single()` | 带信号量的单条解析 | `cli/_parse.py:45-48` |
| `_parse_batch()` | 批量并发解析 | `cli/_parse.py:51-57` |

### 未确认事项

- 无

---

## 流程：Basic Auth 鉴权

### 是否已确认

- 状态：已确认
- 证据来源：`web.py:32-61`

### 执行链路

1. 模块加载时调用 `_build_auth_dependency()`
2. 读取 `PARSE_VIDEO_USERNAME` 和 `PARSE_VIDEO_PASSWORD` 环境变量
3. 若两个变量都设置，创建 `HTTPBasic` 验证依赖
4. 使用 `secrets.compare_digest()` 安全比较凭证
5. 所有路由通过 `dependencies=_auth_dependency` 统一应用

### 关键代码

| 函数 | 职责 | 来源 |
|---|---|---|
| `_build_auth_dependency()` | 动态构建鉴权依赖 | `web.py:32` |
| `verify_credentials()` | 凭证安全验证 | `web.py:42` |

### 修改风险

- 使用 `secrets.compare_digest()` 防止时序攻击，不要改为普通字符串比较
- 模块加载时构建一次，修改环境变量后需重启服务

### 未确认事项

- 无

## 流程：抖音解析（原生 + 浏览器兜底 + 动图补全）

### 是否已确认

- 状态：已确认
- 证据来源：`parser/douyin.py:53-117`、`parser/douyin_fallback.py`、`douyin_browser.py`；2026-09-25 实测（动图笔记 aweme_type=68，detail 接口 `images[i].video.play_addr` 含 mp4）

### 执行链路

1. `parse_share_url()` 先 `_resolve_video_id()`（短链一次请求，PC 链接本地解析），命中进程内缓存（`PARSE_VIDEO_PY_DOUYIN_CACHE_TTL`，默认 300s）直接返回
2. 原生路径 `_parse_share_url_native()`：请求 `iesdouyin.com/share/video/{id}/`，解析 `window._ROUTER_DATA` 的 `video_(id)/page` / `note_(id)/page`，提取视频或图集（图集图片的 `video.play_addr.url_list` 作为 `live_photo_url`）
3. 原生抛异常 → `douyin_fallback.parse_douyin_fallback()`：常驻持久化 Chromium 打开 PC 页，捕获 `/aweme/v1/web/aweme/detail/` 接口响应取完整数据
4. 原生成功但结果为「图集且所有图片均无 `live_photo_url`」→ `_enrich_album_live_photo()` 再走一次浏览器兜底补全（风控概率性返回精简 SSR，图集不含动图视频地址）；兜底取到动图地址则用兜底结果，否则保持原生结果
5. 结果写入缓存返回

### 关键代码

| 函数 | 职责 | 来源 |
|---|---|---|
| `parse_share_url()` | 入口：缓存 → 原生 → 兜底 → 动图补全 | `parser/douyin.py:53` |
| `_enrich_album_live_photo()` | 精简数据图集的动图地址补全 | `parser/douyin.py:97` |
| `parse_douyin_fallback()` | 浏览器兜底解析 | `parser/douyin_fallback.py` |
| `DouyinBrowserManager` | 常驻浏览器单例（锁/TTL 回收/stealth/首页预热） | `douyin_browser.py` |

### 修改风险

- 动图补全只对「图集且无 live_photo_url」触发；不要把补全扩展到普通视频，会拖慢主链路
- 原生路径超时 `_NATIVE_TIMEOUT` 默认 3s，调大会延迟兜底接管
- 浏览器兜底依赖 `/data/browser_profile` 持久化登录态，登录失效需走 `/douyin/login/*` 扫码

### 未确认事项

- 风控返回精简 SSR 的概率与触发条件未知（实测同一出口 IP 短时间内时通时不通）

## 流程：微信视频号解析（元宝凭证 / 免登录预览 / 登录态嗅探 + 解密）

### 是否已确认

- 状态：已确认
- 证据来源：`parser/wechat_channels.py`、`channels_decrypt.py`、`channels_browser.py`；
  2026-11-27 实测 `finder-preview/api/feed/get_feed_info`（`shortUri` 免登录返回
  `data.feedInfo/authorInfo/sceneInfo`，**无 `objectDesc.media`**，即无视频直链；
  不可播内容以 HTTP 201 + `data.errMsg.title` 返回）；元宝接口未登录返回 HTTP 401

### 执行链路

1. `parse_share_url()` → `extract_sph_id()` 取分享短链 id（`/sph/<id>`、`?id=`、纯 id 三种形态）
2. `_parse()` 按策略顺序尝试，任一策略拿到 `video_url` 即返回，失败原因汇总进异常：
   - `yuanbao`（配了 Cookie 才进）：`POST yuanbao.tencent.com/api/weixin/get_parse_result`
     → 从 `data.playable_url` 取 `token`(generalToken) 与 `eid`(exportId)
     → `_request_feed_info(export_id, general_token)` 拿 `objectDesc.media`
   - `anon`：`_request_feed_info(short_uri=id)`，通常只有封面/文案/图集
   - `browser`：`channels_browser.sniff_feed_payload()` 打开
     `channels.weixin.qq.com/finder-preview/pages/sph?id=<id>`，嗅探 `get_feed_info`
     响应与 `finder.video.qq.com` 播放请求（需已扫码登录）
3. `build_video_info()` 拼装：`video_url = media.url + media.urlToken`、
   `decode_key = media.decodeKey`、`enc_limit = media.encLength or 131072`
4. Web 层 `_video_info_to_dict()`：`decode_key` 非空时把 `video_url` 改写为
   `GET /download?url=...&dk=...&enc=...`；该路由用 `channels_decrypt.decrypt_bytes`
   对流的前 `enc_limit` 字节做 Isaac64 密钥流异或，调用方直接得到可播文件

### 关键代码

| 函数 | 职责 | 来源 |
|---|---|---|
| `WeChatChannels._parse()` | 三策略编排与报错汇总 | `parser/wechat_channels.py` |
| `WeChatChannels._via_yuanbao()` | 元宝换预览凭证（generalToken/exportId） | `parser/wechat_channels.py` |
| `WeChatChannels._request_feed_info()` | finder-preview 详情接口（exportId / shortUri 两种入参） | `parser/wechat_channels.py` |
| `build_video_info()` / `extract_playable()` | 响应 → VideoInfo（直链 + decodeKey + encLimit） | `parser/wechat_channels.py` |
| `keystream()` / `decrypt_bytes()` | Isaac64 密钥流与前 N 字节解密（支持 Range 偏移） | `channels_decrypt.py` |
| `sniff_feed_payload()` | 预览页响应嗅探 | `channels_browser.py` |
| `ChannelsLoginManager` | 扫码登录状态机 | `channels_login.py` |
| `_video_info_to_dict()` / `download_proxy()` | 加密直链改写 / 边下边解密 | `web.py` |

### 修改风险

- `decodeKey` 与直链**一一对应且分钟级失效**：不要在缓存里复用旧 key，也不要跨响应拼 URL
- Isaac64 移植必须与 Go 参考实现逐句一致（`mix()` 语句顺序、`BigEndian`、只解密前 encLimit 字节）
- 解密偏移取自上游 `Content-Range`，改动 Range 透传会让分段下载解出坏文件
- `_build_feed_error()` 依赖 `errCode` 与 `data.errMsg`，腾讯用 2xx 返回业务错误，不要只按 HTTP 状态判断
- `weixin.qq.com` 域名为视频号独占，新增 qq.com 系域名时注意 `parser/__init__.py` 的子串匹配顺序

### 未确认事项

- 元宝通道返回的 `playable_url` 有效期、以及是否存在不依赖元宝账号的官方预览凭证，未做长期观测
- 部分作品仅 App 内可播，三种策略都拿不到直链（属腾讯侧限制，非服务故障）

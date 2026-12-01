# IPTV 中文/日文频道自动维护

从 iptv-org 的公开 API 拉取频道元数据与直播流索引，按中文/日文语言标签筛选，优先使用含汉字/假名的频道别名，输出 M3U + JSON。

> 重要：这是公开社区目录的整理工具，不提供直播内容，也不保证任何流持续可用。请自行确认当地法律、频道授权及服务条款。目录中部分频道可能有地区限制或随时失效。

## 文件

- `update_playlist.py`：生成器，Python 3.9+，仅使用标准库
- `config.json`：筛选配置说明（当前脚本内置中文 `zho`、日文 `jpn`）
- `.github/workflows/update.yml`：GitHub Actions 每天自动运行并提交更新
- `output/channels-zh-ja.m3u`：播放器导入的播放列表
- `output/channels-zh-ja.json`：频道和流地址 JSON 数据库

## 本地运行

```bash
python update_playlist.py
```

生成文件在 `output/` 目录。把 `channels-zh-ja.m3u` 的文件路径或托管后的 HTTPS URL 添加到 VLC、TiviMate 等播放器。

## 自动每日更新（GitHub）

1. 在 GitHub 新建一个仓库，把本目录全部文件上传。
2. 进入仓库 Settings → Actions → General，确认允许 Actions 运行。
3. 进入 Actions 页面，手动运行 `Update IPTV playlist`，或等待每日 UTC 03:20 自动运行。
4. 运行成功后，生成的 M3U 和 JSON 会提交到仓库 `output/`。
5. 可通过 GitHub Raw 地址订阅，例如：
   `https://raw.githubusercontent.com/你的用户名/你的仓库名/main/output/channels-zh-ja.m3u`

## 筛选逻辑与限制

- 优先按 iptv-org 频道元数据中的 ISO 639-3 语言代码筛选：`zho`（中文）、`jpn`（日文）。
- 对语言标签缺失但频道别名含汉字/假名的条目也会纳入，减少漏网；这可能带来少量误收。
- 频道显示名优先选第一个含汉字/假名的 `alt_names`，否则回退到官方目录名称。
- 只输出目录中有 HTTP/HTTPS stream URL 的频道。
- 脚本不会探测每条流是否实时可播放，也不会绕过地域限制、登录或 DRM。
- M3U 中每条流单独列出；同一频道可能有多个备用地址。
- 更新频率受上游 API、GitHub Actions 配额及网络状况影响。

## 手动调整

若你只想严格按语言标签筛选，打开 `update_playlist.py`，删除 `or has_cjk(name)` 这一段判断中的 `or has_cjk(name)`。

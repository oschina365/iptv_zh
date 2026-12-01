# IPTV 中文/日文频道自动维护

从 iptv-org 的公开 API 拉取频道元数据与直播流索引，按中文/日文语言标签筛选，优先使用含汉字/假名的频道别名，输出 M3U + JSON；并每天对每条直播源做健康检测，剔除连续失效的地址、把可用源排在前面。

> 重要：这是公开社区目录的整理工具，不提供直播内容，也不保证任何流持续可用。请自行确认当地法律、频道授权及服务条款。目录中部分频道可能有地区限制或随时失效。

## 文件

- `update_playlist.py`：生成器，Python 3.9+，仅使用标准库
- `health_check.py`：直播源健康检测器，仅使用标准库
- `config.json`：筛选与健康检测配置（`health_check` 段由 `health_check.py` 读取）
- `.github/workflows/update.yml`：GitHub Actions 每天生成、检测并提交
- `output/channels-zh-ja.m3u`：播放器导入的播放列表（只含未判定失效的源，可用源排前面）
- `output/channels-zh-ja.json`：频道和流地址 JSON 数据库（保留失效源及健康状态）
- `output/health-report.json`：本次检测报告 + 失效源记录 + 恢复记录
- `state/stream_health.json`：跨天持久化的检测状态（连续失败次数、历史）

## 本地运行

```bash
python update_playlist.py
python health_check.py
```

生成文件在 `output/` 目录。把 `channels-zh-ja.m3u` 的文件路径或托管后的 HTTPS URL 添加到 VLC、TiviMate 等播放器。

### 每日本地一键执行

```bash
bash run_daily.sh
```

脚本固定按 `update_playlist.py` → `health_check.py` 的顺序执行，日志写入 `logs/`（保留最近 30 份）。抓取 iptv-org 时会自动检测本机 HTTP 代理（33210 / 7890 / 7891 / 7897），健康检测默认直连，避免代理出口影响对直播源的判断。执行结束后会等待 3 秒再退出，方便双击运行时查看结果；`EXIT_DELAY=0` 可关闭等待。

```bash
bash run_daily.sh --no-proxy                         # 全程直连
bash run_daily.sh --proxy http://127.0.0.1:33210     # 两步都走代理
bash run_daily.sh --no-health                        # 只更新列表
HEALTH_ARGS="--timeout 8 --workers 24" bash run_daily.sh   # 追加健康检测参数
```

定时执行可配合 Windows 任务计划程序调用 `bash D:\project\iptv_zh_ja_maintainer\run_daily.sh`，或 Linux/macOS 的 cron。

健康检测常用参数：

```bash
python health_check.py                      # 全量检测并更新 state/output
python health_check.py --limit 20           # 只抽检前 20 条（诊断用，不写文件）
python health_check.py --no-write           # 检测但不修改任何文件
python health_check.py --offline            # 不联网，仅按已有状态重建 output
python health_check.py --timeout 5 --workers 32 --max-seconds 600
```

## 直播源健康检测

每次运行做三件事：

1. **HTTP 状态**：对每条 URL 发 GET（带流自带的 `user_agent` / `referrer`），记录状态码、耗时、重定向后的地址。
2. **M3U8 可访问性**：校验响应确实是 M3U 播放列表（`#EXTM3U`）；如果是 master playlist，会再探测前 `probe_variants` 个子播放列表；可选 `probe_segment` 抓取首个分片验证真正出流。
3. **连续失效剔除**：同一条 URL 连续失败 `failure_threshold`（默认 3）次后标记为 `dead`，从 M3U 中移除；再次探测成功会自动恢复。

判定细节：

- 超时、连接失败、404/5xx、返回 HTML 错误页、M3U8 内容非法 → 计一次失败。
- `401/403/451` 多为地区/防盗链限制，记为 `blocked`，默认**不**累计失败次数（可通过 `blocked_counts_as_failure` 打开）。`429` 同样不计失败。
- 每条源的完整探测历史保留在 `state/stream_health.json`（最多 `history_limit` 条）。
- 上游已不再收录的 URL，状态保留 `stale_retention_days` 天后清理（0 = 永久保留）。
- 若某次运行**所有**探测都在网络层失败（超时/连接错误且无一成功），脚本会中止且不写文件，避免 CI 网络故障把整张表误判为失效。

## 同一频道多源排序

`health_check.py` 会重写 M3U，同一频道内按以下顺序排列，播放器会自动从第一个开始尝试：

1. 可用（`alive`）
2. 未检测/被限制/限流（`unknown`、`blocked`、`http_429`）
3. 失败中但未达阈值（`failing`）
4. `dead` 不写入 M3U

同级内优先高分辨率、再按响应延迟排序。JSON 中第一条非 dead 源会带 `"preferred": true`。JSON 仍然保留 dead 源（`"health": {"state": "dead"}`），方便查看和恢复。

## 配置项（`config.json` → `health_check`）

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `failure_threshold` | 3 | 连续失败几次后剔除（按运行次数计，每天一次） |
| `timeout_seconds` | 10 | 单次请求超时 |
| `max_workers` | 16 | 并发探测数 |
| `max_check_seconds` | 1800 | 整轮检测时间预算，超时的源标记 skipped（不算失败）；0 = 不限制 |
| `probe_variants` | 2 | master playlist 额外探测的子播放列表数；0 = 只看 master |
| `probe_segment` | false | 是否抓取首个媒体分片（更准但更慢） |
| `verify_tls` | false | 是否校验证书（很多 IPTV 源证书过期，播放器会忽略） |
| `blocked_status_codes` | [401,403,451] | 视为“被限制”而非“失效”的状态码 |
| `blocked_counts_as_failure` | false | `blocked` 是否计入连续失败 |
| `history_limit` | 30 | 每条 URL 保留的探测历史条数 |
| `stale_retention_days` | 60 | 上游已移除的 URL 状态保留天数，0 = 永久 |
| `user_agent` | VLC | 流未指定 UA 时使用的默认 UA |

## 自动每日更新（GitHub）

1. 在 GitHub 新建一个仓库，把本目录全部文件上传。
2. 进入仓库 Settings → Actions → General，确认允许 Actions 运行。
3. 进入 Actions 页面，手动运行 `Update IPTV playlist`，或等待每日 UTC 03:20 自动运行。
4. 运行成功后，`output/`、`state/` 会提交到仓库。
5. 可通过 GitHub Raw 地址订阅，例如：
   `https://raw.githubusercontent.com/你的用户名/你的仓库名/main/output/channels-zh-ja.m3u`

注意：GitHub Actions 运行在美国机房，部分中国大陆/日本的地区限制源在 CI 上会显示 `blocked` 或失败；`blocked` 默认不计数，能减少误杀。若你的源主要面向特定地区，建议在本地定期运行 `python health_check.py` 后再提交。

## 筛选逻辑与限制

- 优先按 iptv-org 频道元数据中的 ISO 639-3 语言代码筛选：`zho`（中文）、`jpn`（日文）。
- 对语言标签缺失但频道别名含汉字/假名的条目也会纳入，减少漏网；这可能带来少量误收。
- 频道显示名优先选第一个含汉字/假名的 `alt_names`，否则回退到官方目录名称。
- 只输出目录中有 HTTP/HTTPS stream URL 的频道。
- 健康检测只验证可达性和 M3U8 结构，不校验 DRM、登录、节目单，也不能绕过地域限制。
- 更新频率受上游 API、GitHub Actions 配额及网络状况影响。

## 手动调整

若你只想严格按语言标签筛选，打开 `update_playlist.py`，删除 `or has_cjk(name)` 这一段判断中的 `or has_cjk(name)`。

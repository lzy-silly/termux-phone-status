# Termux Phone Status

把你的安卓手机变成一台局域网内的状态显示器：在 Termux 里跑一个零依赖的 Python 服务，
同一 WiFi 下任何设备的浏览器打开 `http://手机IP:8080`，就能看到电量、内存、存储、CPU、
温度的实时数据和历史曲线。

*A zero-dependency LAN dashboard for your Android phone's battery, memory, storage,
CPU and temperature — runs in Termux, viewable from any browser on the same Wi-Fi.*

![Python](https://img.shields.io/badge/python-3.8%2B-3776AB?logo=python&logoColor=white)
![Platform](https://img.shields.io/badge/platform-Termux%20%2F%20Android-3DDC84?logo=android&logoColor=white)
![Deps](https://img.shields.io/badge/dependencies-none-brightgreen)
![License](https://img.shields.io/badge/license-MIT-blue)

<p align="center">
  <img src="docs/screenshot.png" alt="桌面浏览器中的手机状态面板" width="900">
</p>

<p align="center">
  <img src="docs/screenshot-mobile.png" alt="手机竖屏效果" width="250">
</p>

> 截图来自 `python server.py --demo` 的模拟数据，不是真机读数。

<details>
<summary><b>English</b></summary>

<br>

Turn an Android phone into a status display for your local network. A small Python
service runs inside Termux and serves a single-page dashboard over HTTP — open
`http://<phone-ip>:8080` from any device on the same Wi-Fi.

**Features**

- **No dependencies** — Python 3 standard library only, nothing to `pip install`, nothing to compile
- **Works offline** — one HTML file with inlined CSS/JS, no CDN requests
- **Cheap on the phone** — sampling runs in a background thread; HTTP requests only read a cached snapshot
- **Degrades gracefully** — a metric the device won't expose shows `—` instead of breaking the page
- **History** — battery / memory / temperature / CPU curves over 1h, 6h, 12h, 1d, 3d, 7d (default: 1 day)
- **Survives restarts** — minute-level history is appended to `data/history.jsonl`

**Quick start**

```bash
pkg install python termux-api tmux
git clone https://github.com/lzy-silly/termux-phone-status.git ~/phoneserver
cd ~/phoneserver && chmod +x start.sh && ./start.sh
```

Install **Termux** and **Termux:API** from [F-Droid](https://f-droid.org/packages/com.termux/)
(the Google Play build is discontinued), then run the commands above.

The Chinese sections below cover background operation, autostart on boot, configuration,
the HTTP API and troubleshooting. To preview the UI on a desktop first:

```bash
python server.py --demo
```

</details>

## 特性

- **零依赖**：只用 Python 3 标准库，不需要 `pip install`，也不用编译任何东西
- **断网可用**：页面是单个 HTML，CSS/JS 全部内联，不加载任何 CDN 资源
- **请求很轻**：采集在后台线程跑，HTTP 请求只读内存快照，多开几个标签页也不会把手机拖热
- **能降级**：每项指标独立取值，某个机型读不到就显示 `—` 并在页脚说明原因，不会整页崩掉
- **历史曲线**：电量 / 内存 / 温度 / CPU 四条线，1 小时到 7 天六档切换，默认 1 天
- **重启不丢**：分钟级历史落盘成 JSONL，服务重启后曲线接着画

## 快速开始

手机上用 **F-Droid** 装三个应用（Google Play 上的 Termux 已经停更，不要用）：

| 应用 | 用途 | 必需 |
|---|---|---|
| [Termux](https://f-droid.org/packages/com.termux/) | 运行环境 | 是 |
| [Termux:API](https://f-droid.org/packages/com.termux.api/) | 读电量、WiFi 信息 | 建议 |
| [Termux:Boot](https://f-droid.org/packages/com.termux.boot/) | 开机自启 | 可选 |

把仓库放进 `~/phoneserver`（`git clone`、`scp`、`adb push` 都行），然后：

```bash
pkg update && pkg upgrade
pkg install python termux-api tmux

cd ~/phoneserver
chmod +x start.sh
./start.sh
```

启动后会打印可直接点开的地址：

```
手机状态服务已启动
  浏览器打开   http://192.168.1.23:8080
  健康检查     http://127.0.0.1:8080/api/health
  采集间隔     2.0 秒
  历史保留     7 天（data/history.jsonl）
  按 Ctrl-C 停止
```

先在同一局域网的电脑上验证一遍：

```bash
curl http://192.168.1.23:8080/api/status
```

能拿到 JSON 就说明通了，浏览器打开同一地址即可。

## 界面

- **电量**：环形进度、充放电状态、电池温度、电流、电压
- **内存**：已用 / 总量、可用、交换分区
- **存储**：占用比、已用 / 可用 / 总量
- **CPU 实时**：总占用、当前频率、负载、核心数，附最近 3 分钟的秒级波动
- **温度**：最高温区，以及各温区明细
- **运行信息**：在线时长、WiFi 名称、本机 IP、系统版本、服务自身内存占用
- **历史趋势**：四条曲线 + 六档时间范围，右侧标注该区间的均值与极值

页面每 2 秒刷新实时区，历史曲线每 30 秒刷新；连接中断时顶部出现提示条并自动重试。

## 数据从哪来

| 指标 | 首选数据源 | 回退 |
|---|---|---|
| 电量 / 电池温度 / 电流 | `/sys/class/power_supply/battery/` | `termux-battery-status` |
| 内存 / Swap | `/proc/meminfo` | — |
| 存储 | `shutil.disk_usage()`（同分区去重） | — |
| CPU 占用 | `/proc/stat` 两次采样求差 | — |
| 温度 | `/sys/class/thermal/thermal_zone*/temp` | 退化为电池温度 |
| WiFi 名称 | `termux-wifi-connectioninfo` | 显示 `—`（需要定位权限） |
| 机型 / 系统 | `getprop`（含 `/system/bin/getprop`） | 主机名 |

优先走 sysfs 是有意的：`termux-battery-status` 每次调用要起一个子进程、耗时 200~300ms，
按 2 秒一次采集会是明显的额外耗电；sysfs 直接读文件，几乎不要成本。

## 历史曲线怎么存

两级结构，兼顾细节和内存：

| 层级 | 粒度 | 覆盖范围 | 服务于 |
|---|---|---|---|
| 原始层 | 2 秒 | 最近 1 小时 | 1 小时档 |
| 聚合层 | 1 分钟均值 | `history_days` 天（默认 7） | 6 小时及以上各档 |

查询时按档位取：1 小时用原始点，更长的用分钟点，两段按时间拼接后再等宽分箱取均值，
降到 400 点以内返回。分箱取均值比隔点抽样更能保住曲线形态。

一万个点如果按 `list[dict]` 存要好几 MB，这里按列存 `array('f')`，
**7 天全部数据约占 160 KB 内存**——手机是宿主，这点差别很关键。

每分钟追加一行到 `data/history.jsonl`，7 天约 1 MB；启动时读回并裁掉过期数据。
想清空历史，直接删这个文件。

## 常驻后台

四件事都要做，少一件都可能被系统杀掉：

```bash
# 1. 唤醒锁，防止熄屏后 CPU 休眠
termux-wake-lock

# 2. 放进 tmux，关掉 Termux 界面服务也不停
pkg install tmux
tmux new -s phone
cd ~/phoneserver && ./start.sh
# Ctrl-B 然后 D 脱离会话；回来用 tmux attach -t phone
```

3. 设置 → 应用 → Termux → 电池 → 选 **不受限制**
4. 别手动清理 Termux 后台，也别把它从最近任务里划掉

国产 ROM 还需要在「自启动」「后台运行」里单独放行，各家位置不同。

## 开机自启

装好 Termux:Boot 后**先手动打开一次这个 App**（否则它的接收器不生效），然后：

```bash
mkdir -p ~/.termux/boot
cat > ~/.termux/boot/phoneserver.sh <<'EOF'
#!/data/data/com.termux/files/usr/bin/sh
termux-wake-lock
cd ~/phoneserver && python server.py >> ~/phoneserver/run.log 2>&1 &
EOF
chmod +x ~/.termux/boot/phoneserver.sh
```

## 固定 IP

手机每次重连 WiFi 都可能换 IP。最稳的做法是在路由器里给手机 MAC 绑定静态租约
（DHCP 静态分配）。不建议依赖 mDNS，安卓上表现不稳。

## 配置

`config.json`：

| 字段 | 默认 | 说明 |
|---|---|---|
| `host` | `0.0.0.0` | 监听地址，改成 `127.0.0.1` 就只允许本机访问 |
| `port` | `8080` | 端口 |
| `interval` | `2.0` | 采集间隔（秒）。调大可以省电，历史分辨率随之变粗 |
| `history_days` | `7` | 历史保留天数 |

命令行参数会覆盖配置文件：

```bash
python server.py --port 9000 --interval 5 --history-days 3
python server.py --demo          # 模拟数据，用来在电脑上预览界面
python server.py --verbose       # 打印每个请求，排查访问问题
```

## HTTP 接口

| 路径 | 说明 |
|---|---|
| `GET /` | 页面 |
| `GET /api/status` | 实时指标 + 最近 90 个采样点 |
| `GET /api/history?range=1d` | 历史曲线，`range` 取 `1h` `6h` `12h` `1d` `3d` `7d`，非法值回落 `1d` |
| `GET /api/health` | `{"ok":true}`，排查「网页打不开」时先打这个 |

`/api/status` 里任何数值都可能是 `null`（该机型读不到），页面显示 `—`，
`errors` 数组会列出降级原因：

```json
{
  "ts": 1796350460.8,
  "battery": {"percent": 78, "status": "DISCHARGING", "temperature_c": 31.4,
              "current_ma": 412, "voltage_v": 3.98, "source": "sysfs"},
  "memory": {"total": 8589934592, "used": 5632311420, "percent": 65.6},
  "errors": []
}
```

`/api/history` 返回对齐的数组，前端按下标取点：

```json
{
  "range": "1d", "from": 1796300000, "to": 1796386400, "interval": 60,
  "ts": [1796300030, 1796300090],
  "battery": [78.2, null], "memory": [61.0, 61.4],
  "thermal": [31.2, 31.5], "cpu": [42.1, 39.8]
}
```

页面支持用链接直接指定时间范围，方便在别的设备上留个入口：

```
http://192.168.1.23:8080/?range=6h
```

## 排障

| 现象 | 处理 |
|---|---|
| 浏览器打不开，但手机本地 `curl 127.0.0.1:8080` 正常 | 检查是否同一网段、手机是否连的是蜂窝网；路由器可能开了 AP 隔离 |
| 端口被占用 | `pkill -f server.py`，或改 `config.json` 的端口 |
| 电量显示 `—` | 没装 `termux-api` 包或 Termux:API 应用；单独跑 `termux-battery-status` 看报错 |
| WiFi 名称显示 `—` | `termux-wifi-connectioninfo` 需要定位权限，属正常降级 |
| 温度显示 `—` | Android 10 以后多数机型禁止读 `/sys/class/thermal`，会退化到电池温度 |
| 熄屏后失联 | 电池优化没关，或没加唤醒锁 |
| 曲线显示「数据积累中…」 | 服务刚起，还没攒够两个点，等一两分钟 |
| 曲线缺一大段 | 那段时间服务没在跑；缺失处会断线，而不是补一条假直线 |
| 手机发热明显 | 把 `interval` 调到 3~5 秒，或减少同时打开的页面 |
| 历史占空间太大 | 调小 `history_days`，或删 `data/history.jsonl` |

## 已知限制

- **只在局域网用**：没有登录鉴权，任何能连到你所在网段的人都能看到这些数据。
  不要做端口转发，不要暴露到公网。
- **后台存活依赖系统**：各家 ROM 的省电策略差异很大，个别机型即使加了唤醒锁也会被杀，
  只能靠 Termux:Boot 在重启后拉起。
- **温区数据不保证可读**：Android 10+ 越来越收紧 `/sys/class/thermal`，
  读不到时会退化成电池温度。
- **单实例**：没有做多用户、多设备汇总，一个服务对应一台手机。
- **精度取舍**：1 小时档是 2 秒原始点，看起来会有毛刺；6 小时以上是分钟均值，会平滑掉尖峰。

## 目录

```
phoneserver/
├── server.py          HTTP 服务与路由
├── collector.py       指标采集、降级链、历史曲线
├── web/index.html     页面（内联 CSS/JS，无外部资源）
├── config.json        端口、采集间隔、历史天数
├── start.sh           启动脚本（顺带拿唤醒锁）
├── docs/              README 用的截图
├── LICENSE            MIT
└── data/              运行时生成：history.jsonl
```

## License

[MIT](LICENSE) © 2026 lzy-silly

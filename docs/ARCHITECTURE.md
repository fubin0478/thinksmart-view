# 架构与开发

[返回首页](../README.md) · **简体中文** · [English](ARCHITECTURE_EN.md) · [完整安装教程](INSTALL.md) · [配置指南](USER_GUIDE.md)

系统运行在 **Ubuntu 24.04（ARM64）** 上，用 Weston（Wayland）显示界面，用 PipeWire 处理声音。每个功能都是一个独立的服务，用不到的可以单独关掉。

## 整体结构

```mermaid
flowchart LR
    phone["手机 / 电脑<br/>浏览器"]
    remote["蓝牙遥控器<br/>（可选）"]

    subgraph device["ThinkSmart View"]
        kiosk["全屏界面<br/>Weston + WebKit"]
        client["语音客户端<br/>:8090"]
        muse["Muse 连接<br/>musegadget"]
        hub["对话中枢<br/>:16688 / :16689"]
        home["主页和工具箱<br/>:8095"]
        music["音乐<br/>:8091"]
        monitor["服务器看板<br/>:8092"]
        tutor["AI 讲题<br/>:8096"]
        study["学习陪伴<br/>:8094"]
        admin["网页后台<br/>:8097"]
        gate["登录和可视对讲<br/>:18091"]
    end

    cloud["大模型<br/>Muse 云电脑<br/>EdgeTTS 朗读<br/>和风天气"]
    mac["Mac 伴侣<br/>语音克隆、看图<br/>（可选）"]

    kiosk --> client
    kiosk --> home
    kiosk --> music
    kiosk --> monitor
    kiosk --> tutor
    client <--> hub
    muse --> client
    remote -.-> client
    phone --> gate
    gate --> admin
    gate --> tutor
    gate --> study
    device --> cloud
    device -.-> mac
```

## 代码目录

- [`device/xiaozhi-client/`](../device/xiaozhi-client/)：语音客户端。负责唤醒、录音、回声消除、无线麦、设置页和屏保
  - 运行位置 `/opt/thinksmart/client/1.0.0-self`，端口 `:8090`
- [`device/xiaozhi-hub/`](../device/xiaozhi-hub/)：对话中枢。负责语音识别、大模型、朗读和各种工具
  - 运行位置 `/home/ubuntu/xiaozhi-hub-server`，端口 `:16688` 和 `:16689`
- [`device/home/`](../device/home/)：桌面主页、工具箱、闹钟、留言、倒数日和吃药提醒
  - 运行位置 `/usr/local/bin/thinksmart-home.py`，端口 `:8095`
- [`device/qqmusic/`](../device/qqmusic/)：音乐、电台、听书和环境声
  - 运行位置 `/usr/local/bin/thinksmart-qqmusic.py`，端口 `:8091`
- [`device/monitor/`](../device/monitor/)：服务器看板，以及浮在所有页面上面的语音卡片
  - 运行位置 `/usr/local/bin/thinksmart-monitor.py`，端口 `:8092`
- [`device/tutor/`](../device/tutor/)：AI 讲题、高拍仪、听写和错题本（按需 socket 激活，闲置自动释放内存）
  - 运行位置 `/usr/local/bin/thinksmart-tutor.py`，端口 `:8096`
- [`device/admin/`](../device/admin/)：网页后台（按需 socket 激活，闲置自动释放内存）
  - 运行位置 `/usr/local/bin/thinksmart-admin.py`，端口 `:8097`
- [`device/intercom/`](../device/intercom/)：可视对讲，也是从手机和电脑访问时的统一入口
  - 运行位置 `/usr/local/bin/thinksmart-intercom.py`，端口 `:18091`
- [`device/study/`](../device/study/)：坐姿和专注陪伴，以及家长看的统计页
  - 运行位置 `/usr/local/bin/thinksmart-study.py`，端口 `:8094`
- [`device/kiosk/`](../device/kiosk/)、[`device/system/`](../device/system/)：全屏界面、屏幕键盘、熄屏、调光、投屏、网络、插件、更新和备份工具
  - 运行位置 `/usr/local/bin/` 和 `/usr/local/sbin/`
  - 常驻的 Python 服务都由 `thinksmart_run.py` 启动：不把整个程序的语法树留在内存里，编译结果对得上源文件才复用，占内存少、启动快。新加服务时，照现有单元文件写 `ExecStartPre` 和 `ExecStart` 两行
- [`device/configs/etc/musegadget/`](../device/configs/etc/musegadget/)：Muse 能调用的命令（`commands.d/`）和给 Muse 看的设备说明
  - 装到 `/etc/musegadget/`；Muse SDK 装在 `/opt/musegadget/venv`，由 `musegadget.service` 运行
- [`device/hardware/`](../device/hardware/)：按机型覆盖的硬件配置（音频、触摸、显示），见[说明](../device/hardware/README.md)
- [`device/prebuilt/arm64/`](../device/prebuilt/arm64/)、[`device/configs/`](../device/configs/)：摄像头驱动、投屏旋转库、蓝牙 AAC 插件、Weston 帧时间防护库，以及系统服务和音频配置
- [`device/tests/`](../device/tests/)：测试
- [`tools/`](../tools/)：在电脑上用的同步和打包工具
- [`mac-companion/`](../mac-companion/)：可选的 Mac 伴侣，提供本地语音克隆和本地看图

## 各功能的技术细节

### 语音

- 唤醒用 Sherpa-ONNX 的 `kws-zh` 模型，识别也在本机完成。内置 6,764 个常用简体汉字的带调拼音，自定义唤醒词不用训练，添加后立刻生效
- 「你好小智」「你好缪斯」叫到以后，本机的识别模型先再听一遍才应答，全程不联网：先看这个词，不像再看最后 2.4 秒，两个词以听到的字为准。灵敏度的三档（防误醒、默认、高灵敏）各是一整套数值，只写在 `thinksmart_wakeword.py` 的 `WAKE_LEVELS` 里，屏幕设置、管理后台和语音程序共用
- 添加唤醒词时会拦下单字、同音连读和日常口语，避免误唤醒；「试喊检测」持续 18 秒，和正常对话完全隔离
- 回声消除用原生 WebRTC AEC；声音以 64 kbps Opus 传输，朗读边合成边播放
- 控制屏幕、音乐、闹钟、相框等靠一组 `self.*` 工具，比如 `self.screen.*`、`self.music.*`、`self.alarm.*`
- 时间、农历、天气、闹钟、音量、设备状态这类短句由本机直接回答，不经过大模型，也不写进对话记录；说得复杂或者问别的城市，才会交给大模型
- 听歌时被唤醒，音量会先柔和地降下来
- 录音和放音各走一条声音通道。通道偶尔会漏接一次系统的叫醒而停住，语音程序自己盯着：晚 0.3 秒左右就补发叫醒，3 秒没动静只重开停掉的那条，都不行才重启

### 无线麦

- 遥控器用蓝牙低功耗连到设备，按键走 HID；语音是 16 kHz 的 IMA ADPCM，在设备上解码后交给原来的语音识别
- 只有打开插件才会加载；声音只在进程之间的管道里传，不写文件，也不开网络端口
- 小米 RC001 / RC003 和 Chromecast 语音遥控器各存一套按键配置；ATVV 语音格式参考了 [HD838A/remote-mic-app](https://github.com/HD838A/remote-mic-app)

### Muse 联动

- 设备上运行 Meta 官方的 Muse Gadget SDK（`musegadget.service`，用独立账号 `musegadget` 运行）。手机 Muse App 通过蓝牙配对后，消息经 Muse 云端收发
- Muse 能调用的命令在 `/etc/musegadget/commands.d/`，每条都交给 `thinksmart-muse-hook`，再转给本机的语音客户端执行；网页后台的权限开关决定哪些命令能用
- 工作区默认在本机 `/home/musegadget/workspace`，有单独的存储配额；也可以授权一个 NAS 文件夹
- SDK Token 和配对资料存在 `/var/lib/musegadget`，在线更新不会动它们

### 屏幕和屏保

- 设备端和网页后台共用 `thinksmart_display.py` 校验屏保、自动息屏两套设置。`idle-blanker.py` 按本地时间分别判断时段，用单调时钟计算距上次操作的时间。进入屏保不会重新计时，息屏优先。
- 「纯黑」屏保显示黑色画面。自动息屏将背光驱动（WLED）设为 0。只有因指定时段自动息屏的设备才可在时段结束时自动亮屏。
- 点一下退出屏保时，有一层透明的保护挡住触摸；`tapguard.js` 还会拦掉浏览器多发的一次点击
- 专注、扫码、讲题时不会进入屏保
- 整个界面的字号不小于 15 px，深浅色都保持清楚的对比度

### 网络

- 改 DNS 和代理由 `thinksmart-net-ctl` 执行。改完会检查网络，不通就恢复成原来的设置
- DNS 预设有阿里、腾讯 DNSPod、114 和 Cloudflare；代理支持 HTTP、SOCKS5 和 PAC，会同步给浏览器、APT、在线更新和对话中枢
- 局域网地址始终直连

### 音乐

- 所有音乐来源都支持拖动进度（HTTP 206）、随机播放、按专辑或文件夹排序、收藏和歌词整理
- 飞牛音乐用原生接口登录，登录过期会自动重登；SMB 会自动识别免密访客或需要签名的账号
- SMB 在后台增量扫描，索引存在本机，几千首歌也能很快打开

### AI 讲题

- 扫码地址会自动选真实的局域网 IP，跳过代理产生的虚拟网卡
- 拍题默认等待首个字节 60 秒、首段正文 110 秒、总时长 240 秒，可以在网页后台或 `prefs.json` 的 `llm_timeouts` 里修改

### 可视对讲和服务器看板

- 前置摄像头（S5KC505A）每秒 15 帧，用 WebRTC AEC3 消除回声；没人通话时完全不占用处理器
- 服务器的流量周期和到期时间读自哪吒面板里每台服务器的 `public_note`

### 更新、后台和安全

- 在线更新只跟随 GitHub 上的正式版。自动更新在凌晨 03:30 进行，正在播放、通话或专注时会跳过
- 更新前先预检，更新后自检，不通过就恢复更新前的文件；用户数据在受保护清单里，更新不会碰
- 各个服务只在本机监听，从手机或电脑访问都要经过 `:18091` 登录；改密码、退出登录或关闭外网访问时，已经打开的连接会立刻断开
- 密钥和密码只存在设备上，权限为 `0600` / `0700`，后台密码用 `scrypt` 保存

## 常用命令

在电脑上同步代码到设备：

```bash
# 只对比仓库和设备上的文件，不改动
python tools/sync_device.py --host root@<设备IP> --diff

# 备份后同步有变化的文件，再自动检查
python tools/sync_device.py --host root@<设备IP> --apply --verify
```

10 寸屏的存储芯片只有 4 GB，空间不够时清掉用不到的系统部件（怎么分步做、怎么还原，写在这个文件的开头）：

```bash
# 只列出每一步能腾出多少，不改动
python tools/slim_device.py --host root@<设备IP>
```

在设备上导出备份：

```bash
# 脱敏配置包（不含密钥和登录信息，可以分享）
sudo /usr/local/sbin/thinksmart-backup export --mode sanitized --out /tmp/ts-sanitized.tar.gz

# 完整迁移备份包（含全部密钥和聊天记录，请自己保管好）
sudo /usr/local/sbin/thinksmart-backup export --mode full --out /tmp/ts-full.tar.gz
```

制作离线安装包：

```bash
python tools/build_baremetal_package.py --out-dir ./dist
```

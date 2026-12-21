<p align="center">
  <img src="docs/images/cover.webp" alt="木桌上的 ThinkSmart View，屏幕上是世界时钟，旁边放着耳机和笔" width="100%">
</p>

<h1 align="center">ThinkSmart View</h1>

<p align="center">
  <b>把闲置的联想 ThinkSmart View，变成家里的 AI 语音桌面屏</b><br>
  Meta Muse 联动 · 语音助手 · 天气日历 · 无损音乐 · AI 讲题
</p>

<p align="center">
  <a href="https://github.com/fubin0478/thinksmart-view/releases/latest"><img src="https://img.shields.io/github/v/release/fubin0478/thinksmart-view?display_name=tag&label=%E6%9C%80%E6%96%B0%E7%89%88%E6%9C%AC&color=0b7470" alt="最新版本"></a>
  <a href="#安装教程"><img src="https://img.shields.io/badge/%E9%80%82%E7%94%A8%E6%9C%BA%E5%9E%8B-CD--18781Y-2a2d31" alt="适用机型 CD-18781Y"></a>
  <a href="https://github.com/justhalfbit/thinksmart-ubuntu-image"><img src="https://img.shields.io/badge/Ubuntu-24.04%20ARM64-E95420" alt="Ubuntu 24.04 ARM64"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-blue" alt="GPL-3.0"></a>
</p>

<p align="center">
  <b>简体中文</b> · <a href="README_EN.md">English</a><br>
  <a href="#muse-联动">Muse 联动</a>&nbsp;· <a href="#其他功能">其他功能</a>&nbsp;· <a href="#安装教程">安装教程</a>&nbsp;· <a href="docs/USER_GUIDE.md">配置指南</a>&nbsp;· <a href="https://github.com/fubin0478/thinksmart-view/releases">更新日志</a>&nbsp;· <a href="#常见问题">常见问题</a>
</p>

ThinkSmart View 原本是联想的办公会议屏。装上这套系统，它就是一台独立的家庭桌面屏：说话能用，点屏幕也能用，横放竖放都合适。

**v2.0.0 新增无线麦。** 用小米蓝牙遥控器 2 或 2 Pro [按住说话、用按键改 Muse 草稿](docs/USER_GUIDE.md#无线麦和小米遥控器)。也可以控制音乐、音量和屏幕。无线麦默认关闭，原来的触屏和语音用法照旧。

<sub>最上面是设计示意图，下面都是真实界面，里面的对话、人名、歌曲和服务器都是演示内容。</sub>

## Muse 联动

一块屏，两个 AI 助手，各管一摊：

- **「你好小智」**：马上要答案的事，比如天气、放歌、定闹钟，由你选的大模型几秒内回答
- **「你好缪斯」**：要花时间的事，比如查资料、比价格、排行程，交给 Muse 在云电脑上慢慢做，做完回来告诉你

Muse 还能操作这块屏：在家里喊它，或者出门在外用手机 Muse App 发一句，都行。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/muse-dark.webp">
    <img src="docs/images/muse-light.webp" alt="屏幕上的 Muse 页：后台任务、给孩子的大喇叭传话、带二维码的降价提醒卡片，横屏和竖屏两种排版" width="100%">
  </picture>
</p>

### 交给它，做完会回来告诉你

- 说「你好缪斯」，或者在 Muse 页上打字、按住说话，都能把事情交给它
- 它在后台做事时，屏幕上显示「后台执行中」，可以随时点「确认」「继续」「取消」「查看进度」
- 做完会把结果念出来；需要细看的，会发一张卡片到屏幕上：重要的数字放大，链接变成二维码，手机一扫就能打开
- 想多聊几句，点右上角的电话就能直接通话，音乐自动调小，挂断后恢复

### 人在外面，家里照样听你的

在手机 Muse App 里说一句，家里的屏马上照做：

- 「跟孩子们说：先写作业，我 7 点到家」：屏幕先响一声提示音，再大声念出来
- 「明早 6:40 叫醒大宝」：闹钟直接设在家里的屏上；工作日闹钟会跟着节假日和调休走
- 「大宝明天第三节换成体育」：课表马上改好；拍一张课表照片发给它，整张都能导进来
- 「家里的屏现在怎么样？」：音量、亮度、正在放的歌一问就知道，也能远程放歌、调亮度、换页面
- 「今天家里有什么事？」：天气、闹钟、孩子们的课、打卡进度、倒数日和未读留言，一次说清

### 家里有事，它会先告诉你

不用一直盯着，屏幕会主动给你手机上的 Muse 发消息：

- 闹钟响了没人关
- 吃药、打卡过了时间还没完成
- 服务器掉线，或者恢复了
- 深夜还亮着灯（用光线传感器判断，默认关闭）
- 孩子点一下屏幕上的「我到家了」「家里缺东西」「回个电话」，你的手机马上收到

### 一句话，全家换个状态

- **晚安**：关掉屏幕，音量降到 35% 以下，放 30 分钟雨声，进入免打扰
- **静音**：屏幕亮着，暂停播放并静音 60 分钟，到点自动恢复
- **正常**：亮屏、自动调亮度、停掉助眠声、音量还原

在屏幕、网页后台和手机 Muse App 上都能切换。

### 放心交给它

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/muse-admin-dark.webp">
    <img src="docs/images/muse-admin-light.webp" alt="网页后台的 Muse 设置：电脑上是 7 个权限开关和夜间勿扰，手机上是三种场景和「你好缪斯」开关" width="100%">
  </picture>
</p>

- **能做什么由你定**：各项权限单独设置，可一键只保留只读权限
- **夜间勿扰** 默认从 23:00 到次日 07:00。手机卡片在亮屏时静默弹出，息屏时只保存，不唤醒。闹钟和紧急消息照常。
- **删东西先确认**：要一次删掉一批闹钟、留言这类内容，它必须先问过你
- **存储空间** 默认在本机。需要更多容量时，可在「Muse → 存储空间」[授权本地 NAS 文件夹](docs/USER_GUIDE.md#muse-存储空间)。每台屏单独设置，Muse 可在该文件夹内读写和删除文件。

### 用手机把一份通知变成出门清单

在 Muse App 选中已配对的屏幕，附上通知图片或 PDF，告诉 Muse「发到智能收件箱，提取集合时间和要带的东西，等我核对」。在联想屏打开 **Muse → 家庭助手 → 收件箱**，核对后点「加入任务」。没有 NAS 也能用。

- 想让家人做选择，可以[发送图片、文件和按钮](docs/USER_GUIDE.md#从手机发卡片到联想屏)。需要归档和识别时，使用[智能文件收件箱](docs/USER_GUIDE.md#智能文件收件箱)。
- [家庭助手](docs/USER_GUIDE.md#muse-家庭助手)可以置顶任务、检索私人知识库，按需开启 08:00 晨报和 21:00 晚报。
- 在屏保样式中选择 [Muse 桌面](docs/USER_GUIDE.md#muse-桌面屏保)，显示任务进度和家庭留言。默认保留原屏保。
- 已有用户可在[连接与配对](docs/USER_GUIDE.md#muse-升级和断线恢复)检查 SDK 版本、查看断线记录。升级保留配对和存储设置。

### 四步开启

1. 在网页后台「设置 → 功能插件」里打开「Muse 云电脑助手」
2. 进入「设置 → 设备与系统 → 维护与更新」，在「环境体检与组件安装中心」点 **「一键安装 Muse SDK」**（如需走代理，可在上方填写统一安装代理后安装；设备会自动安装运行环境、配置隔离账号与本机存储配额并实时显示安装进度）
3. 到 [Muse 官网](https://gadgets.muse.ai/settings/sdk-tokens)生成一个 SDK Token，粘贴保存，再点「开启蓝牙配对」
4. 在手机 Muse App 里打开 **Settings → Devices → Developer mode** 下的 **Allow community devices**，再用 **Add Device** 添加「MuseGadget」

看到「已连上 Muse 云电脑」就好了。想喊「你好缪斯」，再到「总览与场景」里打开它，不占自定义唤醒词的名额。

<sub>Muse 是 Meta 的服务，需要你自己的 Muse 账号。本项目通过 Muse 官方的 Gadget SDK 接入，和 Meta 没有隶属关系。</sub>

## 其他功能

不接 Muse，它也是一台好用的家庭桌面屏：

- **插电就能用**：唤醒和语音识别都在设备上完成，不用另外开一台电脑
- **可以不花钱**：只需要填一个大模型 API Key，智谱的 `glm-4-flash` 就是免费的
- **资料留在家里**：聊天记录、留言和密钥都存在设备上，管理后台默认只能在家里打开
- **升级很省心**：新版本在屏幕上点一下就能装，自检没通过会自动退回上一版

### 语音助手

说一声「你好小智」，就能聊天、查天气、放歌、定闹钟、调屏幕。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/voice-dark.webp">
    <img src="docs/images/voice-light.webp" alt="语音助手：回答天气问题时，屏幕顶部浮出天气卡片" width="100%">
  </picture>
</p>

- 唤醒词可以自己起，在屏幕上试喊一声就知道灵不灵
- 时间、天气、闹钟这类问题由设备直接回答，不经过大模型，也不花钱

### 桌面主页

时间、天气、日历、正在放的歌和家人的留言，都在一页上。竖起来放，会自动换成竖版排版。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/home-dark.webp">
    <img src="docs/images/home-light.webp" alt="桌面主页：横屏和竖屏两种排版" width="100%">
  </picture>
</p>

- 四套桌面主题可以随时换：经典桌面、照片铺满屏的画报、会跟着说话变表情的小伙伴、光环跟着音乐起伏的光谱。[怎么换](docs/USER_GUIDE.md#换桌面主题)

### 音乐

NAS 里的无损音乐、QQ 音乐和电台，都在一个播放器里。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/music-dark.webp">
    <img src="docs/images/music-light.webp" alt="音乐：飞牛音乐曲库和歌词" width="100%">
  </picture>
</p>

- 支持 OpenSubsonic / Navidrome、飞牛音乐、SMB 共享文件夹和 U 盘，可以同时开着用
- 也能当 AirPlay 投屏和蓝牙音箱

### AI 讲题

拍一道题，它会像老师一样画图、一步步提问，带着孩子自己想出来，而不是直接给答案。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/tutor-dark.webp">
    <img src="docs/images/tutor-light.webp" alt="AI 讲题：在黑板上画出梯形的高，再分步提问" width="100%">
  </picture>
</p>

- 手机扫码传作业照片，或者接一台高拍仪，停笔几秒它就检查整页
- 做错的题自动收进错题本，到时间提醒复习

### 还有这些

- **工具箱**：科学计算器、英语词典、课程表和汇率换算
- **留言和提醒**：家人用手机给屏幕留言；吃药提醒、闹钟和倒数日
- **专注和睡眠**：番茄钟配 12 种环境声；助眠声音慢慢变小，早上慢慢亮屏叫醒你
- **世界时钟和屏保**：各地的时间和天气一屏看清；大时钟、翻页时钟和纯黑屏保
- **服务器看板**：填上哪吒 v1 面板的地址，所有服务器的负载和流量自动列出来
- **视频通话**：手机打开网页，就能和家里的屏幕通话
- **插件中心**：每个功能都能单独关掉，省下内存

想知道它是怎么做出来的，可以看[架构与开发](docs/ARCHITECTURE.md)。

## 安装教程

> [!IMPORTANT]
> 只支持联想 ThinkSmart View **`CD-18781Y`**（2GB 内存、8GB 存储，型号印在机身背面或底部），不支持 ThinkSmart View Plus 和其他型号。

先看看你的机器是哪种情况：

- **还是原厂系统**：先照着[完整安装教程](docs/INSTALL.md)，用电脑刷入 Ubuntu 24.04（约 15 分钟），再执行下面的安装命令
- **已经刷好 [`thinksmart-ubuntu-image`](https://github.com/justhalfbit/thinksmart-ubuntu-image)**：直接执行下面的安装命令（2～3 分钟）
- **已经装过这套系统**：在屏幕上点「设置 → 系统 → 检查更新 → 立即更新」（1～2 分钟）。v1.1.0 及更早的版本，要先按 [v1.2.0 的说明](https://github.com/fubin0478/thinksmart-view/releases/tag/v1.2.0)执行一行命令

用 SSH 登录设备，依次执行：

```bash
git clone https://github.com/fubin0478/thinksmart-view.git
cd thinksmart-view
bash device/install.sh --check          # 先检查，不改动任何东西
sudo bash device/install.sh --apply     # 一键安装全部功能
sudo reboot                             # 重启后生效
```

重启后，用手机或电脑打开 `http://<设备IP>:18091/admin/`：

1. 用初始账号 **`admin`**、密码 **`admin`** 登录，并马上改掉密码
2. 在「设置 → 大模型」里填一个 API Key
3. 对着屏幕说「你好小智」
4. 想用 Muse，照着上面的[四步开启](#四步开启)做
5. 所有依赖与扩展组件安装均统一收口在「设置 → 设备与系统 → 维护与更新」的「环境体检与组件安装中心」：支持一键全量体检，并分别提供「一键补齐缺失依赖」「一键安装 Clash / Mihomo」「一键安装 Muse SDK」三个独立安装按钮与实时步骤进度条

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/web-admin-dark.webp">
    <img src="docs/images/web-admin-light.webp" alt="网页后台：电脑和手机上的大模型设置页" width="100%">
  </picture>
</p>

设备 IP 在屏幕的「设置 → 系统」里能看到。天气、音乐、讲题等功能要准备什么，见[配置指南](docs/USER_GUIDE.md)。

> [!TIP]
> 高拍仪和 U 盘要接在**自带电源的 USB Hub** 上。设备底部的接口供电不够，直接插容易掉线。

## 文档

- [完整安装教程](docs/INSTALL.md)：备份原厂固件、刷入 Ubuntu、离线安装包、换机恢复
- [配置指南](docs/USER_GUIDE.md)：要准备哪些账号、大模型怎么选、曲库和唤醒词怎么设
- [架构与开发](docs/ARCHITECTURE.md)：系统架构图、代码目录、各功能的技术细节、常用命令
- [更新日志](https://github.com/fubin0478/thinksmart-view/releases)：每个版本改了什么

## 常见问题

<details>
<summary><b>不接 Muse 能用吗？</b></summary>

能。Muse 是可选插件，默认关闭；不打开时它不占内存，其他功能都照常用。

</details>

<details>
<summary><b>「你好小智」和「你好缪斯」会不会搞混？</b></summary>

不会。两个唤醒词各走各的：「你好小智」交给你选的大模型，马上回答；「你好缪斯」直接交给 Muse。「你好缪斯」是另外加的，不占那 2 个同时启用的唤醒词名额。

</details>

<details>
<summary><b>没有 Mac 也能用吗？每个月要花多少钱？</b></summary>

能用，功能是完整的。Mac 只用来做本地语音克隆和本地看图，属于可选项。

日常只需要一个大模型 API Key：用智谱的 `glm-4-flash` 和 `glm-4v-flash` 可以做到 0 元；用 DeepSeek 或通义千问，一般家庭每月大约 1～5 元。

</details>

<details>
<summary><b>在线更新会不会覆盖我的设置和聊天记录？</b></summary>

不会。Wi-Fi、API Key、密码、唤醒词、闹钟、音乐登录、Muse 的 Token 和配对、聊天记录都受保护，更新时不会覆盖也不会删除。新版本自检没通过，还会自动退回更新前的版本。

</details>

<details>
<summary><b>自己起的唤醒词有什么要求？</b></summary>

- 4～5 个常用的简体汉字，不能用英文、数字和标点
- 不能是同一个字连着念（哈哈哈哈），也不能是平时常说的话（打开音乐），不然容易误唤醒
- 多音字可以点一下换读音
- 最多保存 5 个，同时启用 2 个

这样限制，是为了在 2GB 内存的设备上既叫得灵，又不会乱响应。

</details>

<details>
<summary><b>DNS 或代理填错了，会不会连不上设备？</b></summary>

不会。保存前可以先测试；保存后如果网络不通，会自动恢复成原来的设置。家里局域网的地址始终直连，不走代理。

</details>

<details>
<summary><b>高拍仪或 U 盘为什么会掉线？</b></summary>

设备底部的 Type-C 口供电有限，带不动有补光灯的高拍仪和高速 U 盘。请换成自带 5V 或 PD 电源的 USB Hub。

</details>

<details>
<summary><b>iPhone 找不到设备，或者投屏一直黑屏？</b></summary>

AirPlay 的开关在屏幕上的「设置 → 声音」，后台在「设备」页。1.2.1 起它不在插件中心里了。

- 列表里没有这台设备：先打开这个开关；手机和设备要连同一个 Wi-Fi，不要用访客网络。
- 点了投屏一直黑屏：iOS 27 起，有的 iPhone 要求接收端支持 H.265。设备发现后会自动切换，在手机上再点一次「屏幕镜像」就行。

</details>

## 隐私与安全

- **仓库里没有任何密码和密钥**：它们只在你的设备上生成和保存
- **后台必须登录，外网默认关闭**：通话、讲题和后台共用一个管理员账号；从外面访问默认会被拒绝，要你亲手打开；改密码后，已登录的网页会立刻失效
- **哪些内容会离开设备**：默认设置下，语音识别在设备上完成；对话文字会发给你自己选的大模型，朗读使用微软 EdgeTTS
- **Muse 能碰到什么**：对 Muse 说的话和交给它的事会发到 Muse 的云端；它只能通过你打开的权限操作这块屏，访问不了家里的其他设备

## 致谢与许可

- **上游项目**：[`justhalfbit/thinksmart-ubuntu-image`](https://github.com/justhalfbit/thinksmart-ubuntu-image)、[`rickx/ubuntu-thinksmart`](https://github.com/rickx/ubuntu-thinksmart)、[`xiaozhi-esp32-server`](https://github.com/xinnan-tech/xiaozhi-esp32-server)、[`Sherpa-ONNX`](https://github.com/k2-fsa/sherpa-onnx)、[`UxPlay`](https://github.com/FDH2/UxPlay)
- **贡献者**：[swizardlv](https://github.com/swizardlv) 带来了世界时钟、飞牛音乐和 SMB 共享的最初版本，[linysky](https://github.com/linysky) 找到并修复了插件中心和在线更新的问题，[khao1110](https://github.com/khao1110) 提了很多有用的建议，还查清了大屏突然黑一下的原因，[fly2fire](https://github.com/fly2fire) 带来了 Immich 相册的最初版本
- **开源协议**：[GPL-3.0](LICENSE)。[`device/prebuilt/arm64/`](device/prebuilt/arm64/) 里的驱动和底层组件按各自上游的许可分发，见[说明](device/prebuilt/arm64/README.md)

觉得有用的话，欢迎点个 Star；遇到问题请到 [Issues](https://github.com/fubin0478/thinksmart-view/issues) 告诉我们。

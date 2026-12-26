<p align="center">
  <img src="docs/images/cover-v2.webp" alt="ThinkSmart View 2.0 宣传图：木桌上的联想屏，旁边放着小米蓝牙遥控器和耳机，图上写着「新增小米蓝牙语音遥控器支持」" width="100%">
</p>

<h1 align="center">ThinkSmart View</h1>

<p align="center">
  <b>把闲置的联想 ThinkSmart View，变成家里的 AI 语音桌面屏</b><br>
  无线麦 · Meta Muse 联动 · 主题商店 · 语音助手 · 无损音乐 · AI 讲题 · 金融行情
</p>

<p align="center">
  <a href="https://github.com/fubin0478/thinksmart-view/releases/latest"><img src="https://img.shields.io/github/v/release/fubin0478/thinksmart-view?display_name=tag&label=%E6%9C%80%E6%96%B0%E7%89%88%E6%9C%AC&color=0b7470" alt="最新版本"></a>
  <a href="#安装教程"><img src="https://img.shields.io/badge/%E9%80%82%E7%94%A8%E6%9C%BA%E5%9E%8B-CD--18781Y-2a2d31" alt="适用机型 CD-18781Y"></a>
  <a href="https://github.com/justhalfbit/thinksmart-ubuntu-image"><img src="https://img.shields.io/badge/Ubuntu-24.04%20ARM64-E95420" alt="Ubuntu 24.04 ARM64"></a>
  <a href="LICENSE"><img src="https://img.shields.io/badge/License-GPL--3.0-blue" alt="GPL-3.0"></a>
</p>

<p align="center">
  <b>简体中文</b> · <a href="README_EN.md">English</a><br>
  <a href="#无线麦">无线麦</a>&nbsp;· <a href="#muse-联动">Muse 联动</a>&nbsp;· <a href="#主题商店">主题商店</a>&nbsp;· <a href="#其他功能">其他功能</a>&nbsp;· <a href="#安装教程">安装教程</a>&nbsp;· <a href="docs/USER_GUIDE.md">配置指南</a>&nbsp;· <a href="https://github.com/fubin0478/thinksmart-view/releases">更新日志</a>&nbsp;· <a href="#常见问题">常见问题</a>
</p>

ThinkSmart View 原本是联想的办公会议屏。装上这套系统，它就是一台独立的家庭桌面屏：说话能用，点屏幕也能用，横放竖放都合适。

## 无线麦

拿起小米蓝牙遥控器，按住语音键说话，松开就发出去。不用喊唤醒词，也不用走到屏幕跟前。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/remote-mic-dark.webp">
    <img src="docs/images/remote-mic-light.webp" alt="网页后台的无线麦页：遥控器已连接、电量 88%，可以选型号，单击、双击、长按分开设置，点图上的按键就能改它的功能，电脑和手机两种排版" width="100%">
  </picture>
</p>

- **按住就说**：语音键默认交给小智，也能改成交给 Muse，或者设一个键「下一句用 Muse」
- **一只遥控器管整块屏**：TV 键打开音乐，上下键切歌，左右键快退快进 10 秒，确定键播放、暂停，音量键调声音，主页键回主页，菜单键打开 Muse，电源键亮屏、息屏
- **按键随你改**：三款遥控器分别保存键位。普通键支持单击、双击和长按，可用「测试按键」逐个核对

### 三步连上

1. 在网页后台打开「无线麦」，点右上角的开关
2. 把遥控器靠近屏幕，小米长按「主页 + 菜单」，Chromecast 长按「主页 + 返回」，再点「搜索遥控器」
3. 在搜到的结果里点自己的遥控器，确认配对，看到「已连接」就好了

<sub>小米蓝牙遥控器 2 Pro（RC003）已在联想屏上实测。小米普通版 2（RC001）和 Google Chromecast 语音遥控器为实验性适配，仍待实物验证。配对后，它和原来电视或电脑的连接可能会断开。无线麦默认关闭，不保存录音；机身麦克风开关关着或正在通话时，它不会录音。[详细说明](docs/USER_GUIDE.md#无线麦和小米遥控器)</sub>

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

### 用遥控器跟 Muse 说

有了[无线麦](#无线麦)，坐在沙发上也能把事情交给 Muse：

- 在网页后台把遥控器的语音键设成「按住说话 · Muse」
- 按「菜单」键打开 Muse 页，按住语音键说话，说的话先变成草稿
- 左右键挪光标，返回键删一个字，确定键发出去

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
    <img src="docs/images/muse-admin-light.webp" alt="网页后台的 Muse 云电脑页：电脑上是分好组的权限开关，手机上是三种场景和「你好缪斯」开关" width="100%">
  </picture>
</p>

- **能做什么由你定**：各项权限单独设置，可一键只保留只读权限
- **夜间勿扰**：默认 23:00 到次日 07:00。手机发来的卡片，亮屏时静静弹出，息屏时只保存、不点亮屏幕；闹钟和紧急消息照常响
- **删东西先确认**：要一次删掉一批闹钟、留言这类内容，它必须先问过你
- **存储空间**：默认存在本机；需要更多容量时，可以在「Muse 云电脑 → 家庭与文件」里[授权一个 NAS 文件夹](docs/USER_GUIDE.md#muse-存储空间)。每台屏单独设置，Muse 能在这个文件夹里读写和删除文件

### 用手机把一份通知变成出门清单

在手机 Muse App 里选中这块屏，附上通知的图片或 PDF，告诉 Muse「发到智能收件箱，提取集合时间和要带的东西，等我核对」。回到家，在屏幕上打开 **Muse → 家庭助手 → 收件箱**，核对一下，点「加入任务」就好。没有 NAS 也能用。

- **发卡片让家人选**：图片、文件和按钮都能[发到屏幕上](docs/USER_GUIDE.md#从手机发卡片到联想屏)，家人点一下，结果就回到你手机
- **通知自动归档**：[智能文件收件箱](docs/USER_GUIDE.md#智能文件收件箱)收好原件，把时间、地点和要带的东西提取出来
- **任务和简报**：[家庭助手](docs/USER_GUIDE.md#muse-家庭助手)能置顶任务、查私人资料，还可以打开 08:00 晨报和 21:00 晚报
- **屏保上看任务**：屏保样式选 [Muse 桌面](docs/USER_GUIDE.md#muse-桌面屏保)，平时就能看到任务进度和家庭留言；不选就还是原来的屏保

升级会保留 Muse 的配对和存储设置；连不上时，可以看[最近的连接记录](docs/USER_GUIDE.md#muse-升级和断线恢复)。

### 四步开启

1. 在网页后台「设置 → 功能开关」里打开「Muse 云电脑」
2. 进入「设置 → 系统更新」，在「组件」里找到「Muse 云电脑」，点 **「安装」**，等进度条走完。要走代理的话，先在最下面的「安装时走代理」里填好
3. 到 [Muse 官网](https://gadgets.muse.ai/settings/sdk-tokens)生成一个 SDK Token，粘贴保存，再点「开启蓝牙配对」
4. 在手机 Muse App 里打开 **Settings → Devices → Developer mode** 下的 **Allow community devices**，再用 **Add Device** 添加「MuseGadget」

「状态」里显示「已连上」就好了。想喊「你好缪斯」，也在这一页打开它，不占自定义唤醒词的名额。

<sub>Muse 是 Meta 的服务，需要你自己的 Muse 账号。本项目通过 Muse 官方的 Gadget SDK 接入，和 Meta 没有隶属关系。</sub>

## 主题商店

五套桌面主题，在网页后台的「主题商店」里点一下就能换上，几秒生效，不用重启。这是其中的「窗景」：

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/vista-dark.webp">
    <img src="docs/images/vista-light.webp" alt="窗景主题：横屏是清晨的湖和远山，竖屏是晴天的雪山；大字的时间、天气、倒数日、留言、音乐和底栏都放在风景上" width="100%">
  </picture>
</p>

- **经典桌面**：时间、天气、日历、音乐和底栏都在一页上
- **窗景**：一张安静的风景照铺满屏幕，跟着天气和早晚自己换；天气、音乐、讲题、设置这些页面也一起换上
- **画报**：照片铺满屏幕，点一下才浮出日历、音乐和底栏；没有照片时，换成跟着天气变的风景
- **小伙伴**：会动的小球「球球」，叫小智时睁大眼睛听，回答时嘴巴跟着动
- **光谱**：光环跟着正在放的歌起伏；点光环沉浸听歌，左右滑切歌，上下滑调音量

换上之前，可以先看横屏、竖屏、深色、浅色四种样子：

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/theme-store-dark.webp">
    <img src="docs/images/theme-store-light.webp" alt="网页后台的主题商店：电脑上是经典桌面、窗景、画报三套主题的横屏和竖屏效果，手机上是窗景主题的详情和「换上这个主题」按钮" width="100%">
  </picture>
</p>

底栏图标能自己排顺序，用不到的可以关掉；五套主题共用一套底栏，换主题不用重排。[详细说明](docs/USER_GUIDE.md#换桌面主题)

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
- 灵敏度分三档：平时用「默认」，电视常开选「防误醒」，离得远或者说话轻选「高灵敏」
- 时间、天气、闹钟这类问题由设备直接回答，不经过大模型，也不花钱

### 桌面主页

时间、天气、日历、正在放的歌和家人的留言，都在一页上。竖起来放，会自动换成竖版排版。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/home-dark.webp">
    <img src="docs/images/home-light.webp" alt="桌面主页：横屏和竖屏两种排版" width="100%">
  </picture>
</p>

- 想换个样子？[主题商店](#主题商店)里还有窗景、画报、小伙伴和光谱四套主题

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

### 金融行情

A股、港股、美股、期货、黄金和汇率，在一块屏上看，交易时段最快约 3 秒刷新一次。

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/market-dark.webp">
    <img src="docs/images/market-light.webp" alt="金融行情：横屏左边是上证指数的分时走势，右边是自选列表；竖屏是大盘页，有常看的指数、涨跌家数、成交额和行业板块" width="100%">
  </picture>
</p>

- 自选最多放 64 个，打名称、拼音首字母或代码就能加；大盘页还有涨跌家数、成交额和行业板块
- 一家数据源断了，自动换下一家；也能设成屏保，屏幕闲着时显示走势
- 默认关闭，在网页后台「设置 → 功能开关」里打开。报价可能延迟，仅供参考，不构成投资建议。[详细说明](docs/USER_GUIDE.md#金融行情)

### 还有这些

- **工具箱**：科学计算器、英语词典、课程表和汇率换算
- **留言和提醒**：家人用手机给屏幕留言；吃药提醒、闹钟和倒数日
- **专注和睡眠**：番茄钟配 12 种环境声；助眠声音慢慢变小，早上慢慢亮屏叫醒你
- **世界时钟和屏保**：各地的时间和天气一屏看清；大时钟、翻页时钟和纯黑屏保
- **电子相框**：在网页后台上传照片，或者跟随一个 Immich 相册；选它做屏保，屏幕闲着时就轮流放照片
- **服务器看板**：用哪吒面板看负载和流量，用 Uptime Kuma 看服务可用率、延迟和证书到期时间。可单独启用或左右切换
- **视频通话**：手机打开网页，就能和家里的屏幕通话
- **功能开关**：每个功能都能单独关掉，省下内存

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
5. 想用小米遥控器说话，照着上面的[三步连上](#三步连上)做
6. 缺组件时，到「设置 → 系统更新」看「组件」：系统依赖缺了点「补齐」，Clash、Muse、离线看图没装的点「安装」

不知道某一项在哪，就在后台「设置」的最上面搜，打平时说的话就行，比如「叫不醒」「太亮」：

<p align="center">
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/images/web-admin-dark.webp">
    <img src="docs/images/web-admin-light.webp" alt="网页后台的设置：电脑上搜「叫不醒」，直接跳到唤醒灵敏度的三档；手机上搜「音乐」，列出所有相关的设置" width="100%">
  </picture>
</p>

设备 IP 在屏幕的「设置 → 系统」里能看到。天气、音乐、讲题等功能要准备什么，见[配置指南](docs/USER_GUIDE.md)。

> [!TIP]
> 高拍仪和 U 盘要接在**自带电源的 USB Hub** 上。设备底部的接口供电不够，直接插容易掉线。

## 文档

- [完整安装教程](docs/INSTALL.md)：备份原厂固件、刷入 Ubuntu、离线安装包、换机恢复
- [配置指南](docs/USER_GUIDE.md)：要准备哪些账号，大模型、唤醒词、曲库、无线麦和 Muse 怎么设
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
<summary><b>没有小米遥控器能用吗？</b></summary>

能。无线麦是可选功能，默认关闭；不打开时，触屏和语音唤醒都照常用。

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
<summary><b>叫不醒，或者老是自己醒，怎么办？</b></summary>

先看看机身上的麦克风开关有没有关着。再到屏幕的「设置 → 小智」，或者网页后台的「设置 → 唤醒与对话」，换一档「灵敏度」：

- 离得远或者说话轻，叫不醒：选「高灵敏」
- 电视常开，老是自己醒：选「防误醒」
- 其他时候用「默认」

换好后，在屏幕上点「试喊检测」，18 秒内喊一声，就知道灵不灵。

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
<summary><b>iPhone 找不到设备，或者投屏黑屏、变形？</b></summary>

AirPlay 的开关在屏幕上的「设置 → 声音」，网页后台在「设置 → 屏幕与声音」。1.2.1 起它不在功能开关里了。

- 列表里没有这台设备：先打开这个开关；手机和设备要连同一个 Wi-Fi，不要用访客网络。
- 点了投屏一直黑屏：iOS 27 起，有的 iPhone 要求接收端支持 H.265。设备发现后会自动切换，在手机上再点一次「屏幕镜像」就行。
- 横屏投屏画面被拉宽：v2.0 已经修好，更新到最新版就行。
- 从 Mac 投屏，声音也跟着过来了：在 Mac 的「控制中心 → 声音」里选回 Mac 的扬声器，画面照常投。

</details>

## 隐私与安全

- **仓库里没有任何密码和密钥**：它们只在你的设备上生成和保存
- **后台必须登录，外网默认关闭**：通话、讲题和后台共用一个管理员账号；从外面访问默认会被拒绝，要你亲手打开；改密码后，已登录的网页会立刻失效
- **哪些内容会离开设备**：默认设置下，语音识别在设备上完成；对话文字会发给你自己选的大模型，朗读使用微软 EdgeTTS
- **无线麦只在你按下语音键后收音**：录音不保存，识别用的是你设置好的语音服务
- **Muse 能碰到什么**：对 Muse 说的话和交给它的事会发到 Muse 的云端；它只能通过你打开的权限操作这块屏，访问不了家里的其他设备

## 致谢与许可

- **上游项目**：[`justhalfbit/thinksmart-ubuntu-image`](https://github.com/justhalfbit/thinksmart-ubuntu-image)、[`rickx/ubuntu-thinksmart`](https://github.com/rickx/ubuntu-thinksmart)、[`xiaozhi-esp32-server`](https://github.com/xinnan-tech/xiaozhi-esp32-server)、[`Sherpa-ONNX`](https://github.com/k2-fsa/sherpa-onnx)、[`UxPlay`](https://github.com/FDH2/UxPlay)
- **贡献者**：[swizardlv](https://github.com/swizardlv) 带来了世界时钟、飞牛音乐和 SMB 共享的最初版本，[linysky](https://github.com/linysky) 找到并修复了插件中心和在线更新的问题，[khao1110](https://github.com/khao1110) 提了很多有用的建议，还查清了大屏突然黑一下的原因，[fly2fire](https://github.com/fly2fire) 带来了 Immich 相册的最初版本，[morecrazyang](https://github.com/morecrazyang) 找到了连 Wi-Fi、Muse 通话和 Mac 投屏的几个问题，还给出了改法
- **提建议、报问题**：[thejimkeen](https://github.com/thejimkeen) 建议接入 Uptime Kuma 和增加行情看板，[wenxin1221-design](https://github.com/wenxin1221-design) 建议收起过长的模型列表，还发现声音连不上时屏幕上没有回答，[irol765](https://github.com/irol765) 发现屏保相框两边发黑，[wanjq1991](https://github.com/wanjq1991) 建议加上亮屏记录，还查到了搜不到 Wi-Fi 的原因
- **开源协议**：[GPL-3.0](LICENSE)。[`device/prebuilt/arm64/`](device/prebuilt/arm64/) 里的驱动和底层组件按各自上游的许可分发，见[说明](device/prebuilt/arm64/README.md)

觉得有用的话，欢迎点个 Star；遇到问题请到 [Issues](https://github.com/fubin0478/thinksmart-view/issues) 告诉我们。

<sub>截图都是真实界面，里面的对话、人名、歌曲和服务器是演示内容，行情是 2026 年 12 月 25 日收盘后的数据。窗景图里的照片由 Michal Klajban、Isiwal、Roy Egloff（CC BY-SA 4.0）和 Kenny Muir（CC BY 2.0）拍摄，裁剪并调了明暗，图片按各自原来的许可发布，[出处在这里](device/home/web/vista/CREDITS.md)。</sub>

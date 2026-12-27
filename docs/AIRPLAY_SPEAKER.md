# 仅作 AirPlay 音箱（可选）

默认继续使用 UxPlay。需要纯音频时，可另外安装 `thinksmart-airplay2`，在设备声音设置或网页后台打开「仅作 AirPlay 音箱」，再启用 AirPlay。在 iPhone 或 iPad 的音乐播放卡片中选择设备名。切换前先结束播放、镜像和通话。音量范围为 45 dB，建议从 10% 开始试听。关闭仅音箱开关即可恢复原投屏入口。

## 构建

在独立的 Ubuntu 24.04 构建环境中，使用与目标机一致的架构（例如 arm64）。无需在屏幕上安装编译器。以下命令从仓库根目录执行，构建过程使用普通用户。

```sh
sudo apt-get update
sudo apt-get install --no-install-recommends build-essential dpkg-dev python3 ca-certificates
sudo apt-get build-dep --no-install-recommends ./tools/airplay2
python3 -B tools/airplay2/build.py --output /tmp/airplay-debs
```

构建器复用仓库的 HTTPS 下载器。在解包前校验两个固定版本的 SHA-256，支持用 `--cache DIR` 提供离线源码 `shairport-sync.tar.gz` 和 `nqptp.tar.gz`。包中包含配套的 Shairport Sync 5.9、NQPTP 1.2.9、时钟服务、原始源码与许可证。修改版本时同步更新源码摘要与 Debian changelog，保留构建期 AirPlay 2、Avahi、PulseAudio 和共享内存接口检查。运行库依赖由 dpkg-shlibdeps 生成。

## 安装与升级

只安装自己构建或来源可信的软件包，核对构建时打印的摘要。将包复制到设备，在包所在目录执行以下命令。升级时将文件名换成新版本。先关闭 AirPlay，等待接收进程退出。安装器会拒绝活动播放、仍在运行的配套接收器以及冲突的独立服务。已有第三方安装时先手动停用重复的接收器和时钟服务，避免占用 UDP 319、320。保留旧包用于回退。

```sh
sha256sum thinksmart-airplay2_5.9+1.2.9-2_arm64.deb
sudo apt install ./thinksmart-airplay2_5.9+1.2.9-2_arm64.deb
systemctl is-active thinksmart-airplay2.service
/usr/lib/thinksmart-airplay2/nqptp -V
/usr/lib/thinksmart-airplay2/shairport-sync -V
```

APT 会显示需要安装的依赖及空间。两个版本输出应具有相同的 smi 编号。包安装后，系统服务负责时钟同步并在开机时启动。接收进程仍由现有用户级 thinksmart-airplay 服务启动，使用该用户的 PulseAudio 兼容接口。无需另外启用 shairport-sync.service。时钟没有启动时检查 `journalctl -u thinksmart-airplay2.service` 和端口占用。

应用 OTA 只更新接收逻辑和设置页，不下载、编译或替换 Debian 包，也不修改原投屏组件。只装应用时，未安装组件的设备默认保持投屏。仅音箱已选但组件丢失时，接收器等待组件恢复，避免自动开放镜像。可在设置页关闭仅音箱。回退到不认识该设置的旧版应用前先关闭 AirPlay。

## 回退和卸载

先退出仅音箱模式并关闭 AirPlay。使用 `sudo apt install --allow-downgrades ./旧版本文件名.deb` 回退，或执行 `sudo apt remove thinksmart-airplay2` 卸载。重新开启 AirPlay 后验证 UxPlay 投屏。无需更改系统音频服务。

## 验证

从仓库根目录运行 `PYTHONPATH=device/kiosk:device/system/bin:device/xiaozhi-client python3 -B -m unittest device.tests.test_speaker_only device.tests.test_airplay_single device.tests.test_r93_airplay_switch_claude_20261219`。在目标机分别检查默认投屏、纯音频、播放中禁止切换和退出音箱模式。AirPlay 2 同时广播 _raop._tcp 和 _airplay._tcp，后者 features 的音频位 9 应置位，视频位 0 和镜像位 7 应清零。

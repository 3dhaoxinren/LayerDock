# 层序 · LayerDock 0.4.0

Windows 树脂打印机管理软件：中英文界面、局域网多设备发现、文件与目录自动传输、同型号机器池、摄像头和 GitHub 更新检测。

## 下载和使用

下载 `LayerDock-0.4.0-windows-x64.zip`，解压并运行 `MarsDesk.exe`。需要 Windows 10/11 x64 与 Edge WebView2 Runtime。现有用户等传输完成后关闭软件，再将 EXE 放回原位置；旧配置和自动任务保留。

- “软件设置”切换 English / 简体中文，并检查本仓库 GitHub 正式版更新。
- 启动后自动扫描局域网；可保存多台设备并逐台切换。
- 目录可以绑定单台设备或同型号机器池，显示速度与进度，不自动开始打印。
- 保留二次元 LayerDock Logo 和厂商机型缩略图，包含双语手册与第三方来源说明。

机型范围：Mars 4 Ultra（SDCP V1）；Saturn 4 Ultra 16K、Mars 5 Ultra（SDCP V3，已验证状态/文件/预览/摄像头）；其他 V1/V3 为兼容候选。CHITU 旧 UDP 和 EPAX X10 / DX10 PRO 的 SMB 为手动发送适配，仍待实机验证。完整范围见 README；图片存在不表示全部功能已验证。FDM 不支持。

验证：291 项单元/集成测试；中英文四个页面、设置持久化、更新状态、浅/深色与 1440/960/360 布局、中文文件名和 HTML 转义、文件大小刷新、摄像头生命周期。未执行实机打印或修改固件。

## English

Download `LayerDock-0.4.0-windows-x64.zip`, extract it and run `MarsDesk.exe`.
Requires Windows 10/11 x64 and Edge WebView2 Runtime. Finish transfers and close
the previous version before replacing the EXE at its original location.

- Switch Chinese/English and check GitHub stable releases in App settings.
- Discover and save multiple LAN printers, manage slices and transfer files with speed/progress.
- Bind slicer output folders to a printer or same-model pool. Uploads never start printing automatically.
- Includes the LayerDock mascot, manufacturer model thumbnails, bilingual manuals and provenance notices.

Verified hardware scope: Mars 4 Ultra V1 connection/upload and maintenance files;
Saturn 4 Ultra 16K and Mars 5 Ultra V3 discovery/status/files/sizes/GOO preview/camera.
V3 writes and print controls still need corresponding hardware acceptance.
Other V1/V3 models are candidates; legacy CHITU UDP and EPAX X10 / DX10 PRO SMB
adapters are manual-upload-only and await hardware acceptance. FDM is unsupported.

291 automated tests passed, plus offline bilingual UI, layout, file-size refresh
and camera lifecycle checks. No physical prints or firmware changes were performed.
Updates are checked only: no automatic download, execution or installation.

SHA-256 values are supplied in `SHA256SUMS.txt`. Source code is MIT; third-party
model imagery and dependencies retain their own terms.

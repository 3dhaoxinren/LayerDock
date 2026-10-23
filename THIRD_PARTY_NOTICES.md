# Third-party notices / 第三方说明

## Printer model images / 机型图片

The project maintainer identifies the model photographs as materials supplied
by the respective printer manufacturers, including ELEGOO and the other brands
recorded in `src/marsdesk/web/printers/manifest.json`. They were collected from
the locally installed ChituManager model catalog. ChituManager is the collection
source, not a claim that it owns every manufacturer's artwork.

机型图片来源为 ELEGOO 等对应打印机厂商提供的素材，由本机 ChituManager
机型图册整理。逐项厂商、原始文件名和 SHA-256 记录于 manifest.json。
软件维护者要求随项目保留这些图片及来源记录。

These photographs and the associated brand/model marks remain the property of
their respective owners. They are **not relicensed under LayerDock's MIT license**.
Their presence does not imply endorsement, certification, or tested protocol
compatibility. Contact the repository maintainer through GitHub Issues for
attribution corrections or removal requests. Model names are used to identify
devices interoperating with the application.

## Runtime components / 运行组件

LayerDock uses Python, pywebview, pythonnet/CLR Loader, websocket-client, PyAV,
Pillow, their transitive dependencies, and the separately installed Microsoft
Edge WebView2 Runtime. Those projects retain their respective licenses.
The Windows executable is built with PyInstaller, whose bootloader has a
distribution exception. PyAV wheels include FFmpeg components under their
applicable upstream terms. The release archive includes installed package
license notices in `third-party-licenses/` and an inventory in
`third-party-licenses/INDEX.json`; it does not claim MIT ownership of these libraries.

For reproducible source builds, install the versions listed in pyproject.toml
and requirements-dev.txt. WebView2 is obtained from Microsoft and is not
redistributed as part of LayerDock.

The Windows PyAV 16.0.1 wheel used for this release reports FFmpeg 8.0 with
LGPL version 3 or later. The applicable LGPL/GPL texts are in `docs/licenses/`.
Upstream FFmpeg source is available at https://ffmpeg.org/releases/ffmpeg-8.0.tar.xz;
PyAV wheel build recipes are maintained at https://github.com/PyAV-Org/pyav-ffmpeg.
These notices supplement, rather than replace, each dependency's license files.

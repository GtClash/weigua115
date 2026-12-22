# 出处与第三方声明 / Attribution

本仓库自研代码（inc115.py、play115-proxy.py、validate115.py、
inventory115.py、backup-jellyfin.sh、文档）以 MIT 许可证发布，
见 LICENSE。play115-proxy.py 内嵌的第三方代码同为 MIT（见下
p115rsacipher 条目），其原版权声明保留在文件头。

以下第三方项目是本方案的组成部分、依赖或灵感来源，各自遵循其
自身许可证。除特别注明外，本仓库不包含它们的源代码，
仅调用、集成或借鉴其思路：

- **TgtoDrive**（walkingddd，MIT）— 早期全量刮削/STRM 思路来源
  （灵感借鉴，未复制其代码）：
  https://github.com/walkingddd/TgtoDrive
- **Jellyfin-FastSTRM**（mmyysnd，MIT）— STRM 预探测插件，
  消除起播 ffprobe 延迟（实测版本 3.2.1.0；仅安装使用其插件，
  不包含插件源码）：https://github.com/mmyysnd/Jellyfin-FastSTRM
- **Jellyfin**（GPL-2.0）— 媒体服务器（仅集成调用，不包含其
  源代码；版权归 Jellyfin 贡献者所有）：
  https://github.com/jellyfin/jellyfin
- **py115**（deadblue，MIT）— 115 上传协议实现，inc115 回传
  上传的运行时依赖（使用者自行安装到 vendor 目录，
  本仓库不包含其代码）：https://github.com/deadblue/py115
- **p115rsacipher**（ChenyangGao，MIT）— play115-proxy.py
  内嵌了其 115 RSA 加解密实现（实际复制的代码，MIT 授权，
  原作者与出处声明保留在 play115-proxy.py 文件头）：
  PyPI https://pypi.org/project/p115rsacipher/ ；
  上游源码（p115client 仓库的 p115rsacipher 模块）：
  https://github.com/ChenyangGao/p115client/tree/main/modules/p115rsacipher
- **TMDB**（The Movie Database）— 元数据来源。本产品使用
  TMDB API，但未经 TMDB 背书或认证（This product uses the
  TMDB API but is not endorsed or certified by TMDB）。
  按 TMDB 归属要求：使用其 API 的应用应在 About/Credits 等
  显著位置放置 TMDB 官方 logo（使用官方批准版本，不得改色
  或改比例、不得比应用自身标识更显著）与上述非背书声明；
  本项目无图形界面，声明置于 README 与本文件，衍生出界面的
  版本请自行补上官方 logo。非商业使用免费 API 须署名，
  商业使用须另行联系 TMDB 授权。https://www.themoviedb.org
- **115 网盘** — 文件存储与直链来源。本项目不是 115 官方产品，
  与 115 无隶属关系，不代表 115 官方认可或提供技术支持；
  115 接口行为与服务策略变化可能影响兼容性。使用者须遵守
  115 服务条款，仅管理本人拥有或获授权的文件。

inc115 的增量检测（未刮收件箱 count 轮询）、分类规则、元数据
回传事务逻辑为本项目自研。

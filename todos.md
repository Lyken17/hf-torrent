# HF-Torrent 待办清单

## P0 安装、数据安全与缓存保护

### 安装和依赖兼容性

- [x] 修复 [setup.py](setup.py) 中的动态版本号。当前的下划线时间戳格式会导致新版 setuptools 抛出 `InvalidVersion`。
- [x] 统一 [requirements.txt](requirements.txt) 和 [setup.py](setup.py) 中的 `aria2p[tui]` 依赖，分别补齐下载端和制种端的直接依赖。
- [x] 移除 [utils.py](hf_torrent/utils.py) 中未使用的 `_chmod_and_replace` 私有接口导入，检查制种端的私有接口兼容性。
- [x] 在干净环境中分别验证源码和 wheel 安装，确认 `hf-torrent --help` 和 `--get-torrent` 均可运行。

### 远程元数据与本地文件安全

- [x] 在 [download.py](hf_torrent/download.py) 中校验仓库名、清单路径和 UUID，确保下载、删除和创建软链接的操作都限定在目标目录内。
- [x] 保护已有用户文件，仅自动替换由本工具管理的软链接。
- [x] 验证清单签名及其对应的种子摘要，并使用可信来源提供的文件摘要核对模型内容。
- [x] 修改 [README](README.md) 中的 aria2c 启动示例，默认仅监听本机，并让客户端支持配置 RPC 密钥。

### 批量制种误删缓存

- [x] 移除 [批量制种脚本](generate_popular_torrents.py) 默认传入的 `delete_existing=True`。[main_hub.py](main_hub.py) 当前会删除整个仓库缓存，包括其他版本。
- [x] 将可清理的临时下载与用户缓存隔离，验证批量制种后已有模型版本仍可用。

## P1 分发效率与下载体验

### 不同种子分散做种节点

- [x] 统一 CLI 和普通 BT 客户端的默认种子策略。当前 `_all.torrent`、`_all_raw_hash.torrent` 和单文件种子形成不同的节点集合，需验证两类客户端能否互传相同数据。

### 重复制种成本

- [x] 减少 [main_hub.py](main_hub.py) 两次整仓制种和一次逐文件制种对相同权重的重复读取。在分块边界一致时复用计算结果。
- [x] 支持增量制种，跳过未变化的文件，并评估流式制种以降低本地磁盘占用。

### 版本更新与缓存失效

- [x] 为 [download_fn](hf_torrent/utils.py) 增加缓存更新机制，远端版本变化时刷新清单，避免一直复用旧文件。
- [x] 将下载内容写入临时文件，校验成功后再原子替换，确保中断重试时不会把残缺文件当成有效缓存。

### 选择性下载

- [x] 支持 `--include` 和 `--exclude`，只提交匹配的下载任务并为所选文件创建软链接，避免同时下载多种框架或量化版本的权重。
- [x] 支持 `--revision`，让清单、种子和 WebSeed 指向同一个指定版本。

## P2 测试、运维与文档

- [x] 添加自动化测试和 CI，覆盖安装、制种、下载、缓存更新和软链接恢复。
- [x] 为元数据请求和下载任务增加超时、有限重试及明确的失败提示。
- [x] 限制 [download.py](hf_torrent/download.py) 的清理范围，保留同一 aria2 实例中其他程序的失败任务。
- [x] 展示下载速度、节点数以及 HTTP 和 P2P 各自贡献的流量。
- [x] 将种子仓库、WebSeed 和 RPC 服务地址改为可配置项。
- [x] 支持后台做种的启动、停止、状态查询和上传限速。
- [x] 更新 [README](README.md) 中过时的脚本路径和命令，逐条验证安装、下载和做种示例。

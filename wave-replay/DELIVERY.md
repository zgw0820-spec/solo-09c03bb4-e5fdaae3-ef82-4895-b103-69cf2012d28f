# 交付说明 · BGZF 录波归档按未压缩字节单段回放

日期：2026-12-09　项目：`/workspace/wave-replay`

本文件按任务要求写明**实现内容、实测结果、余项**。配套使用说明见
[`README.md`](./README.md)，机器可读证据在 `traces/`。

---

## 一、任务要求逐条对照

| # | 题目要求 | 实现位置 | 核对证据 |
| --- | --- | --- | --- |
| 1 | 值班员在回放页选择**挂载目录**里的 BGZF 归档 | `web/index.html` 归档下拉；`app/catalog.py` 扫描 `WAVE_MOUNT_DIR`（默认 `mount/`，Compose 挂 `/data/archives:ro`）；`GET /archives` | e2e「目录与静态页」；`traces/live-trial-1.out` 第 1 节 |
| 2 | 按**故障记录上的起止字节**取段 | 页面「起/止」闭区间输入 + 一键样例；`GET /bgzf/wave`（别名 `/wave`）支持 `Range: bytes=start-end` 与 `start/end` 查询参数 | 104 项 e2e 全部走 Range 头；`traces/bgzf-e2e.out` |
| 3 | 归档附带 **`.gzi` 索引** | `app/bgzf.py::parse_gzi_bytes/load_gzi`；支持 `x.bgz.gzi`、`x.gzi` 命名；四套样例均带索引 | 单元「.gzi 格式与归一化」13 项 |
| 4 | 值班员填写**登记的原档长度** | `orig_size` 必填参数/表单（侧车 `registered_size` 预填、可改）；末块链与登记长度交叉核验 | 页面流程；e2e 场景 6 `ORIG_SIZE_MISMATCH` |
| 5 | 单段 HTTP Range **按未压缩字节计偏移** | `parse_single_range_header`/`resolve_uncompressed_range` 一律以 `orig_size`（未压缩总长）为界；`Content-Range: bytes s-e/orig_size` | e2e 每条 206 断言 Content-Range；越界 416 |
| 6 | 索引**截断或错序时报错** | 长度必须恰为 `8+16N`（双端序判端）；条目严格单调；首条合法性；越界检查；失败 `422 INDEX_INVALID` | 单元 5 项索引损坏用例；e2e 场景 7 临时服务实测截断/错序/缺失 |
| 7 | **只读取区间涉及的压缩块** | `plan_range` 用索引把未压缩区间映射为连续块 `[a,b]`；核验与发送都只 `pread` 这些块 | 每用例断言块数；如 `[100000,200000]` 仅 4 块、压缩 131216 B |
| 8 | 全部通过**块边界、解压长度、CRC** 核验才返回 206 | `decode_block` 核验魔数/CM/FEXTRA/BC/BSIZE 边界 → raw-deflate → `len==ISIZE` → `crc32==尾 CRC`；`verify_plan` 再做块链/索引/EOF/登记长度对齐；**核验在构造 StreamingResponse 之前完成** | 65 单元 + 104 e2e；坏 CRC/载荷/截断/链不一致/垃圾尾均有负向用例 |
| 9 | 坏块/截断时报出**该块在原档中的起点**，**整段不给录波字节** | `BlockIntegrityError.block_offset = 索引 uoff`（未压缩坐标），另带 `block_compressed_offset`、`block_index`、`stage`、`reason`；处理器返回 `422` JSON，无响应体字节 | 中间坏块报 `block_offset=1048576`；尾截断报 `1015808`；e2e 断言 JSON 且无 `X-Compressed-Bytes` 头；`traces/live-trial-2.out` 第 4–8 节 |
| 10 | 同档内避开坏块的区间照常回放 | 映射只含区间块，坏块之外不读不验 | `middle-bad` 前 `[0,1048575]`、后 `[1081344,2097151]` 均 206 且逐字节正确；三路并发同样通过 |
| 11 | 支持 **32 MiB 跨块取段** | `normal-cross.bgz` 恰为 32 MiB = 1024×32 KiB 块；流式按块发送 | e2e 整段 206、33,554,432 字节、SHA-256 `132ebb13…d2d750` 与侧车一致；本机 0.2–0.5 s |
| 12 | 单次取段**额外内存 ≤ 8 MiB** | 不缓存整段；核验阶段只留块元数据，发送阶段逐块解码切片；单块缓冲 ≤~64 KiB，单块解压兜底 1 MiB | tracemalloc 全流程峰值 **0.40 MiB**（单元 `test_memory_bound_on_32m`）；服务进程 RSS 大段前后增量 0–8 KB（e2e 场景 4） |
| 13 | 网页显示**本次读取的压缩字节数** | 206 头 `X-Compressed-Bytes`（=涉及块 `BSIZE+1` 之和）、`X-Block-Count`；页面 KPI 卡 + 登记表列 | 页面 JS 读取并渲染；e2e 断言与 `/bgzf/check` 完全一致 |
| 14 | Compose 启动后网页可试取**正常跨块、中间坏块、尾块截断**样例 | `docker-compose.yml` + `Dockerfile` + 已生成 `mount/` 三套必取样例（另加 1 套索引变体）；页面为每个侧车区间生成一键试取按钮 | 本环境无 docker，未实跑 compose；用**同一 uvicorn 启动命令**完成 104 项 e2e 与 8000 端口人工试取（见第三节、第五节余项 1） |
| 15 | 交付前核对改动、试取区间并写明实现/实测/余项 | 本文件 + `README.md` + `traces/` 证据 | 最终 `bash scripts/run_tests.sh all` 退出码 0，169 项检查全过 |

---

## 二、实现内容

### 新增核心代码

- **`app/bgzf.py`（BGZF/GZI 引擎，约 600 行）**
  - `.gzi` 解析：以「文件长度 == 8 + 16×N」在小端/大端间权威判端；严格校验截断、
    条目数不符、压缩/未压缩偏移错序重复、偏移越界；归一化两种真实约定：
    全量式（首条 `(0,0)`，本项目生成器）与 htslib/`bgzip -i` 边界式
    （省略隐式 `(0,0)`，解析时补回）。
  - 区间映射：未压缩半开区间 `[start,end)` 经 `bisect` 映射到连续物理块
    `[a,b]`；校验区间与登记长度。
  - 块核验：18 字节 BGZF 头（魔数 `1f8b`、CM=8、FEXTRA、遍历 extra 找 `BC`、
    `BSIZE+1` 为块长且 ≤65536）；`pread` 读满整块；raw-deflate（`wbits=-15`）
    解压；校验解压长度 == 尾 `ISIZE`、`crc32` == 尾 CRC；块链与索引下一条目
    的压缩/未压缩偏移互相印证；末数据块对齐文件尾或标准 28 字节 EOF 标记，
    未压缩侧对齐值班登记长度。
  - 两阶段取段：`verify_plan` 全验后只保留元数据（立即释放解压缓冲）；
    `read_block_slice` 在响应阶段第二遍只读涉及块、解压并切出请求子区间。
  - 错误模型：`IndexMissing/IndexInvalid(422)`、`BlockIntegrityError(422)`
    （带 `block_offset` 原档起点等坐标）、`OrigSizeMismatch(400)`、
    `RangeRequestError(400/416)`。
- **`app/bgzf_build.py`**：BGZF 块/归档/GZI 确定性构造器与损坏注入
  （CRC 篡改、载荷翻转、尾截断、索引变体），供样例生成与测试使用。
- **`app/catalog.py`**：挂载目录扫描（`.bgz/.bgzf`）、双命名 `.gzi`/侧车
  发现、索引状态与推荐区间汇总；`archive` 只接受目录内纯文件名，拒绝
  分隔符/`..`/隐藏文件并做 `resolve().is_relative_to(root)` 校验。
- **`app/server.py`（重写为 BGZF 服务）**：FastAPI 路由
  `/healthz`、`/archives`、`/archives/{name}`、`/segments`、`/state`、
  `/bgzf/check`（只预检）、`/bgzf/wave` 与别名 `/wave`（取段）；
  阻塞引擎经 `run_in_executor` 执行；每请求独立 fd 并在错误路径/流结束
  时关闭；最近 100 条取段登记；静态页挂在 `/`。
- **`web/index.html`（重写，单文件无外部依赖，JS 通过 `node --check`）**：
  归档下拉与索引状态、登记原档长度输入（侧车预填）、故障起止输入、
  侧车区间一键试取（点击即发 Range 请求）、预检块清单、206/错误结果面板、
  压缩字节与收到字节 KPI、流式进度条、整档 SHA-256 浏览器复核、
  坏块原档起点高亮面板、1.5 s 轮询的取段登记表、样例说明。
- **`scripts/make_bgzf_samples.py`**：确定性生成 `mount/` 四套样例 +
  侧车 JSON + 目录 README。
- **`scripts/run_server.sh`（重写）**、**`scripts/run_tests.sh`（新增）**。
- **`tests/test_bgzf_unit.py`（65 项）** 与 **`tests/e2e_bgzf.py`（104 项）**。
- **`Dockerfile` / `docker-compose.yml` / `.dockerignore`（重写）**：
  `python:3.11-slim` + 固定依赖；`COPY mount /data/archives` 与 `/app/mount`；
  Compose 把 `./mount` 只读挂到 `/data/archives`，带 healthcheck。
- **`README.md`（重写）** 与本文件。

### 附带样例（`mount/`，共约 37 MiB）

| 文件 | 构造 | 关键坐标 |
| --- | --- | --- |
| `normal-cross.bgz(.gzi/.json)` | 32 MiB，1024 块×32 KiB fmix32 内容，含 EOF 标记，全量式小端 GZI（1024 条） | 整段 `[0,33554431]`；压缩足迹 33,591,296 B |
| `middle-bad.bgz(.gzi/.json)` | 2 MiB，64 块；第 32 块 CRC 尾改成 `0xDEADBEEF`（边界/长度/解压均合法，精确触发 CRC） | 坏块 `block#32`：原档起点 **1,048,576**，归档内起点 1,049,728 |
| `tail-truncated.bgz(.gzi/.json)` | 1 MiB，32 块；完整归档（含 EOF）尾部截 64 B；GZI 保持完整 | 尾块 `block#31`：原档起点 **1,015,808**，归档内起点 1,016,924 |
| `canonical-bgzip-style.bgz(.gzi/.json)` | 1 MiB，32 块；GZI 用 htslib/`bgzip -i` 边界式（31 条，无显式 `(0,0)`） | 验证索引变体归一化与 EOF 对齐 |

---

## 三、实测结果（均为本机真实执行）

环境：Linux 7.0，Python 3.11.2，项目内 `.venv`（uv 创建）安装
`fastapi==0.165.2`、`uvicorn==0.56.0`、`httpx==0.29.0`；另装 `pysam==0.24.1`
（自带 htslib）与下载 Debian 官方 `bgzip` 1.16 仅用于互操作核对。
**环境中没有 docker / docker compose 可执行文件，也无 root/sudo。**

### 1. 自动化测试（交付前最终一次 `bash scripts/run_tests.sh all`，退出码 0）

- 单元：**65/65 通过，0 失败** → `traces/bgzf-unit.out`、`tests/test_bgzf_unit.py`。
  覆盖双端序/双约定 GZI、截断/错序/短文件、区间映射与边界、7 组区间逐字节
  往返、CRC 坏块、载荷翻转、尾截断、索引链篡改、登记长度不符、尾部垃圾、
  EOF 标记、32 MiB 内存峰值、目录扫描与 5 种穿越文件名。
- 端到端：**104/104 通过** → `traces/bgzf-e2e.out`、`tests/e2e_bgzf.py`
  （脚本自管 uvicorn 子进程于 127.0.0.1:8011；另起 8012 临时挂载服务验证
  坏索引；支持 `--base-url` 对接 compose 服务）。覆盖：
  - `/archives` 4 样例、首页/静态资源；
  - 四个归档侧车全部 **13 个推荐区间**逐一按 Range 头试取，206 用例校验
    状态/长度/Content-Range/压缩头/与 `/bgzf/check` 一致/逐字节或 SHA-256；
    4 个坏区间断言 422 `BLOCK_INVALID` 与期望 `block_offset`；
  - query 形式、三路并发（前安全/后安全/跨坏块）；
  - 32 MiB 整段：206、长度 33,554,432、SHA-256
    `132ebb132ae58f7d7fe09846b733d81b1e30c7e5842ae62ace7768e532d2d750`
    与侧车一致，耗时约 0.3 s；`X-Compressed-Bytes: 33591296`；
    服务进程 `VmRSS` 前后 49708→49708 KB（另一次运行增量 8 KB）；
  - 11 类错误请求（多段/后缀/开放 Range/非 bytes/两类越界/缺 orig_size/
    非法 orig_size/归档不存在/路径穿越/缺区间）状态码全部正确；
  - 登记长度错误 → 400 `ORIG_SIZE_MISMATCH`；
  - 临时挂载的截断索引 → 422 `INDEX_INVALID`、错序 → 422 `INDEX_INVALID`、
    缺索引 → 422 `INDEX_MISSING`，同目录好归档仍 206。
- 最终合并输出 `traces/final-check.out` 中 `[PASS]` 行合计 **169 = 65 + 104**。

### 2. 8000 端口实跑人工试取（与 Compose 同端口、同 CMD 形态）

用 `.venv/bin/python -m uvicorn app.server:app --host 127.0.0.1 --port 8000`
启动（PID 751，验后已停止），按网页同样的请求逐一试取，转录：
`traces/live-trial-1.out`、`traces/live-trial-2.out`。摘录：

- 首页 `GET / → 200`（22,888 B，标题「录波回放 · BGZF 归档按字节取段」）。
- 正常跨块 `Range: bytes=100000-200000`：`206`，
  `Content-Range: bytes 100000-200000/33554432`，`X-Block-Count: 4`，
  `X-Compressed-Bytes: 131216`，正文与 fmix 规则逐字节一致（6.9 ms）。
- 32 MiB 整段：`206`，`X-Compressed-Bytes: 33591296`，SHA-256 与侧车相同
  （0.23 s）。
- 中间坏块（两个区间）均返回：
  `422 {"error":"BLOCK_INVALID","block_index":32,"block_offset":1048576,
  "block_compressed_offset":1049728,"stage":"crc", …}`，`Content-Type: application/json`。
- 同档避开坏块：前 1 MiB `206` 逐字节正确（压缩 1,049,728 B/32 块）；
  后 1,015,808 B `206` 逐字节正确（31 块）。
- 尾截断：`422`，`block_index=31, block_offset=1015808,
  block_compressed_offset=1016924, stage=boundary`
  （「块声明总长 32804…仅剩 32768…」）；前 524,288 B `206` 逐字节正确。
- 边界式索引样例首块 `206`，`X-Index-Convention: boundary`，字节正确。
- `/segments` 登记 9 条请求，状态与坏块坐标全部正确。

### 3. 内存上限实测

- 引擎级（`tracemalloc`，覆盖 32 MiB 全段的核验 + 第二遍流式切片、
  不累积正文）：Python 分配峰值 **422,226 B ≈ 0.40 MiB < 8 MiB**
  （单元测试断言）。
- 服务级：32 MiB 请求前后 `/proc/<pid>/status VmRSS` 增量 0–8 KB
  （e2e 两次运行分别为 8 KB、0 KB；基线 RSS 约 49 MB 为 Python/FastAPI
  运行时，不属于「单次取段额外内存」）。

### 4. 与真实 BGZF/GZI 工具互操作（证据 `traces/crosscheck-htslib.out`）

- pysam 自带 htslib 可完整解码 `normal-cross.bgz`（33,554,432 B，
  SHA 前缀 `132ebb132ae58f7d`，与我方侧车一致）；对 `middle-bad` 独立报
  `CRC32 checksum mismatch`，对 `tail-truncated` 独立报
  `Failed to read BGZF block data at offset 1016924 … returned 32722`
  （与我方 `block_compressed_offset=1016924` 完全一致）。
- htslib `bgzf_index_load` 对我方三个 `.gzi` 均返回 `rc=0`。
- 用 Debian 官方 `bgzip` 1.16 对 300,000 B 确定性数据 `bgzip -i` 生成
  标准边界式 `.gzi`（4 条原始条目），本引擎归一化为 5 块后，对
  `[0,15]`、`[1000,5000]`、`[65280,65380]`、`[70000,130559]`、
  `[261120,299999]` 五个区间解码结果与原始文件**逐字节一致**。

### 5. 静态核对

- 全部 Python 文件 `py_compile` 通过；页面内联 JS 抽出后 `node --check`
  通过（Node v22）；`docker-compose.yml` 经 YAML 解析通过（服务 `wave`、
  挂载 `./mount:/data/archives:ro`）；两个 shell 脚本 `bash -n` 通过；
  页面引用的 33 个 DOM id 全部存在；前端调用的 7 个后端路由全部注册。

---

## 四、交付改动核对

- 工作区即 `/workspace/wave-replay`（git 基线提交 `67e9934` 的平台归档；
  当前 git 索引中旧文件呈 staged-deleted、目录为未跟踪状态，属环境快照
  形态）。本次**未执行 git commit**（按约定等明确要求）。
- 新增：`app/bgzf.py`、`app/bgzf_build.py`、`app/catalog.py`、
  `scripts/make_bgzf_samples.py`、`scripts/run_tests.sh`、
  `tests/test_bgzf_unit.py`、`tests/e2e_bgzf.py`、`mount/`（12 个样例文件
  + README）、`README.md` 重写、`DELIVERY.md`、`traces/bgzf-*.out`、
  `traces/live-trial-*.out`、`traces/crosscheck-htslib.out`、
  `traces/final-check.out` 等证据。
- 重写：`app/server.py`（BGZF 路由，保留 `/wave` 旧路径别名）、
  `web/index.html`、`Dockerfile`、`docker-compose.yml`、`.dockerignore`、
  `scripts/run_server.sh`。
- 保留未删：上一版「共享句柄 lseek/pread 串段」演示的 `app/control.py`、
  `app/store.py`、`app/sample.py`、`scripts/make_sample.py`、
  `tests/test_unit.py`、`tests/e2e_check.py` 与 `data/sample.bin`、
  `traces/` 旧证据。新服务入口不再依赖它们；旧测试针对旧接口，已被新
  两套测试取代。`app/sample.py` 的 fmix32 规则仍被新样例生成与测试复用。
- `.venv/`（含交叉验证临时装入的 pysam）、`__pycache__/`、`traces/`
  运行产物均在 `.gitignore`/`.dockerignore` 排除范围内，不进镜像上下文。

---

## 五、余项与限制

1. **未在本环境实跑 Docker Compose**：容器内没有 `docker` CLI/daemon，
   也没有 sudo/root，无法 `docker compose up --build`。已做的等价验证：
   ① Dockerfile 的启动命令就是 e2e 自管子进程与 8000 端口人工试取所用的
   同一条 `uvicorn app.server:app --workers 1`（仅 host/端口/环境变量
   不同）；② 依赖固定版本已在同版本 Python 3.11 虚拟环境实装并跑通；
   ③ compose YAML、Dockerfile 指令、`.dockerignore` 做了静态/语法核对。
   建议在有 Docker 的机器上执行
   `docker compose up --build` 后打开 `http://localhost:8000/`，
   依次点击页面中 normal-cross / middle-bad / tail-truncated 的样例按钮；
   或对已起服务运行 `BASE_URL=http://localhost:8000 bash scripts/run_tests.sh e2e`
   复现 104 项。
2. **样例为确定性合成录波**（fmix32 高熵字节），不是真实故障录波；
   接入真实归档时，把 `.bgz/.bgzf` 与同名 `.gzi`（`bgzip -i` 或
   `bgzip -r` 产物均可，全量/边界两种索引约定、小/大端均支持）放入挂载
   目录，在页面填写值班登记的原档长度即可。引擎按通用 BGZF 解析
   （遍历 extra 子字段、不假设固定块大小；样例用 32 KiB 块，bgzip 的
   65280 块也经互操作验证）。单块解压设了 1 MiB 兜底上限，远超标准
   64 KiB 块；若未来出现超大非标准块需调整该常量。
3. **定位为本地值班工具**：无鉴权、TLS、多用户与审计；Compose 默认把
   8000 端口映射到宿主机，跨主机部署前应加反向代理与访问控制。
4. **两遍读取的取舍**：为满足「全部核验通过才 206」且内存 ≤8 MiB，
   核验遍与发送遍各读一次涉及块（32 MiB 段总耗时仍仅 0.2–0.5 s，
   且第二遍多命中页缓存）。未做磁盘 spool 或压缩块缓存——缓存整段压缩
   字节（高熵时约 32 MiB）会突破内存预算。
5. **网页客户端校验**：仅在整档取段时用 `crypto.subtle` 复核 SHA-256
   （`localhost` 为安全上下文；非安全上下文自动跳过并以服务端 CRC 为准）；
   部分区间不在浏览器做逐字节 fmix 校验，避免 32 MiB 级 BigInt 计算卡顿；
   区间字节正确性由服务端逐块 CRC 与 Python e2e 逐字节/SHA 断言保证。
6. 未做 git 提交/推送（用户未要求）；如需，可按仓库约定在分支上提交，
   提交信息可附本报告与 `traces/` 证据。

---

## 六、一键复现实验

```bash
cd /workspace/wave-replay

# 方式 A：容器（题目要求；需本机有 Docker）
docker compose up --build
# 打开 http://localhost:8000/ ，点击四个样例的试取按钮

# 方式 B：本机虚拟环境（本交付环境即如此验证）
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
python scripts/make_bgzf_samples.py          # 可选：重新生成 mount/
bash scripts/run_tests.sh all                # 65 单元 + 104 端到端
bash scripts/run_server.sh start             # http://127.0.0.1:8000

# 对已运行的服务跑端到端：
BASE_URL=http://127.0.0.1:8000 bash scripts/run_tests.sh e2e

# 手工试取三个必取样例（与网页等价）：
curl -s -H 'Range: bytes=0-33554431' \
  'http://127.0.0.1:8000/bgzf/wave?archive=normal-cross.bgz&orig_size=33554432' \
  -D - -o /tmp/normal.bin | grep -iE 'HTTP|content-range|x-compressed'
curl -s -H 'Range: bytes=1048576-1081343' \
  'http://127.0.0.1:8000/bgzf/wave?archive=middle-bad.bgz&orig_size=2097152'
curl -s -H 'Range: bytes=1015808-1048575' \
  'http://127.0.0.1:8000/bgzf/wave?archive=tail-truncated.bgz&orig_size=1048576'
```

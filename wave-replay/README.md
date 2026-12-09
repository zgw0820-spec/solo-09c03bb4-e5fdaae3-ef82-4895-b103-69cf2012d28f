# wave-replay · BGZF 录波归档按未压缩字节单段回放

值班员在回放页选择**挂载目录**里的 BGZF 录波归档（`.bgz` / `.bgzf`），
填写归档附带 `.gzi` 索引对应的**登记原档长度**（解压后未压缩总字节），
按故障记录上的起止字节取段。所有 HTTP Range 偏移都按**未压缩字节**计。

服务端只读取区间涉及的压缩块，逐块通过 **块边界 → DEFLATE 解压长度/ISIZE
→ CRC32** 核验并与 `.gzi` 链、登记长度对齐后才返回 `206`；任一坏块或截断
返回 `422`，JSON 中给出**该块在原档（未压缩坐标）中的起点**，整段不返回
任何录波字节；同一归档内避开坏块的区间照常回放。取段按块流水、不缓存整段，
32 MiB 跨块段的单请求 Python 分配峰值实测 **0.40 MiB**（上限 8 MiB）。

## 快速开始

### Docker Compose（题目要求路径）

```bash
cd wave-replay
docker compose up --build
# 浏览器打开 http://localhost:8000/
```

- 宿主机 `./mount/` 以只读方式挂载到容器 `/data/archives`；
  目录内已附带四套样例（见下），也可以把真实归档 + 同名 `.gzi` 放进去。
- 容器内服务命令与本地一致：`uvicorn app.server:app --host 0.0.0.0 --port 8000 --workers 1`，
  带 `/healthz` 健康检查。

> 本交付环境没有 docker 守护进程/CLI，未实跑 compose；已用**同一条 uvicorn
> 命令**在本机完整验证（`tests/e2e_bgzf.py` 自管子进程，104/104 通过），
> compose YAML 与 Dockerfile 步骤做了静态校验。详见 `DELIVERY.md`。

### 本地直接运行（Python 3.11）

```bash
cd wave-replay
python3 -m venv .venv          # 或用 uv: uv venv .venv --python /usr/bin/python3
.venv/bin/pip install -r requirements-dev.txt
bash scripts/run_server.sh start          # http://127.0.0.1:8000，日志 traces/bgzf-server.out
# 重新生成挂载样例（可选；仓库已附带生成好的 mount/）
.venv/bin/python scripts/make_bgzf_samples.py
```

### 测试与核对

```bash
bash scripts/run_tests.sh unit    # 65 项引擎/索引/内存/目录单元检查
bash scripts/run_tests.sh e2e     # 自管 uvicorn，104 项端到端检查（含临时坏索引服务）
bash scripts/run_tests.sh all     # 两者都跑
# 或对已运行的 compose 服务：
BASE_URL=http://localhost:8000 bash scripts/run_tests.sh e2e
```

## 挂载目录与附带样例（`mount/`）

内容规则统一为 `byte(offset) = fmix32(offset) & 0xff`（`app/sample.py`），
任意区间可逐字节复核；每个归档有 `<名>.bgz.json` 侧车，记录登记长度、
整档 SHA-256 与网页一键试取区间。

| 归档 | 原档长度 | 块 | 说明 | 网页试取区间与预期 |
| --- | --- | --- | --- | --- |
| `normal-cross.bgz` | 32 MiB (33,554,432) | 1024 × 32 KiB | 全部正常，含标准 EOF 标记 | `[100000,200000]` 206；`[1000000,1300000]` 206；`[0,33554431]` 整段 32 MiB 206，SHA-256 与侧车一致 |
| `middle-bad.bgz` | 2 MiB (2,097,152) | 64 × 32 KiB | 第 32 块 CRC 被改为 `deadbeef` | `[1048576,1081343]` 与 `[1040000,1060000]` → 422，`block_offset=1048576`；`[0,1048575]`、`[1081344,2097151]` → 206 字节正确 |
| `tail-truncated.bgz` | 1 MiB (1,048,576) | 32 × 32 KiB | 尾块截去 64 字节（`.gzi` 完整） | `[1015808,1048575]`、`[1000000,1048575]` → 422 截断，`block_offset=1015808`；`[0,524287]` → 206 |
| `canonical-bgzip-style.bgz` | 1 MiB | 32 × 32 KiB | `.gzi` 为 `bgzip -i` 式**边界索引**（省略显式 `(0,0)`，31 条） | 首块 `[0,4095]`、跨块 `[40000,100000]`、末块 `[1048560,1048575]` 均 206 |

样例由 `scripts/make_bgzf_samples.py` 确定性生成（约 20 s 生成 32 MiB
高熵内容）。另用 Debian 官方 `bgzip` 1.16 与 pysam 自带 htslib 做过双向
互操作核对，证据见 `traces/crosscheck-htslib.out`、`traces/live-trial-*.out`。

## HTTP 接口

所有取段偏移均为**解压后原档字节坐标**。

| 方法/路径 | 说明 |
| --- | --- |
| `GET /` | 回放页（`web/index.html`，单文件无外部依赖） |
| `GET /healthz` | 存活探针，返回 PID |
| `GET /archives` | 列出挂载目录归档：压缩大小、`.gzi` 条目数/端序/约定、侧车登记长度、推荐区间 |
| `GET /archives/{name}` | 归档详情 + 归一化后的全部块边界 |
| `GET /bgzf/wave`（别名 `GET /wave`） | 单段取段；`archive`、`orig_size` 必填；区间用 `Range: bytes=start-end` 头或 `start`/`end` 查询参数（闭区间） |
| `GET /bgzf/check` | 只做索引映射 + 全块核验，返回块清单与压缩字节数，不发录波字节 |
| `GET /segments` | 最近 100 条取段登记（状态、块数、压缩字节、坏块起点） |
| `GET /state` | PID、挂载目录、归档清单、最近取段 |

### 206 响应头

```text
HTTP/1.1 206 Partial Content
Content-Type: application/octet-stream
Accept-Ranges: bytes
Content-Range: bytes 100000-200000/33554432      # 未压缩坐标
Content-Length: 100001
X-Request-Id: f230dabcfb98
X-Block-Count: 4
X-Compressed-Bytes: 131216                       # 本次涉及块的压缩字节总数（网页主 KPI）
X-Index-Convention: full                         # full | boundary
X-Verification: blocks:boundary+length+crc:all-pass
```

网页在收到响应头后即显示「本次读取压缩字节数」，流式接收时显示进度；
整档取段时还会用浏览器 `crypto.subtle` 复核 SHA-256。

### 错误响应（JSON，且不返回任何录波字节）

| 状态 | `error` | 触发 | 关键字段 |
| --- | --- | --- | --- |
| 400 | `BAD_RANGE` / `BAD_ARCHIVE` | 参数缺失/非法、多段或后缀 Range、路径穿越、`orig_size` 非正 | `detail` |
| 404 | `ARCHIVE_NOT_FOUND` | 挂载目录无此归档（只接受纯文件名） | `detail` |
| 416 | `BAD_RANGE` | 起止超出登记原档长度 | `detail` |
| 422 | `INDEX_MISSING` | 归档缺少 `.gzi` | `detail` |
| 422 | `INDEX_INVALID` | `.gzi` 截断（长度与 `8+16N` 不符）、错序/重复、越界、首条非法 | `truncated`,`bad_entry`,… |
| 422 | `BLOCK_INVALID` | 块边界/魔数/BSIZE、DEFLATE、解压长度≠ISIZE、CRC32、尾截断 | **`block_offset`（坏块在原档起点）**、`block_compressed_offset`（归档内起点）、`block_index`、`stage`、`reason` |
| 400 | `ORIG_SIZE_MISMATCH` | 值班登记长度与末块链推导总长度不一致（取到末块时） | `registered_size`,`derived_size` |

坏块错误示例（中间坏块样例）：

```json
{
  "ok": false, "error": "BLOCK_INVALID",
  "detail": "CRC32 核验失败：块尾记录 efbeadde，实际计算 481a79b5",
  "block_index": 32,
  "block_offset": 1048576,
  "block_compressed_offset": 1049728,
  "stage": "crc",
  "reason": "CRC32 核验失败：块尾记录 efbeadde，实际计算 481a79b5"
}
```

## 实现要点

```
app/
  bgzf.py         BGZF/GZI 引擎：索引双端序+双约定解析、区间→块映射、
                  块头/边界/DEFLATE/ISIZE/CRC 核验、块链对齐、有界切片流式
  bgzf_build.py   BGZF 块与 .gzi 构造器（样例/测试用，含损坏注入）
  catalog.py      挂载目录扫描、侧车读取、纯文件名安全解析（防穿越）
  server.py       FastAPI：/archives、/bgzf/wave(/wave 别名)、/bgzf/check、
                  /segments、/state、静态页挂载；核验通过才建 206
  sample.py       确定性录波字节规则 fmix32（样例内容与逐字节校验）
  control.py/store.py  上一版「共享句柄串段」演示的遗留模块，本版服务未使用
web/index.html    值班回放页：归档下拉、登记长度、故障区间、一键样例、
                  压缩字节 KPI、进度/SHA、坏块坐标面板、取段登记表
scripts/
  make_bgzf_samples.py  生成 mount/ 四套样例与侧车
  run_server.sh / run_tests.sh
tests/
  test_bgzf_unit.py     65 项离线单元检查
  e2e_bgzf.py           104 项端到端（自管 uvicorn + 临时坏索引服务，支持 --base-url）
mount/            Compose 只读挂载目录（交付样例）
```

- **两阶段取段**：先 `verify_plan` 只读涉及块并全部核验（不保留解压结果，
  元数据 O(块数)），通过后 `StreamingResponse` 第二遍只读这些块、逐块解压
  切片。因此 206 一定在全部核验成功之后才发出，失败时只有错误 JSON。
- **只读涉及块**：映射出的连续块区间外不发生归档读；报错坐标来自索引与
  实际块头互证。
- **索引兼容**：`.gzi` 同时支持小端（htslib 原生）与大端、全量 `(0,0)`
  条目与 `bgzip -i` 边界式（省略隐式首边界）；以 `文件长度==8+16N` 判端，
  截断/错序严格报错。
- **内存**：单块压缩缓冲 ≤64 KiB 量级（BSIZE u16 上限），单块解压设
  1 MiB 兜底上限；不缓存整段。32 MiB/1024 块全段 tracemalloc 峰值
  0.40 MiB；实测服务进程 RSS 在大段请求前后增量 0–8 KB。
- **并发**：每个取段请求独立 `os.open` 句柄与计划，无共享偏移；e2e 三路
  并发（前安全/后安全/跨坏块）结果互不影响。

## 验证结果（本机 Python 3.11 + FastAPI 0.165.2 + uvicorn 0.56.0）

- `tests/test_bgzf_unit.py`：**65/65 通过**（`traces/bgzf-unit.out`）。
- `tests/e2e_bgzf.py`：**104/104 通过**（`traces/bgzf-e2e.out`），
  含三套必取样例的全部侧车区间、并发、32 MiB SHA-256、RSS 观测、
  11 类错误请求、临时挂载的索引截断/错序/缺失。
- 8000 端口实跑人工试取转录：`traces/live-trial-1.out`、`traces/live-trial-2.out`，
  关键数字与 e2e 一致；32 MiB 段本机约 0.2–0.5 s。
- 互操作：pysam/htslib 可读我方归档并同样检出 CRC/截断；htslib
  `bgzf_index_load` 接受我方三个 `.gzi`；Debian 官方 `bgzip` 1.16 生成的
  边界式 `.gzi` 被本引擎正确映射且五个区间逐字节一致
  （`traces/crosscheck-htslib.out`）。

完整交付说明与余项见 [`DELIVERY.md`](./DELIVERY.md)。

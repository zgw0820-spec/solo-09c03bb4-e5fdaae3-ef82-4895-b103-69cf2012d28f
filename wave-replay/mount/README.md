# 挂载目录：BGZF 录波归档样例

本目录由 `scripts/make_bgzf_samples.py` 生成，Compose 以只读方式挂载到
容器 `/data/archives`。每个归档附带 `.gzi` 索引与 `<归档名>.json` 侧车
（登记原档长度与推荐试取区间）：

- `normal-cross.bgz`：32 MiB 正常跨块归档（1024 个 32KiB 块，全量式 .gzi）。
- `middle-bad.bgz`：2 MiB，第 32 块 CRC 损坏；避开该块的区间正常回放。
- `tail-truncated.bgz`：1 MiB，尾块截断 64 字节；前段区间正常回放。
- `canonical-bgzip-style.bgz`：1 MiB，.gzi 采用 `bgzip -i` 的边界式写法
  （省略隐式 (0,0)），验证与业界标准索引变体兼容。

偏移均为**解压后原档字节坐标**；网页会自动带出侧车中的登记长度与试取区间。

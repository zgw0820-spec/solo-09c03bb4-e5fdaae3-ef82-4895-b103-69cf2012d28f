#!/usr/bin/env python3
"""BGZF 取段服务端到端验证。

默认自己拉起一个 uvicorn 子进程（挂载目录 = 仓库 ``mount/``），逐项试取
侧车中的全部推荐区间，并额外拉起一个临时挂载目录的服务验证索引截断/错序/
缺失的 HTTP 报错。也可用 ``--base-url http://127.0.0.1:8000`` 指向
``docker compose up`` 已启动的服务（此时不拉起子进程、不跑临时索引服务）。

覆盖题目要求：
- 正常跨块（含 32MiB 整段，sha256 复核 + 服务端 RSS 增量观测）；
- 中间坏块 → 422 且报块在原档起点 1048576，整段无字节；
- 尾块截断 → 422 且报尾块原档起点 1015808；
- 同档避开坏块的区间 206 且逐字节正确（含并发）；
- .gzi 截断/错序/缺失 → 422；
- Range 头按未压缩字节计偏移；多段/后缀/越界/参数错误；
- 网页与静态资源可访问；X-Compressed-Bytes 与预检一致。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.sample import expected_bytes  # noqa: E402
from app.bgzf_build import build_archive, write_gzi  # noqa: E402

MOUNT = ROOT / "mount"
PORT = int(os.environ.get("WAVE_E2E_PORT", "8011"))
TEMP_PORT = PORT + 1

results: list[tuple[str, bool, str]] = []


def check(name: str, ok: bool, detail: str = "") -> bool:
    results.append((name, ok, detail))
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail else ""))
    return ok


def wait_health(base: str, timeout: float = 40.0) -> None:
    deadline = time.time() + timeout
    with httpx.Client(timeout=2) as c:
        while time.time() < deadline:
            try:
                r = c.get(base + "/healthz")
                if r.status_code == 200 and r.json().get("ok"):
                    return
            except httpx.TransportError:
                pass
            time.sleep(0.25)
    raise RuntimeError(f"service at {base} did not become healthy")


def spawn_server(port: int, mount_dir: Path, log_path: Path) -> subprocess.Popen:
    env = os.environ.copy()
    env["WAVE_MOUNT_DIR"] = str(mount_dir)
    env["PYTHONUNBUFFERED"] = "1"
    log_f = open(log_path, "wb")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.server:app",
         "--host", "127.0.0.1", "--port", str(port), "--workers", "1"],
        cwd=str(ROOT), env=env, stdout=log_f, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    proc._log_f = log_f  # type: ignore[attr-defined]
    return proc


def stop_server(proc: subprocess.Popen) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=10)
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass
    log_f = getattr(proc, "_log_f", None)
    if log_f:
        log_f.close()


def rss_kb(pid: int) -> int:
    try:
        for line in Path(f"/proc/{pid}/status").read_text().splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        return -1
    return -1


async def run_case(client: httpx.AsyncClient, base: str, arc: dict, case: dict) -> None:
    name, orig = arc["name"], arc["registered_size"]
    s, e = case["start"], case["end"]
    label = f"{name} :: {case['id']} {case['label'][:48]}"
    # 主取段：Range 头（未压缩坐标，闭区间写法 bytes=s-e）
    r = await client.get(
        f"{base}/bgzf/wave",
        params={"archive": name, "orig_size": orig},
        headers={"Range": f"bytes={s}-{e}"},
    )
    expect = case.get("expect", "206")
    if expect == "206":
        if r.status_code != 206:
            check(label + " -> 206", False, f"status={r.status_code} json={r.text[:200]}")
            return
        check(label + " -> 206", True)
        body = r.content
        want_len = e - s + 1
        check(label + " 长度=区间字节数", len(body) == want_len, f"got {len(body)} want {want_len}")
        cr = r.headers.get("content-range", "")
        check(label + " Content-Range 未压缩坐标",
              cr == f"bytes {s}-{e}/{orig}", cr)
        xcmp = int(r.headers.get("x-compressed-bytes", "0"))
        xblocks = int(r.headers.get("x-block-count", "0"))
        check(label + " 响应带压缩字节/块数头", xcmp > 0 and xblocks > 0,
              f"xcmp={xcmp} blocks={xblocks}")
        # 与预检接口的 compressed_bytes 一致
        rc = await client.get(
            f"{base}/bgzf/check",
            params={"archive": name, "orig_size": orig, "start": s, "end": e},
        )
        jc = rc.json()
        check(label + " 预检 200 且压缩字节一致",
              rc.status_code == 200 and jc.get("compressed_bytes") == xcmp
              and jc.get("block_count") == xblocks,
              f"check={jc.get('compressed_bytes')}/{jc.get('block_count')} wave={xcmp}/{xblocks}")
        # 字节正确性：整档用 sha256（侧车），其余用确定性规则逐字节
        if case.get("memory_check") or (s == 0 and e == orig - 1 and arc.get("uncompressed_sha256")):
            digest = hashlib.sha256(body).hexdigest()
            check(label + " 整段 SHA-256 与侧车一致",
                  digest == arc["uncompressed_sha256"], f"{digest[:16]} vs {arc['uncompressed_sha256'][:16]}")
        elif want_len <= 2_000_000:
            want = expected_bytes(s, want_len)
            check(label + " 解压字节逐字节符合确定性规则", body == want)
        else:
            check(label + " 大区间长度正确（逐字节规则在单元测试覆盖）", len(body) == want_len)
    else:
        ok_status = r.status_code == 422
        try:
            j = r.json()
        except Exception:
            j = {}
        check(label + " -> 422 错误 JSON", ok_status and j.get("error") == "BLOCK_INVALID",
              f"status={r.status_code} json={str(j)[:220]}")
        check(label + " 整段不给录波字节（响应即错误 JSON，无 206）",
              "application/json" in r.headers.get("content-type", "") and "x-compressed-bytes" not in r.headers)
        want_off = case.get("expect_block_offset")
        check(label + " 报出坏块在原档中的起点",
              j.get("block_offset") == want_off,
              f"block_offset={j.get('block_offset')} want={want_off} stage={j.get('stage')}")
        check(label + " 同时给出归档内压缩块起点与块序号",
              isinstance(j.get("block_compressed_offset"), int) and isinstance(j.get("block_index"), int),
              f"coff={j.get('block_compressed_offset')} idx={j.get('block_index')}")


async def scenario_main(base: str) -> None:
    print("\n== 1. 目录与静态页 ==")
    async with httpx.AsyncClient(base_url=base, timeout=120) as c:
        r = await c.get("/archives")
        arcs = r.json()["archives"]
        by = {a["name"]: a for a in arcs}
        check("/archives 列出 4 个样例", len(arcs) == 4, f"names={[a['name'] for a in arcs]}")
        for n in ["normal-cross.bgz", "middle-bad.bgz", "tail-truncated.bgz",
                  "canonical-bgzip-style.bgz"]:
            check(f"归档存在且索引正常: {n}", n in by and not by[n]["index_error"],
                  by.get(n, {}).get("index_error") or "")
        r = await c.get("/")
        check("回放页 / 返回 200 HTML", r.status_code == 200 and "BGZF" in r.text and "取段" in r.text)
        r = await c.get("/index.html")
        check("/index.html 可访问", r.status_code == 200 and "BGZF" in r.text)
        r = await c.get("/healthz")
        pid = r.json()["pid"]
        check("/healthz 返回 pid", isinstance(pid, int), f"pid={pid}")

        print("\n== 2. 侧车全部推荐区间（Range 头，未压缩坐标） ==")
        for arc in arcs:
            for case in arc.get("cases", []):
                await run_case(c, base, arc, case)

        print("\n== 3. 查询参数形式 + 并发避开坏块 ==")
        r = await c.get("/bgzf/wave", params={
            "archive": "normal-cross.bgz", "orig_size": 33554432,
            "start": 123456, "end": 124567})
        check("query start/end 形式 206 且字节正确",
              r.status_code == 206 and r.content == expected_bytes(123456, 124567 - 123456 + 1),
              f"status={r.status_code}")

        async def safe_before():
            return await c.get("/bgzf/wave", params={"archive": "middle-bad.bgz", "orig_size": 2097152},
                                headers={"Range": "bytes=0-1048575"})

        async def safe_after():
            return await c.get("/bgzf/wave", params={"archive": "middle-bad.bgz", "orig_size": 2097152},
                                headers={"Range": "bytes=1081344-2097151"})

        async def bad_mid():
            return await c.get("/bgzf/wave", params={"archive": "middle-bad.bgz", "orig_size": 2097152},
                                headers={"Range": "bytes=1040000-1060000"})

        rb, ra, rbad = await asyncio.gather(safe_before(), safe_after(), bad_mid())
        check("并发：坏块前区间 206 且 1MiB 正确",
              rb.status_code == 206 and rb.content == expected_bytes(0, 1048576))
        check("并发：坏块后区间 206 且字节正确",
              ra.status_code == 206 and ra.content == expected_bytes(1081344, 2097152 - 1081344))
        jbad = rbad.json()
        check("并发：跨坏块区间仍 422 且块起点 1048576",
              rbad.status_code == 422 and jbad.get("block_offset") == 1048576, str(jbad)[:160])

        print("\n== 4. 32MiB 整段：服务端 RSS 增量观测 ==")
        rss_before = rss_kb(pid)
        t0 = time.time()
        r = await c.get("/bgzf/wave", params={"archive": "normal-cross.bgz", "orig_size": 33554432},
                        headers={"Range": "bytes=0-33554431"})
        dt = time.time() - t0
        rss_after = rss_kb(pid)
        digest = hashlib.sha256(r.content).hexdigest() if r.status_code == 206 else ""
        want_sha = by["normal-cross.bgz"]["uncompressed_sha256"]
        check("32MiB 整段 206", r.status_code == 206, f"status={r.status_code}")
        check("32MiB 正文长度=33554432 且 sha256 一致",
              len(r.content) == 33554432 and digest == want_sha,
              f"len={len(r.content)} sha={digest[:12]} 耗时={dt:.1f}s")
        check("32MiB 压缩字节头=33591296（1024 个数据块，不含 EOF 标记）",
              r.headers.get("x-compressed-bytes") == "33591296",
              r.headers.get("x-compressed-bytes"))
        if rss_before > 0 and rss_after > 0:
            delta = rss_after - rss_before
            print(f"    RSS before={rss_before}KB after={rss_after}KB delta={delta}KB "
                  f"({delta/1024:.2f} MiB)；引擎 tracemalloc 峰值见单元测试 0.40MiB")
            check("32MiB 取段后服务进程 RSS 增量 < 8MiB（观测值）", delta < 8 * 1024,
                  f"delta={delta}KB")
        # 再取一次确认无句柄/内存泄漏式增长
        r2 = await c.get("/bgzf/wave", params={"archive": "normal-cross.bgz", "orig_size": 33554432},
                         headers={"Range": "bytes=0-65535"})
        check("大段之后小取段仍正常", r2.status_code == 206 and len(r2.content) == 65536)

        print("\n== 5. 请求/索引参数错误 ==")
        bad_requests = [
            ("多段 Range", {"archive": "normal-cross.bgz", "orig_size": 33554432},
             {"Range": "bytes=0-100,200-300"}, 400),
            ("后缀 Range", {"archive": "normal-cross.bgz", "orig_size": 33554432},
             {"Range": "bytes=-100"}, 400),
            ("开放结束 Range", {"archive": "normal-cross.bgz", "orig_size": 33554432},
             {"Range": "bytes=100-"}, 400),
            ("非 bytes 单位", {"archive": "normal-cross.bgz", "orig_size": 33554432},
             {"Range": "items=0-10"}, 400),
            ("越界 end", {"archive": "normal-cross.bgz", "orig_size": 33554432},
             {"Range": "bytes=0-99999999"}, 416),
            ("越界 start", {"archive": "normal-cross.bgz", "orig_size": 33554432},
             {"Range": "bytes=40000000-41000000"}, 416),
            ("缺少 orig_size", {"archive": "normal-cross.bgz"}, {"Range": "bytes=0-10"}, 400),
            ("orig_size 非法", {"archive": "normal-cross.bgz", "orig_size": "abc"},
             {"Range": "bytes=0-10"}, 400),
            ("归档不存在", {"archive": "nope.bgz", "orig_size": 100},
             {"Range": "bytes=0-10"}, 404),
            ("路径穿越", {"archive": "../../etc/passwd", "orig_size": 100},
             {"Range": "bytes=0-10"}, 400),
            ("缺少区间", {"archive": "normal-cross.bgz", "orig_size": 33554432}, {}, 400),
        ]
        for label, params, headers, want_status in bad_requests:
            rr = await c.get("/bgzf/wave", params=params, headers=headers)
            check(f"错误请求：{label} -> {want_status}", rr.status_code == want_status,
                  f"got {rr.status_code} {rr.text[:120]}")

        print("\n== 6. 登记长度填错（取到末块） ==")
        # 完好的 canonical 归档真实原档长度=1048576；值班登记成 1048000。
        # 区间 [1015808,1047999] 落在登记长度内但映射到最后一块，
        # 末块链推导出 1048576 != 登记 1048000 -> ORIG_SIZE_MISMATCH。
        rr2 = await c.get("/bgzf/wave",
                          params={"archive": "canonical-bgzip-style.bgz", "orig_size": 1048000},
                          headers={"Range": "bytes=1015808-1047999"})
        check("登记原档长度与末块链不符 -> 400 ORIG_SIZE_MISMATCH",
              rr2.status_code == 400 and rr2.json().get("error") == "ORIG_SIZE_MISMATCH",
              f"status={rr2.status_code} json={rr2.text[:160]}")


async def scenario_bad_index(base: str) -> None:
    print("\n== 7. 临时挂载目录：.gzi 截断 / 错序 / 缺失 ==")
    with tempfile.TemporaryDirectory(prefix="wave-e2e-mount-") as td:
        m = Path(td)
        blocks = [expected_bytes(i * 4096, 4096) for i in range(6)]
        built = build_archive(m / "good.bgz", blocks)
        # 截断索引
        g = (m / "good.bgz.gzi").read_bytes()
        (m / "truncated-index.bgz").write_bytes((m / "good.bgz").read_bytes())
        (m / "truncated-index.bgz.gzi").write_bytes(g[: len(g) - 12])
        # 错序索引：手工写两条非单调条目
        (m / "reordered-index.bgz").write_bytes((m / "good.bgz").read_bytes())
        write_gzi(m / "reordered-index.bgz.gzi",
                  [(built.entries[2][0], built.entries[2][1]),
                   (built.entries[1][0], built.entries[1][1])])
        # 缺索引
        shutil.copyfile(m / "good.bgz", m / "missing-index.bgz")

        log_path = ROOT / "traces" / "e2e-badindex-server.out"
        log_path.parent.mkdir(exist_ok=True)
        proc = spawn_server(TEMP_PORT, m, log_path)
        try:
            wait_health(f"http://127.0.0.1:{TEMP_PORT}")
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{TEMP_PORT}", timeout=30) as c:
                r = await c.get("/archives")
                names = {a["name"]: a for a in r.json()["archives"]}
                check("临时目录列出 3 个问题归档",
                      set(["truncated-index.bgz", "reordered-index.bgz", "missing-index.bgz"]).issubset(names))
                for name, code in [("truncated-index.bgz", "INDEX_INVALID"),
                                   ("reordered-index.bgz", "INDEX_INVALID"),
                                   ("missing-index.bgz", "INDEX_MISSING")]:
                    rr = await c.get("/bgzf/wave",
                                     params={"archive": name, "orig_size": 24576},
                                     headers={"Range": "bytes=0-4095"})
                    try:
                        j = rr.json()
                    except Exception:
                        j = {}
                    check(f"{name} -> 422 {code}", rr.status_code == 422 and j.get("error") == code,
                          f"status={rr.status_code} json={str(j)[:180]}")
                # 临时目录里的好归档仍可正常取
                rr = await c.get("/bgzf/wave",
                                 params={"archive": "good.bgz", "orig_size": 24576},
                                 headers={"Range": "bytes=0-4095"})
                check("临时目录好归档 206 且字节正确",
                      rr.status_code == 206 and rr.content == expected_bytes(0, 4096),
                      f"status={rr.status_code}")
        finally:
            stop_server(proc)


async def main_async(base_url: str | None) -> int:
    spawned = None
    log_path = ROOT / "traces" / "e2e-bgzf-server.out"
    log_path.parent.mkdir(exist_ok=True)
    if base_url is None:
        base = f"http://127.0.0.1:{PORT}"
        spawned = spawn_server(PORT, MOUNT, log_path)
        try:
            wait_health(base)
            await scenario_main(base)
            await scenario_bad_index(base)
        finally:
            stop_server(spawned)
    else:
        base = base_url.rstrip("/")
        wait_health(base)
        await scenario_main(base)
        print("\n（--base-url 模式：跳过临时索引服务场景；索引错误已由单元测试覆盖）")

    failed = [n for n, ok, _ in results if not ok]
    print(f"\n========== E2E 汇总：{len(results) - len(failed)}/{len(results)} 通过 ==========")
    if failed:
        print("失败项：")
        for n, _, d in results:
            if not _:
                print(f"  - {n} -- {d}")
        return 1
    print("全部通过 ✔")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--base-url", default=None, help="指向已运行的服务（如 http://localhost:8000）")
    args = ap.parse_args()
    return asyncio.run(main_async(args.base_url))


if __name__ == "__main__":
    raise SystemExit(main())

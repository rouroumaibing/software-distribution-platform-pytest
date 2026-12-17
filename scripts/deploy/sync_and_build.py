#!/usr/bin/env python3
"""改码验证同步链一键化：本地补丁 → 上传节点 → 应用 → 并行构建 → 产物入包目录。

固化此前每轮人工执行的链条（format-patch → 上传 → git apply → build →
cp 产物到 /root/sdp），把「改码 → 云上验证」的机械耗时从分钟级压到一条命令。
节点侧构建走 scripts/deploy/build_all.sh（组件并行）。

凭据与部署用例同源：config.yaml default.ssh + .env 注入（SDP_SSH_CLOUD_PASSWORD）。

用法：
  sync_and_build.py --patch-range origin/main..HEAD            # 同步全部本地未推送提交
  sync_and_build.py --patch-range 517f264..HEAD --components hub
  sync_and_build.py --no-patch                                  # 只构建（补丁已在节点上）
  sync_and_build.py --no-build                                  # 只同步补丁不构建
"""

from __future__ import annotations

import argparse
import subprocess
import sys
import tempfile
from pathlib import Path

import yaml

PROJECT_ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(PROJECT_ROOT))

from testkit.config.loader import load_env_file
from testkit.ssh.executor import SSHExecutor

REPO_PREFIX = "software-distribution-platform-"

# issue #38：runner 执行镜像的构建资产与补丁都已迁入 hub 仓，组件名
# 保留 runner（交付包名 / EXEC_IMAGE 契约不变），补丁与构建目录映射到 hub 仓。
COMPONENT_REPO = {"runner": "hub"}


def _expand(value: str) -> str:
    """解析 config.yaml 的 ${VAR:-default} 占位符（与 testkit 同语义）。"""
    import os
    import re

    match = re.fullmatch(r"\$\{(\w+):-(.*)\}", value)
    if match:
        return os.environ.get(match.group(1), match.group(2))
    return value


def ssh_config() -> tuple[str, int, str | None, str | None, float]:
    cfg = yaml.safe_load((PROJECT_ROOT / "config.yaml").read_text())["default"]["ssh"]
    host = _expand(cfg["public_host"])
    port = int(_expand(str(cfg.get("public_port") or 22)))
    user = _expand(cfg["username"])
    password = _expand(cfg["password"])
    timeout = float(cfg.get("timeout") or 10.0)
    if not host or not user:
        raise SystemExit("config.yaml default.ssh 缺 public_host/username")
    return host, port, user, password, timeout


def format_patches(repos_root: Path, components: list[str], git_range: str,
                   out_dir: Path) -> dict[str, list[Path]]:
    """本地各仓 git format-patch；返回 组件 -> 补丁文件列表。"""
    patches: dict[str, list[Path]] = {}
    for comp in components:
        repo = repos_root / f"{REPO_PREFIX}{COMPONENT_REPO.get(comp, comp)}"
        if not (repo / ".git").is_dir():
            raise SystemExit(f"本地仓不存在或非 git 仓: {repo}")
        comp_dir = out_dir / comp
        comp_dir.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            ["git", "format-patch", git_range, "-o", str(comp_dir)],
            cwd=repo, capture_output=True, text=True, check=False)
        if result.returncode != 0:
            raise SystemExit(f"format-patch 失败[{comp}]: {result.stderr.strip()}")
        files = sorted(comp_dir.glob("*.patch"))
        patches[comp] = files
        print(f"[patch] {comp}: {len(files)} 个补丁（{git_range}）")
    return patches


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--components", default="hub,runner,console",
                        help="逗号分隔组件清单（默认 hub,runner,console）")
    parser.add_argument("--version", default="26.12.0")
    parser.add_argument("--arch", default="amd64")
    parser.add_argument("--patch-range", default=None,
                        help="git 补丁区间（如 origin/main..HEAD）；缺省=跳过补丁步骤")
    parser.add_argument("--repos-root", default=str(PROJECT_ROOT.parent),
                        help="本地三仓父目录（默认 pytest 仓的上级）")
    parser.add_argument("--workroot", default="/root", help="节点快照仓父目录")
    parser.add_argument("--package-dir", default="/root/sdp", help="节点包目录")
    parser.add_argument("--no-patch", action="store_true", help="跳过补丁同步")
    parser.add_argument("--no-build", action="store_true", help="跳过构建（只同步）")
    parser.add_argument("--build-timeout", type=float, default=1800.0)
    args = parser.parse_args()

    components = [c.strip() for c in args.components.split(",") if c.strip()]
    if not components:
        parser.error("--components 为空")

    load_env_file(PROJECT_ROOT / ".env")
    host, port, user, password, timeout = ssh_config()
    executor = SSHExecutor(host=host, port=port, username=user,
                           password=password, timeout=timeout)
    executor.connect()
    print(f"[ssh] {host}:{port} 连接成功")

    workroot = args.workroot.rstrip("/")
    package_dir = args.package_dir.rstrip("/")
    remote_sync = f"{package_dir}/sync"

    with tempfile.TemporaryDirectory(prefix="sdp-sync-") as tmp:
        tmp_dir = Path(tmp)

        # 1) 本地 format-patch
        patches: dict[str, list[Path]] = {}
        if args.patch_range and not args.no_patch:
            patches = format_patches(Path(args.repos_root), components,
                                     args.patch_range, tmp_dir)

        # 2) 上传补丁 + 构建脚本
        executor.execute(f"mkdir -p {remote_sync}", timeout=timeout)
        build_script = Path(__file__).parent / "build_all.sh"
        executor.scp_via_jump(str(build_script), f"{remote_sync}/build_all.sh")
        for comp, files in patches.items():
            for patch_file in files:
                remote = f"{remote_sync}/{comp}-{patch_file.name}"
                executor.scp_via_jump(str(patch_file), remote)
                print(f"[scp] {comp}/{patch_file.name}")

        # 3) 节点应用补丁（快照目录非 git 仓，git apply 对裸目录同样生效；
        #    三态幂等检测：正检通过=新补丁 → 应用；反检通过=已应用 → 跳过；
        #    都不通=冲突真失败）
        for comp, files in patches.items():
            repo_dir = f"{workroot}/{REPO_PREFIX}{COMPONENT_REPO.get(comp, comp)}"
            for patch_file in files:
                remote = f"{remote_sync}/{comp}-{patch_file.name}"
                probe = (f"cd {repo_dir} && "
                         f"if git apply --check {remote} 2>/dev/null; then "
                         f"git apply {remote} && echo APPLY_OK; "
                         f"elif git apply --check -R {remote} 2>/dev/null; then "
                         f"echo ALREADY_APPLIED; "
                         f"else echo CANNOT_APPLY; exit 1; fi")
                result = executor.execute(probe, timeout=timeout)
                if result.exit_code != 0 or "CANNOT_APPLY" in (result.stdout or ""):
                    print(f"[patch-FAIL] {comp}/{patch_file.name}\n"
                          f"{result.stdout}\n{result.stderr}")
                    return 1
                tag = ("已应用(跳过)" if "ALREADY_APPLIED" in result.stdout
                       else "已应用")
                print(f"[apply] {comp}/{patch_file.name}: {tag}")

        if args.no_build:
            print("[done] 仅同步补丁，未构建")
            return 0

        # 4) 并行构建 + 产物搬运（build_all.sh 内含 cp 到包目录）
        print(f"[build] components={components} version={args.version} "
              f"arch={args.arch}（并行，日志 {package_dir}/build-logs/）")
        remote_build = (f"bash {remote_sync}/build_all.sh"
                        f" --version {args.version} --arch {args.arch}"
                        f" --components {','.join(components)}"
                        f" --workroot {workroot} --package-dir {package_dir}")
        result = executor.execute(remote_build, timeout=args.build_timeout)
        if result.stdout:
            tail = "\n".join(result.stdout.strip().splitlines()[-25:])
            print(tail)
        if result.exit_code != 0:
            print(f"[build-FAIL] exit={result.exit_code}\n{result.stderr}")
            return 1

        # 5) 包目录产物清单
        listing = executor.execute(
            f"ls -lt {package_dir}/*.tar.gz | head -10", timeout=timeout)
        print(listing.stdout)
        print("[done] 补丁已应用、构建完成、产物已入包目录")
    return 0


if __name__ == "__main__":
    sys.exit(main())

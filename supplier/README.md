# Vera 供应商测试执行包

本目录包含统一的 GreenLiT 测试源树、只读 preflight、分阶段 runner、manifest 模板和严格结果报告。目标环境是供应商的 Vera/Olympus 服务器，运行 `vera-6.6-vendor-test-ready` 内核（核对时 HEAD 为 `7dad66dcf781`）。

**当前包仅在本地完成离线验证，未在供应商 DUT 上执行。** runner 默认 dry-run，真实执行必须显式授权，late-CPU/NMI 还需要单独允许 disruptive。

## 1. 输入与边界

供应商需要提供：

- 已安装目标内核的隔离 Vera DUT、root、DMI `product_serial` 和恢复方式；
- 与 `uname -r` 匹配的 `/lib/modules/<release>/build`（kernel-devel/headers）；
- Python 3.10+、编译/模块/日志工具及各阶段用户态命令，完整清单见第 2.1 节；
- external I2C 所需的工具和显式授权目标；
- Secure Boot 环境下的模块签名配置；
- late-CPU 所需的初始 offline Olympus CPU；
- NMI 所需的 SDEI 或 GIC pseudo-NMI/PMU 后端证据，以及隔离可恢复环境。

不需要完整内核源码。缺少公共/阶段必需依赖时 preflight 阻断真实执行；缺少条件场景输入时保留 SKIP/NOT_RUN/INCONCLUSIVE，不能强行执行或包装成 PASS。

## 2. 安装

### 2.1 系统软件包与工具

以下是当前选定测试的实际能力要求；常见包名仅作提示，以发行版仓库为准。preflight 检查的是命令/文件是否真实可用，不要求必须来自某个包管理器。

| 用途 | 实际检查或条件 | 常见软件包来源 |
|---|---|---|
| 公共构建与模块 | `make`、`uname`、默认 GNU 工具链 `gcc`/`ld`、`insmod`、`rmmod`、匹配运行内核的 kbuild headers | development tools、`kmod`、匹配的 kernel-devel/headers |
| 公共 shell/日志 | `sh`、`bash`、`grep`、`journalctl` | Bash、grep、systemd/journal |
| standard PMU/CPU | `perf`、`taskset`、`dd`、`stress-ng`、`lscpu` | 匹配内核的 perf/linux-tools、util-linux、coreutils、stress-ng |
| standard GPIO/PCI | `gpiodetect`、`lspci`；多路 NUMA-prefix 还需要 `gpioinfo` | gpiod/libgpiod、pciutils |
| standard external PMU | 上述命令以及 `cat`、`basename`、`find`、`wc`、`awk`、`sleep`、`head` | 发行版基础工具包 |
| external I2C | `i2cdetect`、`i2cget`、`i2cdump`、`sed`、`sort`、`tail`、`lsmod`，以及显式授权目标 | i2c-tools 和基础工具包 |
| IPMI-over-Tegra-I2C | 存在 `/dev/ipmi0` 时需要 `udevadm` 判断拓扑；确认位于 Tegra I2C 后才需要 `ipmitool`，缺后者先给条件警告 | udev、ipmitool |
| Secure Boot | 启用时需要 MOK 文件和可执行 `sign-file` | 匹配 headers/kernel 工具及既有 MOK 配置 |

`CONFIG_MEMCPY_KUNIT_TEST=m` 时 standard 还需要 `modprobe`。不需要为了当前执行包安装完整 `install.sh` 中的 QEMU、libvirt、bpftrace、kexec 等无关组件；真实 UCE、panic/kdump 等未选场景也不会因此变为已覆盖。

### 2.2 Python 环境

在测试源树根目录执行。需要 Python 3.10+，以及可用的 `venv` 和 `pip`；它们由发行版的 Python 软件包提供，不能用其他机器或其他 Python 环境的安装结果代替：

```bash
python3 --version
python3 -m pip --version
python3 -m venv /tmp/vera-glt-venv
/tmp/vera-glt-venv/bin/pip install .
```

`pip install .` 会安装 GreenLiT 及其 Python 依赖 `PyYAML`、`packaging`。DUT 不能访问 Python 包源时，在可联网且 Python 版本/aarch64 架构与 DUT 匹配的机器上，于源树根目录准备 wheelhouse（必须包含 `poetry-core` 构建依赖）：

```bash
python3 -m pip download --dest /path/to/wheelhouse . poetry-core
```

把整个 wheelhouse 和源树安全复制到 DUT 后，在 DUT 源树根目录执行：

```bash
/tmp/vera-glt-venv/bin/pip install --no-index --find-links /path/to/wheelhouse .
```

### 2.3 GreenLiT 运行时配置

`pip install .` 不会自动创建 `/usr/share/greenlit/confs.d`，而 GLT 启动会读取该目录。在线或离线安装后都在源树根目录执行一次：

```bash
sudo mkdir -p /usr/share/greenlit/confs.d
sudo cp -a confs/glt-confs.d/. /usr/share/greenlit/confs.d/
```

运行时使用：

- native 测试：`/tmp/vera-glt-venv/bin/glt-test-suite`；
- external 测试目录：自动取源树内的 `external_tests`，无需安装 systemd service；
- runner 中的 Python 模块均只使用标准库和源树内文件。

`pip install .` **只处理 Python 环境**，不会安装系统工具或完成上述配置。`start.py` 和 `preflight.py` 会检查实际 GLT 入口对应的 venv Python，实际导入 `greenlit`、`modules`、`yaml`、`packaging`，检查原生 probe payload、external 脚本执行位和配置目录；缺失项会在执行测试前列入 `blockers`。

## 3. 一键执行

默认只做 preflight 和 dry-run，不执行硬件：

```bash
python3 supplier/start.py
```

每个阶段真实执行只需一条短命令：

```bash
sudo -E python3 supplier/start.py standard --execute
sudo -E python3 supplier/start.py late-cpu --execute --allow-disruptive
sudo -E python3 supplier/start.py nmi-perf --execute --allow-disruptive
sudo -E python3 supplier/start.py nmi-hardlockup --execute --allow-disruptive
```

`start.py` 自动处理 preflight、`glt-test-suite` 路径、DUT 锁和 `results/<phase>-<timestamp>` 输出目录，并在锁内重新采集 preflight。非 standard 阶段仍需单独的 phase 名称和显式 `--allow-disruptive`，不会默认执行 NMI。若使用其他 GLT 安装位置，追加 `--glt <path>`；venv Python 默认取该入口同目录的 `python`，也可用 `--glt-python <path>` 显式指定。高级参数仍可覆盖 `--output`、`--ext-dir`、`--lock` 和 `--timeout`。

## 4. 只读 preflight

先完成 I2C 目标和 NMI manifest 配置，再生成 preflight；每个阶段执行前都应重新生成，报告仅在 15 分钟及同一 DUT 内有效：

```bash
python3 supplier/preflight.py --output /tmp/vera-preflight.json
```

preflight 检查 CPU identity、config/cmdline、headers、分阶段系统命令、GLT/venv Python 依赖和原生 payload、运行时配置、external 脚本、Secure Boot 签名条件、CPU 拓扑、watchdog sysctls、NMI 后端、manifest 和 I2C 目标。缺失系统命令见 `phase_missing_commands`，I2C 条件依赖见 `missing_i2c_commands`，GLT 可执行文件、实际 Python 路径、版本、导入和 payload 错误见 `glt_environment`，各阶段阻断原因见 `phase_blockers`。`standard_ready` 只表示前置满足，**不代表硬件验证通过**。修改软件包、venv、manifest、I2C 目标、CPU 或 watchdog 状态后必须重新生成。

## 5. Dry-run

无需 root，不执行测试：

```bash
python3 supplier/run_vera_tests.py standard
python3 supplier/run_vera_tests.py late-cpu
python3 supplier/run_vera_tests.py nmi-perf
python3 supplier/run_vera_tests.py nmi-hardlockup
```

## 6. 真实执行顺序

### 6.1 Standard

先配置经供应商批准的 I2C 读取目标：

```bash
source supplier/manifests/i2c-targets.env.example  # 必须先改成真实授权目标
```

未设置目标时，runner 不执行 external I2C，阶段结果为 INCONCLUSIVE；其他 standard 测试可独立报告，但不能据此把 I2C 判为 PASS。

```bash
sudo -E /tmp/vera-glt-venv/bin/python3 supplier/run_vera_tests.py standard \
  --glt /tmp/vera-glt-venv/bin/glt-test-suite \
  --execute \
  --preflight /tmp/vera-preflight.json \
  --output results/standard-$(date +%Y%m%d-%H%M%S) \
  --ext-dir external_tests
```

standard 覆盖合同中的 native standard 测试和 external PMU/I2C，不执行 NVHE、CPPC reboot、nested STE/SVA 等额外 disruptive 场景。standard 也可能加载 probe 或重绑定驱动，因此仍只允许在授权 DUT 上执行。

### 6.2 Late-CPU

```bash
sudo -E /tmp/vera-glt-venv/bin/python3 supplier/run_vera_tests.py late-cpu \
  --glt /tmp/vera-glt-venv/bin/glt-test-suite \
  --execute --allow-disruptive \
  --preflight /tmp/vera-preflight.json \
  --output results/late-cpu-$(date +%Y%m%d-%H%M%S)
```

只选择初始 offline Olympus CPU，要求首次 capability PASS 后 online，再次 PASS，并恢复 offline。无合适 CPU 时 preflight 会阻止执行。

### 6.3 NMI perf（先做较短 IRQ-off 场景）

将 `supplier/manifests/vera-nmi-perf.json.example` 复制为 `/etc/greenlit/vera-nmi-perf.json`，填入真实 serial、online CPU 和恢复信息；随后重新生成 preflight。要求：

- `backend=pmu_pseudo_nmi`；
- `nmi_watchdog=0`、`hardlockup_panic=0`；
- pseudo-NMI config/cmdline/current-boot 证据完整。

```bash
sudo -E /tmp/vera-glt-venv/bin/python3 supplier/run_vera_tests.py nmi-perf \
  --glt /tmp/vera-glt-venv/bin/glt-test-suite \
  --execute --allow-disruptive \
  --preflight /tmp/vera-preflight.json \
  --output results/nmi-perf-$(date +%Y%m%d-%H%M%S)
```

PASS 要求 `total>0`、`nmi==total`、`irqoff_nmi==irqoff`、`module_irqoff_nmi>0`，并且无 hardlockup、模块和清理成功。

### 6.4 NMI hardlockup（最后单独执行）

将 `supplier/manifests/vera-nmi-watchdog.json.example` 复制为 `/etc/greenlit/vera-nmi-watchdog.json`，随后重新生成 preflight。可把 backend 改为 `pmu_pseudo_nmi`，但必须与实际后端一致。要求 `nmi_watchdog=1`、`hardlockup_panic=0`。

```bash
sudo -E /tmp/vera-glt-venv/bin/python3 supplier/run_vera_tests.py nmi-hardlockup \
  --glt /tmp/vera-glt-venv/bin/glt-test-suite \
  --execute --allow-disruptive \
  --preflight /tmp/vera-preflight.json \
  --output results/nmi-hardlockup-$(date +%Y%m%d-%H%M%S)
```

PASS 需要唯一且稳定的目标 CPU hardlockup 块，Call trace 含 `glt_nmi_spin_thread`，并完成 CPU/模块/hotplug 清理。SDEI 结果不能外推为 PMU perf 采样通过。

## 7. 结果与严格判定

每个真实输出目录包含：

```text
preflight.json
command-N.stdout
command-N.stderr
run-report.json
```

`execution_status`：

- `PASS`：本阶段要求的测试均 PASSED + Completed，runner 和清理均成功；
- `INCONCLUSIVE`：SKIP、缺 Completed、缺证据或 I2C 未执行；
- `FAIL`：FAILED、runner 非零、额外失败或清理失败；
- `DRY_RUN`：只生成命令，未执行。

`coverage_status` 来自完整 P0/P1 合同评估，不能因单个 phase 成功就宣称全覆盖。`hardware_execution_attempted=true` 仅表示实际调用，**`hardware_verified` 在本执行包中不会自动变成 true**。

请同时保存 `test_progress.json`、内核日志、计数、CPU/模块状态和恢复信息；公开附件前脱敏 serial、hostname、地址和凭证。

## 8. 当前明确 NOT_RUN

- 供应商内核未包含的新 KACCESS/SEA gate 套件；首轮只要求现有 `memcpy` 10/10；
- synthetic residual、真实 UCE/SEA/GHES、MOPS/MTE、部分进度和 panic/kdump；
- LFA 真实 activate/cancel/BUSY/回滚/通知；
- BBML2 TLBI/early 混合拓扑/late 拒绝、NVHE、CPPC reboot、nested STE/SVA；
- CMEM/C2C/PCIe 真实流量、GPIO 电气行为、真实固件 errata 验证和长稳性能验收。

这些缺口必须保留在报告中，不能用 runner 返回 0 或其他 phase 的 PASS 消除。

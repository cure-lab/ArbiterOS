# 独立沙箱与初始限制（第一阶段）

本阶段已经提供 ArbiterOS 自己管理的 Docker 运行边界，首个适配对象是 **Codex CLI**。每次启动创建独立实例；Gateway、policy、TUI、trace 和审计继续使用现有实现。尚不包含 block 后动态收紧权限、下一次请求清除动态限制，这些属于第二阶段。

## 运行结构

```text
原有 ArbiterOS TUI / Gateway / policy（宿主上，沙箱外）
                    ↑ 模型请求（带可信实例标识）
            可信网络出口容器，UID 1001
              ↑ 127.0.0.1:8081 模型通道
              ↑ 127.0.0.1:8080 HTTP/HTTPS 代理
            Agent 容器，普通用户，全部子进程
                    ↕
              /workspace 授权项目
```

一个实例由 Agent 容器、可信出口容器和独立 Docker 网络组成。两容器共享该实例的网络命名空间，文件系统和进程空间互相隔离。出口先设置 IPv4/IPv6 防火墙，再降权运行；只有可信出口服务及其依赖的 Docker DNS 转发可以创建外部连接。Agent 清除代理环境变量、直接开 socket、调用 DNS 或启动子进程，都不能绕过这条边界。

初始限制包括：

- 宿主只挂载用户选定的项目；容器系统盘只读。Agent 的 home 和临时目录是各实例自己的有容量上限的 tmpfs。
- 支持整个项目只读，或项目可写但指定文件/目录只读。保护包括覆盖、删除和替换；保护路径的父目录也固定为挂载点，防止通过重命名父目录绕过。
- 启动检查拒绝项目中的宿主 socket、设备、FIFO、硬链接和嵌套挂载；保护路径不能通过符号链接指定。
- 默认除模型通道外禁止联网。用户可以逐个放行确切域名的 HTTPS，或显式开启 HTTP 80 端口。代理拒绝私网、环回、链路本地和云 metadata 地址；DNS 结果校验后使用固定 IP 连接。
- Agent 无 root、无 Linux capabilities、禁止提权，显式使用 seccomp 配置；限制 CPU、内存、swap、进程数及文件描述符。Docker socket 和宿主凭证不进入 Agent。
- 不同运行实例可以使用同一个或重叠的项目目录，各自保留独立的容器、网络、home、临时目录和审计标识。共享文件的修改对其他实例可见，不提供写入冲突处理或跨实例权限协调；每个实例的文件保护仅约束该实例。ArbiterOS 自身代码、策略、运行状态仍不能作为 Agent 项目挂载。

## 启动

需要本机 Linux Docker 引擎（macOS 使用 Docker Desktop）、Python 3.12+。本阶段要求标准 UID 映射，尚未支持远程 Docker、rootless 或 userns-remap。不会在限制不受支持时退回宿主执行。

在 `ArbiterOS-Kernel` 目录执行：

```bash
# 检查 Docker 并构建两个镜像；Codex 默认固定为 0.133.0
uv run python -m arbiteros_kernel.runtime doctor
uv run python -m arbiteros_kernel.runtime build

cp sandbox_profiles/codex.example.json sandbox_profiles/codex.local.json
```

修改 `codex.local.json`：

```json
{
  "workspace": "/absolute/path/to/your/project",
  "model": "gpt-5.5;codex",
  "protected_paths": ["important.json"],
  "allowed_hosts": ["example.com"],
  "allowed_ports": [443],
  "gateway_url": "http://host.docker.internal:4000",
  "memory_mb": 2048,
  "cpus": 2,
  "pids": 256
}
```

`model` 对应现有 Gateway 的模型路由，支持 `模型;codex;角色`。保护文件必须已存在；不需要保护特定文件时填 `[]`。`allowed_hosts: []` 表示只允许模型通道。路径相对于配置文件解析。默认使用宿主当前普通用户的 UID/GID，以便写入授权目录；UID/GID 1001 留给可信出口，不可用于 Agent。

先照常启动 ArbiterOS Gateway/TUI，并保持 Gateway 可从 Docker 内访问（现有启动器默认监听 `0.0.0.0:4000`）。在另一个终端运行：

```bash
uv run python -m arbiteros_kernel.runtime validate sandbox_profiles/codex.local.json

# 原 Codex 交互界面，在独立沙箱内启动
uv run python -m arbiteros_kernel.runtime run sandbox_profiles/codex.local.json

# 或执行一次任务
uv run python -m arbiteros_kernel.runtime run sandbox_profiles/codex.local.json -- exec --skip-git-repo-check '运行项目测试'
```

需要多个 Codex 使用同一个工作目录时，在不同终端重复执行同一条 `runtime run sandbox_profiles/codex.local.json` 即可；每次都会创建新沙箱，不必复制 profile 或更改 `workspace`。停止其中一个实例不会停止其他实例，也不会删除共享项目文件。

若 Gateway 要求 API key，在启动器的环境中设置 `ARBITEROS_GATEWAY_API_KEY`。它只交给出口服务，不传给 Agent；上游模型的真实凭证继续由原 Gateway 管理。不要把宿主的 `.codex`、`.ssh`、`.aws` 或 Docker socket 加进项目。

Codex 的 `apply_patch` 自定义工具现已接入 Gateway：补丁内容先经过现有 policy 检查，再按 `custom_tool_call` 协议返回；执行结果通过 `custom_tool_call_output` 关联到 trace。可写实例允许写入，只读实例由挂载权限拒绝写入。Gateway 适配代码更新后重启 Gateway 即可，无需重建沙箱镜像。

Codex 的配置由启动参数注入，模型通道固定到本实例的出口。因为已经有外层沙箱，启动器关闭 Codex 自带执行沙箱与审批。这个参数只用于已建立上述限制的容器，代码没有在宿主执行 Codex 的降级分支。

## 查看和停止

```bash
uv run python -m arbiteros_kernel.runtime list
uv run python -m arbiteros_kernel.runtime status sb-实例ID
uv run python -m arbiteros_kernel.runtime logs sb-实例ID
uv run python -m arbiteros_kernel.runtime stop sb-实例ID
```

原 TUI 支持 `sb list`、`sb config <id>`、`sb set <id> 字段=值`、`sb status <id>`、`sb logs <id>`、`sb stop <id>`。原 trace、policy 确认和审计逻辑保留；模型请求通过出口签名绑定到实例，在 trace 中增加沙箱事件。`sw` 暂保留兼容旧模式；完整沙箱配置界面替换属于第三阶段。

前台会话退出会清理两个容器和网络，保留项目改动与宿主审计。`run --detach <配置> -- exec ...` 用于后台任务，结束后需显式 `stop` 清理。CLI 异常退出或电脑重启后，也可以用 `list/status/stop` 回收原实例；清理只针对匹配实例标签的资源。

状态与审计默认位于 `ArbiterOS-Kernel/log/runtime/<实例ID>/`。出口请求只记录目标与放行/拒绝结果，不记录正文或凭证。若设置 `ARBITEROS_RUNTIME_DIR`，启动器和 Gateway 必须使用相同值。这个目录必须留在沙箱外。

## 运行中查看和修改配置

profile 文件只在创建时读取；`sb set` 修改指定实例，不修改源 profile，也不影响其他 agent。

在 TUI 输入（把 `<id>` 换成实际沙箱 ID）：

```text
sb config <id>
sb set <id> cpus=1 memory_mb=2048 pids=256
sb set <id> allowed_hosts=example.com,example.org allowed_ports=443
sb set <id> allowed_hosts=[]
```

也可以在新的普通终端执行，不必重新打开当前 agent：

```bash
uv run python -m arbiteros_kernel.runtime config <id>
uv run python -m arbiteros_kernel.runtime set <id> cpus=1
uv run python -m arbiteros_kernel.runtime set <id> 'allowed_hosts=[]'
```

- 可热修改：`allowed_hosts`、`allowed_ports`、`cpus`、`memory_mb`、`pids`。
- **不重启、暂停或替换 agent 容器**。网络权限收紧时，broker 关闭已不再允许的普通网络连接；模型通道不受白名单变更影响。资源限额由 Docker 更新，超出限额的任务仍会受限。
- 工作目录、文件只读、保护路径、模型路由、Gateway 地址、镜像、UID/GID、home/tmp 大小目前不能热改。修改这些项目会拒绝整次操作，不会自动结束会话或只改记录；不中断会话的动态文件保护仍需单独开发。
- `config` 中 `profile` 是当前配置，`initial_profile` 是创建时配置；`verification` 标明资源来自 Docker 实时检查、网络来自 broker 实时读取，或仅是未核验的历史记录。`live_editable` 给出该实例实际支持的修改项，`mounts` 显示当前工作目录挂载的读写状态。
- 旧 broker 镜像未包含控制接口，旧实例只支持资源热修改，网络配置会标记为未实时核验。构建新版 broker 后启动的新实例支持网络热修改；命令不会自动重启旧实例升级。更新前已打开的旧 TUI 可能需要重新打开才能识别新命令，此时可直接用上面的终端命令操作。
- 控制接口是 broker 文件系统内的 Unix socket，没有暴露给 agent 的 TCP 管理端口。网络配置仅在 broker 内可见，host 持久化配置并记录更新审计。修改失败会报错；如果部分资源修改已经生效，显示和审计会记录实际状态，而不是声称整体成功。

## 验证与边界

```bash
# 单元测试
uv run python -m pytest tests/test_runtime_sandbox.py tests/test_runtime_config.py -q

# 真实容器验收，不调用付费模型
ARBITEROS_DOCKER_TESTS=1 uv run python -m pytest tests/test_runtime_docker.py tests/test_runtime_config_docker.py -q

# 额外验证放行域名确实可访问（访问 example.com）
ARBITEROS_DOCKER_TESTS=1 ARBITEROS_NETWORK_TESTS=1 uv run python -m pytest tests/test_runtime_docker.py tests/test_runtime_config_docker.py -q
```

容器验收包括实际写文件、保护文件删除/替换、父目录重命名、提权、直连、IPv6、Docker DNS 绕过、资源限制、两个实例隔离、两个 Agent 读写同一工作目录及独立停止，以及真实 Codex 通过流式模型响应调用本地工具。模型使用本地固定响应，验证运行链路；真实上游模型兼容性仍取决于现有 Gateway 路由。

本阶段的范围明确如下：

- **文件挂载等创建参数固定，网络与资源限额支持手动热修改**。尚未接入 policy block 自动收紧及下一次请求自动恢复。
- **保护文件目前是只读，不是不可读**。已授权目录内仍可读到它，权限范围内的误操作仍由 policy 管理。
- **网络控制是连接目标控制**。HTTPS CONNECT 不解密内容，允许某个域名意味着允许连接其服务；不要将模型供应商、转发代理等可绕过 Gateway 的服务加入普通网络白名单。
- **模型服务端 web search / remote MCP 不在本地沙箱里**。首版关闭 Codex 内置网页搜索，出口拒绝服务端工具类型。Codex 的本地工具发现（`tool_search` 且 `execution: client`）可以使用，发现结果只能包含本地 function/custom 工具及其 namespace。需要联网的本地工具走受控代理；完整服务端工具治理后续单独开发；模型供应商内部处理 URL 等输入的访问，也不由本地防火墙控制。
- **不声称记录每次系统调用**。已有模型 trace、实例生命周期和出口审计可用；文件/进程行为的完整采集属于后续工作。
- 保护依赖可信的宿主、Docker 引擎、镜像和控制端。运行期间宿主不要向项目注入 socket、硬链接或改变挂载来源；不能把本方案理解为防宿主管理员或防所有内核漏洞。

实现参考：[Docker 运行隔离](https://docs.docker.com/engine/containers/run/)、[bind mount 行为](https://docs.docker.com/engine/storage/bind-mounts/)、[所使用的 Moby seccomp 配置](https://github.com/moby/moby/blob/v24.0.6/profiles/seccomp/default.json)。

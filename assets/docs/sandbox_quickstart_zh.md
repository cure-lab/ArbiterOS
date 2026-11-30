# 新版 ArbiterOS 更新与快速启动

新版在原有 Gateway 外增加了由 ArbiterOS 管理的 Docker 沙箱。Codex 在沙箱里运行，模型请求仍经过原有 Gateway 和 policy 检查。

## 相比之前更新了什么

- **从只管理模型请求，扩展到限制 agent 的运行环境**：限制工作目录写入、网络出口、CPU、内存和进程数。
- **每个 agent 有独立沙箱**：包含 agent 和 broker 两个容器；多个 agent 可以共享项目目录。
- **原有 policy、TUI、trace 和审计保留**，增加沙箱身份关联与网络审计。
- **补全 Codex 工具适配**：`apply_patch` 写文件调用会经过 policy，再交给 Codex 执行，执行结果可关联到 trace。
- **新增 `sb` 管理命令**：查看、停止沙箱，查看当前配置，运行中修改网络和资源限制。

目前不是“注册后自动把任意 agent 装进沙箱”，而是通过 `runtime run` 创建沙箱并启动 Codex。文件权限热修改、block 自动联动和 FUSE 文件控制层尚未实现。

## 如何启动

准备：安装 Python 3.12+、uv，并启动本机 Linux Docker 引擎；macOS 使用 Docker Desktop。下面的命令都在仓库的 **`ArbiterOS-Kernel` 目录**执行。

### 第一次准备

```bash
cd /path/to/ArbiterOS/ArbiterOS-Kernel
uv sync --group dev
cp -n litellm_config.yaml.example litellm_config.yaml
cp -n sandbox_profiles/codex.example.json sandbox_profiles/codex.local.json
```

`cp -n` 不覆盖已有配置。编辑 `litellm_config.yaml`，填入有效的模型路由、对应服务商的 `api_base` 和 `api_key`；这些私人配置不需要上传 GitHub。

编辑 `sandbox_profiles/codex.local.json`，至少确认以下字段：

```json
{
  "workspace": "/absolute/path/to/your/project",
  "model": "gpt-5.5;codex",
  "protected_paths": [],
  "workspace_read_only": false,
  "allowed_hosts": [],
  "allowed_ports": [443],
  "gateway_url": "http://host.docker.internal:4000"
}
```

`workspace` 必须是已存在的项目目录，不能选 ArbiterOS 控制代码或运行状态所在目录。`model` 的第一段必须与 Gateway 配置的 `model_name` 一致。要让项目只读，将 `workspace_read_only` 改成 `true`；要保护个别文件，在 `protected_paths` 填已有文件的相对路径。

检查 Docker 并构建镜像（首次使用或 runtime 镜像代码更新后执行）：

```bash
uv run python -m arbiteros_kernel.runtime doctor
uv run python -m arbiteros_kernel.runtime build
```

### 终端一 启动 ArbiterOS

```bash
uv run poe arbiteros
```

保持这个终端运行。若终端代理设置导致 `socksio` 缺失等启动错误，且模型服务可直连，可临时忽略代理启动：

```bash
env -u http_proxy -u https_proxy -u all_proxy \
    -u HTTP_PROXY -u HTTPS_PROXY -u ALL_PROXY \
    uv run poe arbiteros
```

### 终端二 启动 Codex

另开终端，同样进入 `ArbiterOS-Kernel`：

```bash
uv run python -m arbiteros_kernel.runtime validate sandbox_profiles/codex.local.json
uv run python -m arbiteros_kernel.runtime run sandbox_profiles/codex.local.json
```

这会打开沙箱里的 Codex，项目路径显示为 `/workspace`。若 Gateway 自身要求访问 Key，启动前设置 `ARBITEROS_GATEWAY_API_KEY`；它与上游模型 Key 是两回事。Codex 显示 YOLO 模式是因为其内部审批已关闭，限制由外层 ArbiterOS 沙箱执行。

每次 `run` 都创建新实例。前台 Codex 输入 `/quit` 正常退出时会清理沙箱，项目文件保留。

## Codex 现在能不能联网

**能，但只允许通过 broker 访问白名单内的公网 HTTP/HTTPS 服务。**

- `allowed_hosts: []`：普通网站全部禁止，模型 API 仍通过专用 Gateway 通道调用。
- 启动前将 `allowed_hosts` 改为 `["example.com"]`，即可让支持代理的工具（如 `curl`）访问该域名；默认端口为 HTTPS 443。
- 运行中也可在 TUI 输入 `sb set <沙箱ID> allowed_hosts=example.com`。这是替换整个域名列表；要允许多个，使用逗号分隔。
- 域名须精确列出，子域名和跳转到的其他域名不会自动放行。普通代理不允许访问内网、localhost 等地址。
- **Codex 内置 web search 目前关闭**。让 Codex 用命令行获取获准网站，与启用内置搜索工具是两回事。

放行后可以对 Codex 说：“用 curl 获取 https://example.com 的网页内容。”运行实例的实际规则以 `sb config <沙箱ID>` 为准，修改原 profile 不会自动更新已运行的实例。

## 常用管理命令

以下在 ArbiterOS TUI 中输入，`<沙箱ID>` 从 `sb list` 获取：

```text
sb list
sb config <沙箱ID>
sb set <沙箱ID> cpus=1 memory_mb=2048 pids=256
sb set <沙箱ID> allowed_hosts=[]
sb stop <沙箱ID>
```

`set` 不重启 agent；`stop` 会结束对应 agent 并删除其容器，但保留项目文件。旧版 broker 实例没有网络热修改接口，只能热改资源上限，`config` 会标明支持范围。

## 后续计划

1. **block 与沙箱联动**：为明确的工具行为逐项建立映射。policy 拒绝后，对对应实例加临时限制；没有映射时只执行原有 policy 处理，不额外暂停沙箱。
2. **明确限制的生命周期**：保留用户设定的基础限制；block 新增的临时限制按约定持续到该 agent 的下一次 LLM request，到时解除。恢复不能误删基础限制。
3. **补齐动态文件控制**：计划评估 FUSE 等受控文件系统，让文件读写、删除、重命名等操作经过可更新的规则。目标是在 agent 会话不中断的前提下调整路径权限，同时处理已打开文件、链接和缓存等边界。
4. **逐步适配更多 policy 和工具**：继续补齐 Codex 工具及执行结果解析，让 policy 能检查真实参数；区分敏感内容脱敏、禁止工具执行、网络撤权、文件保护，并为每类联动增加回归测试和审计。

这些是开发计划，不代表目前已经自动执行。详细实现与边界见 [沙箱完整说明](managed_sandbox.md)。

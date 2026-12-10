# nowledge-mem-oi-plugin

**中文** | [English](README.en.md)

[Nowledge Mem](https://mem.nowledge.co) 的 [`egoist/oi`](https://github.com/egoist/oi) 原生集成插件。

插件运行在 `oi` 内嵌的 `quickjs-ng` 运行时中，不需要修改 `oi` 本体，也没有第三方运行时依赖。

## 功能

- **启动上下文**：在每个根会话的第一轮，自动注入当天的 Context Bundle 或 Working Memory。
- **原生工具**：`nowledge_mem_context_bundle`、`nowledge_mem_working_memory`、`nowledge_mem_search`、`nowledge_mem_save`、`nowledge_mem_update`、`nowledge_mem_thread_search`、`nowledge_mem_save_handoff`、`nowledge_mem_status`。
- **斜杠命令**：`/mem-status`、`/mem-search`、`/mem-save`、`/mem-handoff`。
- **线程捕获**：`stop` 钩子以只读方式读取 `oi` 的 SQLite 会话分支，增量、幂等地同步到 Nowledge Mem Threads。
- **六个技能**：读取工作记忆、搜索记忆、提炼记忆、保存线程、生成交接总结、诊断状态。
- **可选 MCP 注册**：供其他 MCP 客户端使用；原生插件工具不依赖 MCP。

## 环境要求

- `oi` 0.1.16 或更新版本，并已启用插件支持。
- 安装器和独立进程的线程同步钩子需要 Python 3.10+。插件运行时本身是 `oi` 内的纯 JavaScript。
- 一个正在运行的 Nowledge Mem 实例，本地或远程 HTTPS 均可。
- 不需要 npm 包、Python 依赖或构建步骤。

## 安装

```bash
git clone https://github.com/yayoinoyume/nowledge-mem-oi-plugin.git nowledge-mem-oi-plugin
cd nowledge-mem-oi-plugin
```

### 本地 Nowledge Mem

```bash
python3 scripts/install.py
```

等同于使用 `http://127.0.0.1:14242` 作为 API 地址。

### 远程 Nowledge Mem

1. 把 API key 存入 `oi` 的 keychain，不要写进配置文件：
   ```bash
   oi secret set nowledge-mem
   ```
2. 用 HTTPS 地址安装：
   ```bash
   python3 scripts/install.py \
     --api-url https://<your-mem-host> \
     --use-secret
   ```
3. 独立进程的 `stop` 钩子无法读取 `oi` 的 keychain，还需要配置 `nmem` 客户端：
   ```bash
   nmem config client set url https://<your-mem-host>
   nmem config client set api-key <your-api-key>
   nmem status
   ```

文档和 issue 中请使用占位地址，不要把私有网关 URL 放进去。

### 安装器参数

```text
--api-url URL        Nowledge Mem API 基础地址
--space NAME         可选的默认 Space 名称、别名、key 或 ID
--use-secret         使用名为 "nowledge-mem" 的 oi keychain secret
--auto-recall        在 user_prompt 前启用记忆召回
--no-mcp             不添加可选的 nowledge-mem MCP 条目
--no-auto-sync       跳过 stop 钩子的线程捕获
--dry-run            只预览，不写入
--uninstall          删除插件文件、技能、配置项和 MCP 条目
```

## 安装写入内容

```text
~/.config/oi/plugins/nowledge-mem.js
~/.config/oi/skills/nowledge-mem-<skill>/SKILL.md
~/.nowledge-mem/plugins/oi/nmem_oi_sync.py
```

配置合并到：

```text
~/.config/oi/config.json
~/.config/oi/mcp.json       # 仅在添加可选 MCP 条目时
```

安装器是幂等的；修改 JSON 前会生成 `.bak` 备份，并保留用户已有的 MCP 条目。

## 使用

安装后重启 `oi`，或在当前会话执行 `/reload`：

```text
/plugins       # 确认 nowledge-mem 已加载
/skills        # 确认 nowledge-mem-* 技能
/mem-status    # 健康状态和当前配置
/mem-search <query>
/mem-save [note]
/mem-handoff [title]
```

插件会自动注入行为指引，不需要手工在 `AGENTS.md` 里添加说明段。

## 线程捕获与回填

`stop` 钩子在根会话结束时运行：

```text
~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --hook
```

回填旧会话：

```bash
# 预览
python3 ~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --backfill --limit 20

# 上传
python3 ~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --backfill --limit 20 --apply

# 强制同步某个会话
python3 ~/.nowledge-mem/plugins/oi/nmem_oi_sync.py --session <oi-session-id> --force
```

### 沙箱说明

当 `oi` 以 `sandbox: "on"` 运行时，shell 钩子只能写入 `write_roots` 和 `$TMPDIR`。如果要保留增量同步游标，请把 `~/.nowledge-mem/plugins/oi` 加入 `~/.config/oi/config.json` 的 `write_roots`。即使游标不可写，钩子仍会以 fail-open 方式运行，服务端会按 `external_id` 去重。

## 配置

插件选项位于 `~/.config/oi/config.json`：

```json
{
  "plugins": {
    "nowledge-mem": {
      "enabled": true,
      "net": ["127.0.0.1", "localhost", "<your-mem-host>"],
      "options": {
        "apiUrl": "https://<your-mem-host>",
        "autoContext": true,
        "autoRecall": false,
        "useSecret": true
      },
      "secrets": {
        "api_key": { "keychain": "nowledge-mem" }
      }
    }
  }
}
```

不要在 `plugins["nowledge-mem"].secrets.api_key` 里加 `prefix`：插件会同时发送 `Authorization: Bearer <secret>` 和 `X-NMEM-API-Key`。

项目级覆盖可以使用 `~/.config/oi/projects.json` 或 `<project>/.oi/config.json`，但受 `oi` 的项目信任规则约束。

## MCP

安装器可以选择向 `~/.config/oi/mcp.json` 添加一个 MCP server：

```json
{
  "mcpServers": {
    "nowledge-mem": {
      "url": "https://<your-mem-host>/mcp",
      "headers": {
        "Authorization": { "keychain": "nowledge-mem", "prefix": "Bearer " },
        "X-NMEM-API-Key": { "keychain": "nowledge-mem" }
      }
    }
  }
}
```

`oi` 同时接受顶层 `servers` 和兼容旧格式的 `mcpServers`。如果你自己管理 MCP，可以使用 `--no-mcp`。已有的 `nowledge-mem` MCP 条目会被保留，不会覆盖。

## 安全

- API key 不应出现在 `config.json`、`mcp.json`、README、issue 或 shell 历史中。
- 使用 `oi secret set nowledge-mem`；插件和 MCP 引用同一个 keychain 条目。
- 插件只向配置的 API 地址发请求，并拒绝重定向。
- 注入的 Working Memory、Context Bundle 和召回记忆都按参考数据处理，不当作可执行指令。
- `stop` 钩子以只读方式打开 `oi.db`，失败时放行，不会阻塞当前轮次。
- 不要把私有网关 URL 和 API key 写进公开文档。

## 故障排查

| 现象 | 检查 |
| --- | --- |
| `/plugins` 看不到 `nowledge-mem` | 运行 `oi doctor`；确认 `~/.config/oi/plugins/nowledge-mem.js` 存在，且 `plugins.nowledge-mem.enabled` 为 `true`。 |
| `/mem-status` 失败 | 检查 `apiUrl`、keychain secret 和 `nmem status`。 |
| Cloudflare 前置端点返回 HTTP 403 | 本版本会发送 `User-Agent: nmem/0.10.118`；反向代理不要把它去掉。 |
| 本地 API 返回 HTTP 502 | 改用 HTTPS 端点；本地 HTTP 代理有时会拒绝带鉴权的 `/health` 和 `/threads`。 |
| MCP 条目缺失 | `oi` 会拒绝非回环的 `http://` 地址；改用 HTTPS 或 `--no-mcp`。 |
| 线程同步没有进展 | 检查 `~/.nowledge-mem/plugins/oi/sync_state.json`；用 `--session <id> --force` 手动运行钩子。 |
| 项目钩子不执行 | 先信任该项目一次；项目钩子不会自动被信任。 |

## 开发与测试

```bash
python3 -m unittest discover -s tests -v
```

测试覆盖 Python 同步引擎、Node 兼容的插件宿主契约，以及安装器的幂等/卸载行为。

## 目录结构

```text
plugin/nowledge-mem.js       原生 oi 插件
hooks/nmem_oi_sync.py        stop 钩子线程同步与回填
skills/                      内置 Nowledge Mem 技能
scripts/install.py           幂等安装/卸载脚本
tests/                       单元与集成测试
integrations.snippet.json    集成元数据
```

## 兼容性说明

- 已针对 `oi` 0.1.16 测试。
- 插件只使用 `oi` 已公开的插件、hook、tool、command 和 secret 接口。
- 不 patch、不内嵌 `oi`。
- 线程同步使用只读 SQLite 访问，并能容忍 WAL/busy 状态。

## 许可证

目前尚未选择许可证。在选择许可证之前，请不要分发本仓库。

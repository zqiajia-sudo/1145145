# 1145145

AI 协作开发仓库，内置 `doc/` 详细开发日志、跨工具交接文档与多 Agent 审计规范，方便随时切换不同 AI 工具接着干活并进行多 Agent 审计。

## 目录结构

```text
.
├── AGENTS.md              # AI 协作、开发日志与多 Agent 审计规范（所有 AI 工具先读此文件）
├── README.md              # 仓库说明与使用导航
├── doc/
│   ├── devlog.md          # 详细开发日志（按时间倒序或顺序记录每次变更与决策）
│   └── handoff.md         # 跨工具 / 多 Agent 交接文档（记录当前状态、待办与风险）
└── 汽车网页小游戏/         # 画质优先优化 + 护栏碰撞修复版
    ├── 汽车网页小游戏.html # 单文件 3D 游戏
    ├── tracks_data.js     # 赛道数据
    ├── lan_server.py      # 零依赖 Python 3 局域网联机服务器
    ├── 联机说明.txt        # 局域网联机使用说明
    └── 优化说明.txt        # 本版优化与验证说明
```

## 使用方式

1. **开始新任务前**：让 AI 先阅读 [`AGENTS.md`](./AGENTS.md)、[`doc/handoff.md`](./doc/handoff.md) 和 [`doc/devlog.md`](./doc/devlog.md) 的最新记录。
2. **开发过程中**：要求 AI 将改动文件、关键决策、命令与验证结果详细写入 `doc/devlog.md`。
3. **切换工具或收尾前**：更新 `doc/handoff.md`，方便下一个 AI 工具或审计 Agent 直接接手。

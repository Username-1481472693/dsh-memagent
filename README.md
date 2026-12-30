# dsh-memagent · 大肥鱼的记忆

给 [DeepSeek Harness](https://github.com/deepseek-ai) 的助手一套**会成长的长期记忆**：
每轮把记忆、情绪、目标、内省注入上下文，每轮回写，夜间整理成记忆树，必要时主动开口。

底层是纯 **Python + SQLite** 的记忆引擎。不依赖向量库、不调用外部记忆服务、不写入任何云端。

> 不需要显卡、不需要向量数据库、不需要另外申请 API Key。

---

## 从这里开始

装好插件并重启 DSH 后，打开左侧栏的 **「大肥鱼记忆」** 页面——所有配置、状态、整理节奏、存储位置、引擎参数都在可视化界面里，改动即时生效、可回退，不再需要阅读命令行文档。

记忆数据在 `%USERPROFILE%\.dsh\dafeiyu\`（Windows）或 `~/.dsh/dafeiyu/`（其他系统）：

- `mem.db` —— 记忆本体（拷走这一个文件就能搬家）
- `backups/` —— 每日快照与归档 zip
- `sleep-keywords.txt` —— 说哪些词会触发整理（首次运行自动生成，直接编辑即可）
- `settings.json` —— 插件页写入的运行时设置

升级或重装插件都不会丢记忆——数据刻意不放在安装目录里。

---

## 一分钟上手

1. **记忆在** `%USERPROFILE%\.dsh\dafeiyu\`（Windows）或 `~/.dsh/dafeiyu/`（其他系统）
2. **要她整理记忆**：跟她说「睡觉」「晚安」「睡了」「去睡」任意一个，或等她空闲 / 到点自动整理
3. **要改设置**：打开 DSH 左侧栏的「大肥鱼记忆」页面
4. **要改触发词**：在页面「整理节奏」里改，或直接编辑同目录下的 `sleep-keywords.txt`，保存即生效

---

## 安装

尚未发布到 npm，请直接从 GitHub 源码安装：

```sh
dsh plugin --profile <你的profile> add github:Username-1481472693/dsh-memagent
```

桌面端的 profile 由应用自己的插件管理器管理，请在应用内 **插件** 页操作：使用社区市场 `dshmarket` 时搜索 `dsh-memagent` 即可找到，或按你所装版本的说明添加同一个 GitHub 源。装完重启 DSH。

装完在 Plugins 里能看到 `dafeiyu` 一行就算成功。
需要 **Python 3.10+**（Windows 上找不到会自动用 DSH 自带的运行时）。

---

## 更新记录

### 0.1.4

- **语义检索（可选，默认关闭）**：插件页「常用开关」上方新增「语义检索」卡，四档可切——关闭 / DSH 模型服务 / OpenAI 兼容端点 / 本地模型。
  - 本地模型：点「一键配置本地模型」，自动安装 `fastembed`、下载模型（HuggingFace 直连不通时自动改用 hf-mirror）并自检通过后启用。
  - 已经在本机跑了 Ollama / LM Studio / llama.cpp / vLLM 等：在「OpenAI 兼容端点」档点「扫描本机」，选一个疑似 embedding 模型即填入地址与模型名，保存即可连接。
  - DSH 模型服务：DSH 自己的模型服务目前没有 embedding 接口，该档默认是占位并说明原因；可开启「用当前模型给候选记忆打分」作为替代（不产生向量，改用模型给候选记忆打相关分）。
  - 「语义权重」（默认 0）调大后，语义信号才作为第 3 路召回信号参与融合；权重为 0 时行为与 0.1.3 一致。该行带「AI 可自行调整」开关（默认关）。
- **存储与性能**：价值通道候选预筛（`value_base`）、抑制边枚举去掉 O(N²)、短命令走常驻 Python worker（可关）、日志/情绪历史/已消费对话每日保洁。
- **安全**：CLI `import --mode replace` 需 `--yes`（交互终端需输入 YES），清表前自动备份当前库（失败即中止），新增 `--dry-run`；`import` 层级由测试保证无循环依赖。
- **测试**：15 个测试文件（新增 embed / import-graph / import-guard / housekeeping-value / worker）。

### 0.1.3

- 插件页可视化配置（左侧栏「大肥鱼记忆」入口）、整理触发器（关键词 / 空闲 / 定时）、AI 自调参数白名单与逐项开关/锁、`fish_admin` 管理工具、混合检索（BM25 / 价值 / turns 三通道 RRF，schema v10）。

---

## 卸载

在 Plugins 里关掉或移除即可。**卸载不会删记忆**，数据目录还在，留着备份或以后重新装上接着用。

## 许可

MIT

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

## 卸载

在 Plugins 里关掉或移除即可。**卸载不会删记忆**，数据目录还在，留着备份或以后重新装上接着用。

## 许可

MIT

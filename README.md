# dsh-memagent · 大肥鱼的记忆

给 [DeepSeek Harness](https://github.com/deepseek-ai) 的助手一套**会成长的长期记忆**：
每轮把记忆、情绪、目标、内省注入上下文，每轮回写，夜间整理成记忆树，必要时主动开口。

底层是纯 **Python + SQLite** 的记忆引擎。不依赖向量库、不调用外部记忆服务、不写入任何云端。

> 不需要显卡、不需要向量数据库、不需要另外申请 API Key。

---

## 文档在哪

| 文档 | 给谁看 | 内容 |
|---|---|---|
| **[使用说明](./使用说明.md)** | **普通用户**（先看这个） | 她能做什么、记忆存在哪、哪些能改、怎么改、常见问题 |
| [开发者文档](./开发者文档.md) | 开发者 / AI | 配置项全表、两种运行形态、备份机制、Python CLI、发布检查 |

---

## 一分钟上手

装好之后：

1. **记忆在** `%USERPROFILE%\.dsh\dafeiyu\`（Windows）或 `~/.dsh/dafeiyu/`（其他系统）
2. **要她整理记忆**：跟她说「睡觉」「晚安」「睡了」「去睡」任意一个
3. **改触发词**：编辑同目录下的 `sleep-keywords.txt`，一行一个词，保存即生效，不用重启

升级或重装插件都不会丢记忆——数据刻意不放在安装目录里。

---

## 安装

```sh
dsh plugin --profile <你的profile> add dsh-memagent
```

桌面端在 **Plugins → Add plugin** 里填 `dsh-memagent`，重启 DSH。

装完在 Plugins 里能看到 `dafeiyu` 一行就算成功。
需要 **Python 3.10+**（Windows 上找不到会自动用 DSH 自带的运行时）。

## 卸载

在 Plugins 里关掉或移除即可。**卸载不会删记忆**，数据目录还在，留着备份或以后重新装上接着用。

## 许可

MIT

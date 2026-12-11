# visual-bookmarks

让 AI 帮你整理浏览器书签：先看你平时真正用什么网站，再设计一套一眼能找到的顶栏，给你看过预览，点头后才同步进浏览器。

> An AI agent skill that tidies browser bookmarks: it looks at what you actually use, designs a visual toolbar, shows you a preview, and syncs to Firefox / Chrome only after you approve. Docs are in Chinese.

- **只改一个文件**：所有书签写在一份 `书签.md` 里，改它就等于改全部浏览器。
- **不会悄悄丢书签**：碰到拿不准的书签会停下来问；每次写浏览器前自动备份，反悔能恢复。
- **默认不看隐私**：给 AI 看的报告里没有邮箱、具体访问页面和网址参数，历史只到域名。
- **零依赖**：只要有 Python 3.8 以上，不用装别的。

> ⚠️ **目前只在 macOS 的 Firefox 和 Chrome 上实测过。** Windows、Linux、Edge、Brave 的代码写了但没测过；Chrome 登录账号后，云端会不会把旧书签合并回来也没测过。第一次用，先自己导出一份书签。

## 怎么用

1. 把这个文件夹放进你的 AI 工具的技能目录：

   | 工具 | 位置 |
   |---|---|
   | Claude Code | `~/.claude/skills/visual-bookmarks` |
   | Codex | `~/.codex/skills/visual-bookmarks` |
   | Antigravity (Gemini) | `~/.gemini/config/skills/visual-bookmarks` |

2. 对它说：

   > 用 visual-bookmarks 帮我整理书签，先出方案和预览给我看，我确认后再同步。

没有技能目录的工具，直接让它「先完整阅读 `SKILL.md`，按里面的流程做」也行。

## 帮家人整理

先征得本人同意。装好 Python（Windows 在应用商店搜 Python 3），把文件夹拷过去，然后说：

> 请完整阅读 visual-bookmarks 里的 SKILL.md，帮这台电脑的主人整理书签。目录用直观的中文，先出方案和预览，确认后再同步。

电脑上有好几个浏览器资料时，它会先问要管哪几个，没选的不碰。

## 反悔

```bash
python3 scripts/bookmarks_engine.py backups --dir <工作目录>              # 看有哪些备份
python3 scripts/bookmarks_engine.py restore --dir <工作目录> --restart    # 恢复到最近一次同步前
```

恢复只管浏览器；要一直保持那样，把备份里的 `书签.md` 也换回来。

## 隐私

- 引擎全在本机运行，不上传任何东西。例外是 `check` 命令：它会逐个访问你的书签，看网址还能不能打开。
- `scan_report.json`（体检报告）会被你的 AI 读到。它默认隐去资料名、邮箱、具体页面和网址参数，但**书签标题和常去的域名会留着**。不想让它看历史就加 `--no-history`，用完请删掉。
- 同步时如果有书签要你决定去留，会在屏幕上列出完整网址，你的 AI 也看得到。
- `backup/` 里是完整书签，别上传。

## 文件

| 文件 | 用途 |
|---|---|
| `SKILL.md` | 给 AI 读的规矩和流程 |
| `scripts/bookmarks_engine.py` | 引擎 |
| `references/visual-architecture.md` | 命名规范和两个虚构样例 |
| `tests/test_engine.py` | 测试，只用假资料：`python3 -I tests/test_engine.py` |

## 致谢

- 顶栏布局的想法来自[奔跑中的奶酪（RunningCheese）](https://www.runningcheese.com/)。本项目没有使用其代码或书签包，也与其无关。
- 分割线借用了 [separator.mayastudios.com](https://separator.mayastudios.com/) 的网址，点到会打开那个网站。

## 许可证

[MIT](LICENSE)

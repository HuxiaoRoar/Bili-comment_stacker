<div align="center">

<img src="assets/bili-tv.svg" width="72" alt="粉色小电视">

# B站评论盖楼小助手

自动识别评论楼层，定时发布下一楼。支持多个视频同时打卡，每个任务都能单独设置间隔和上限。

**[⬇️ 下载 Windows 64 位版](https://github.com/HuxiaoRoar/Bili-comment_stacker/releases/latest/download/BiliCommentStacker.exe)** · [查看所有版本](https://github.com/HuxiaoRoar/Bili-comment_stacker/releases) · [AGPL-3.0](LICENSE)

</div>

## 🚀 快速上手

下载后双击 `BiliCommentStacker.exe` 即可运行，无需安装 Python。

1. **登录账号**　粘贴 B 站 Cookie，点击 **检查登录**，核对昵称和 UID。
2. **预览评论**　输入 BV 号，点击 **获取模板**，再点 **检查模板**，在运行记录里预览下一楼。
3. **添加任务**　设置间隔和楼层上限，点击 **添加任务**。换个 BV 号即可继续添加，Cookie 可以复用。
4. **开始盖楼**　选中一个或多个任务，点击 **启动任务**。程序会立即执行第一轮，之后按各自的间隔运行。

![软件界面示例：上方填写视频和评论模板，中间管理任务，下方查看运行记录](assets/1.png)

## 📝 评论模板

**获取模板** 会比较最近 10 条评论，尝试找出变化的楼层。也可以直接粘贴多行评论，把要递增的楼层替换为一个 `数字` 占位符。

```text
唤炽心无双【数字/1000】秋同所向
一弦一调唤知己 山海风流鸣笙簧
乐鸣东方！ (已完成1/712轮)
```

如果最新评论中匹配到的最高楼层是 757，下一条就会写成 `【758/1000】`，其余内容保持原样。没有匹配时会跳过本轮。任务在达到 **楼层上限** 后停止，记得把上限填在对应的输入框里。

## ⏱️ 定时与存档

- **执行间隔** 默认为 24 小时，最短 1 小时。点击 **立刻执行** 可跳过等待，执行后重新计时。
- **定时运行** 期间请保持程序开启。重新打开后会恢复表单、任务和最近的运行记录，选中任务即可重新启动。
- **本地存档** 保存在 EXE 旁边。`stacker_state.json` 包含任务和明文 Cookie，`comment_record.log` 保存运行记录。更新时关闭程序，只替换 EXE 即可。

<details>
<summary>🍪 如何获取 Cookie？</summary>

在浏览器中登录 B 站并打开视频页。按 F12，切换到「网络」并刷新页面。选择发往 `api.bilibili.com` 的请求，从「请求标头」中复制 `Cookie` 的值，整段粘贴到软件里。

也可以逐行填写。发布需要前两项，第三项可选。

```text
SESSDATA=你的实际值
bili_jct=你的实际值
buvid3=你的实际值
```

</details>

<details>
<summary>🛠️ 从源码运行</summary>

在 Windows 上安装 64 位 Python 3.12，下载并解压源码，在项目根目录打开 PowerShell，执行以下命令。

```powershell
python -m pip install -r requirements.txt
python stacker_gui.py
```

</details>

## ⚠️ 注意事项

1. 频繁的自动化评论会触发B站的风控机制（如禁言、封号、评论仅自己可见）,也不利于社区风气。请合理设置 INTERVAL_HOURS（建议不要低于 24 小时）。
2. 遵守社区规则：请确保发送的评论内容符合 Bilibili 社区规范，避免发送垃圾广告或恶意刷屏。
3. 注意保护 Cookie 隐私。

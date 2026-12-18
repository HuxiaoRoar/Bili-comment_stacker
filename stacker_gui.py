import ctypes
import json
import os
import queue
import re
import shutil
import sys
import threading
import tkinter as tk
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import messagebox, ttk
from tkinter.font import nametofont
from tkinter.scrolledtext import ScrolledText

import requests


API = "https://api.bilibili.com"
ICON_PATH = Path(__file__).with_name("assets") / "bili-tv.ico"
DATA_DIR = Path(sys.executable if getattr(sys, "frozen", False) else __file__).resolve().parent
STATE_PATH = DATA_DIR / "stacker_state.json"
LOG_PATH = DATA_DIR / "comment_record.log"
LEGACY_LOG_PATH = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "BiliCommentStacker" / "comment_record.txt"
INTERVALS = (1, 2, 3, 6, 12, 24, 48, 72, 168)


def normalize_lines(message):
    return re.sub(r"[^\S\n]+", " ", message.replace("\r\n", "\n").replace("\r", "\n")).strip()


def compile_template(template):
    if template.count("数字") != 1:
        raise ValueError("评论模板中需要有且只有一个「数字」占位符。")
    prefix, suffix = normalize_lines(template).split("数字")
    return re.compile(re.escape(prefix) + r"([0-9]+)" + re.escape(suffix))


def find_progress(pattern, comments):
    return max(
        (int(match[1]) for comment in comments
         for match in pattern.finditer(normalize_lines(comment))),
        default=None,
    )


def infer_template(comments):
    groups = {}
    for comment in comments:
        parts = tuple(re.split(r"[0-9]+", normalize_lines(comment)))
        groups.setdefault(parts, []).append(comment)

    best = None
    support = 1
    for group in groups.values():
        if len(group) <= support:
            continue
        numbers = [re.findall(r"[0-9]+", comment) for comment in group]
        varying = [index for index, column in enumerate(zip(*numbers)) if len(set(column)) > 1]
        if len(varying) == 1:
            match = list(re.finditer(r"[0-9]+", group[0]))[varying[0]]
            best = group[0][:match.start()] + "数字" + group[0][match.end():]
            support = len(group)
    return best


def read_cookie(value, *, for_post=True):
    value = value.strip()
    if value.lower().startswith("cookie:"):
        value = value[7:].strip()
    cookies = {}
    for item in re.split(r"[;\r\n]+", value):
        if not item.strip():
            continue
        name, equals, content = item.partition("=")
        name, content = name.strip(), content.strip()
        if len(content) >= 2 and content[0] in "\"'" and content[0] == content[-1]:
            content = content[1:-1]
        if not equals or not re.fullmatch(r"[A-Za-z0-9_.-]+", name) or not re.fullmatch(r"[\x21-\x7e]*", content):
            raise ValueError("Cookie 格式有误。请粘贴完整请求头，或每行填写一组 名称=值。")
        cookies[name] = content
    if not cookies.get("SESSDATA"):
        raise ValueError("Cookie 必须包含 SESSDATA。")
    if for_post and not cookies.get("bili_jct"):
        raise ValueError("Cookie 必须包含 SESSDATA 和 bili_jct。")
    header = "; ".join(f"{name}={content}" for name, content in cookies.items())
    return header, cookies.get("bili_jct", "")


class BiliError(Exception):
    pass


class BiliClient:
    def __init__(self, session, bvid, cookie):
        self.session = session
        session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
            "Referer": f"https://www.bilibili.com/video/{bvid}/" if bvid else "https://www.bilibili.com/",
            "Accept": "application/json, text/plain, */*",
        })
        self.csrf = ""
        if cookie:
            session.headers["Cookie"], self.csrf = cookie

    def request(self, action, method, path, *, accepted_codes=(0,), **kwargs):
        try:
            response = self.session.request(method, API + path, timeout=15, **kwargs)
            response.raise_for_status()
            result = response.json()
        except requests.HTTPError as exc:
            if exc.response.status_code == 412:
                raise BiliError(f"{action}被 B 站拒绝（HTTP 412）。"
                                "请在浏览器打开该视频确认可访问，使用当前登录会话的完整 Cookie 后再试。") from None
            raise BiliError(f"{action}失败（HTTP {exc.response.status_code}）") from None
        except (requests.RequestException, ValueError) as exc:
            raise BiliError(f"{action}失败（{type(exc).__name__}）") from None
        if result.get("code") not in accepted_codes:
            raise BiliError(f"{action}失败（{result.get('code')}）：{result.get('message')}")
        return result.get("data") or {}

    def login_status(self):
        return self.request("检查登录", "GET", "/x/web-interface/nav", accepted_codes=(0, -101))

    def video(self, bvid):
        data = self.request("获取视频", "GET", "/x/web-interface/view", params={"bvid": bvid})
        return data["aid"], data["title"]

    def latest(self, aid):
        data = self.request("获取最新评论", "GET", "/x/v2/reply/main",
                            params={"type": 1, "oid": aid, "mode": 2})
        return [reply["content"]["message"] for reply in data.get("replies") or []]

    def post(self, aid, message):
        self.request("发送评论", "POST", "/x/v2/reply/add",
                     headers={"Origin": "https://www.bilibili.com"}, data={
            "type": 1, "oid": aid, "message": message, "plat": 1, "csrf": self.csrf,
        })


@dataclass
class Inspection:
    bvid: str
    detail: str
    template: str | None = None


@dataclass
class LoginCheck:
    detail: str


@dataclass
class Task:
    bvid: str
    template: str
    hours: int
    limit: int
    pattern: re.Pattern
    stop: threading.Event = field(default_factory=threading.Event)
    schedule: threading.Condition = field(default_factory=threading.Condition)
    waiting: bool = False
    active: bool = False
    last_sent: int | None = None

    def request_stop(self):
        with self.schedule:
            self.stop.set()
            self.schedule.notify()


def run_task(task, cookie, report):
    with requests.Session() as session:
        client = BiliClient(session, task.bvid, cookie)
        aid = None
        delay = task.hours * 3600
        while not task.stop.is_set():
            report("正在检查", "")
            try:
                if aid is None:
                    aid, title = client.video(task.bvid)
                    report("正在检查", f"已获取视频《{title}》")
                progress = find_progress(task.pattern, client.latest(aid))
                if task.stop.is_set():
                    break
                if progress is None:
                    report("等待下轮", "最新评论里没有匹配的进度，本轮跳过。")
                elif progress >= task.limit:
                    report("已完成", f"当前进度 {progress}，已达到上限 {task.limit}。")
                    return "已完成"
                elif task.last_sent is not None and progress < task.last_sent:
                    report("等待下轮", f"最新评论尚未看到已发布的 {task.last_sent} 楼，本轮跳过。")
                else:
                    next_number = progress + 1
                    message = task.template.replace("数字", str(next_number))
                    client.post(aid, message)
                    task.last_sent = next_number
                    report("发布成功", f"已发布 {next_number} 楼\n{message}")
                    if next_number == task.limit:
                        return "已完成"
            except BiliError as exc:
                report("请求失败", str(exc))
            with task.schedule:
                if task.stop.is_set():
                    break
                next_time = datetime.now() + timedelta(seconds=delay)
                task.waiting = True
                report(f"下次 {next_time:%m-%d %H:%M}", "")
                task.schedule.wait_for(lambda: task.stop.is_set() or not task.waiting, timeout=delay)
                task.waiting = False
    return "已停止"


class App:
    def __init__(self, root):
        self.root = root
        self.events = queue.Queue()
        self.tasks = {}
        self.next_id = 0
        self.checking = False
        self.checking_login = False
        self.closing = False
        self.cache_dirty = False
        self.save_job = None
        self.inputs = {name: tk.StringVar(root, value=value)
                       for name, value in (("bvid", ""), ("hours", "24"), ("limit", "1000"))}
        root.title("B 站评论盖楼小助手")
        root.iconbitmap(str(ICON_PATH))
        scale = root.winfo_fpixels("1i") / 96
        screen_width, screen_height = root.winfo_screenwidth(), root.winfo_screenheight()
        width = min(round(900 * scale), round(screen_width * 0.94))
        height = min(round(760 * scale), round(screen_height * 0.9))
        root.geometry(f"{width}x{height}")
        root.minsize(min(width, round(740 * scale)), min(height, round(620 * scale)))
        root.protocol("WM_DELETE_WINDOW", self.close)
        ttk.Style(root).configure("Treeview", rowheight=nametofont("TkDefaultFont").metrics("linespace")
                                  + round(6 * scale))

        page = ttk.Frame(root, padding=18)
        page.pack(fill="both", expand=True)
        page.columnconfigure(0, weight=1)
        page.rowconfigure(2, weight=2)
        page.rowconfigure(3, weight=1)
        ttk.Label(page, text="B 站评论盖楼小助手", font=("Microsoft YaHei UI", 17, "bold")).grid(
            row=0, column=0, sticky="w", pady=(0, 12))

        form = ttk.LabelFrame(page, text="新建任务", padding=12)
        form.grid(row=1, column=0, sticky="ew", pady=(0, 10))
        form.columnconfigure(1, weight=1)
        ttk.Label(form, text="BV 号").grid(row=0, column=0, sticky="w", padx=(0, 12))
        self.bvid = ttk.Entry(form, textvariable=self.inputs["bvid"])
        self.bvid.grid(row=0, column=1, sticky="ew")
        ttk.Label(form, text="B 站 Cookie\n可粘贴整段或逐行填写", justify="left").grid(
            row=1, column=0, sticky="nw", pady=6)
        self.cookie = ScrolledText(form, height=3, wrap="char", font=("Microsoft YaHei UI", 10))
        self.cookie.grid(row=1, column=1, sticky="ew", pady=6)
        ttk.Label(form, text="评论模板\n用「数字」替换楼层", justify="left").grid(
            row=2, column=0, sticky="nw")
        self.template = ScrolledText(form, height=5, wrap="word", font=("Microsoft YaHei UI", 10))
        self.template.grid(row=2, column=1, sticky="ew")

        options = ttk.Frame(form)
        options.grid(row=3, column=1, sticky="ew", pady=(8, 0))
        ttk.Label(options, text="间隔（小时）").pack(side="left")
        self.hours = ttk.Combobox(options, values=INTERVALS, textvariable=self.inputs["hours"],
                                  width=5, state="readonly")
        self.hours.pack(side="left", padx=(6, 18))
        ttk.Label(options, text="楼层上限").pack(side="left")
        self.limit = ttk.Entry(options, width=8, textvariable=self.inputs["limit"])
        self.limit.pack(side="left", padx=6)
        actions = ttk.Frame(form)
        actions.grid(row=4, column=1, sticky="ew", pady=(8, 0))
        ttk.Button(actions, text="添加任务", command=self.add).pack(side="right")
        self.check_button = ttk.Button(actions, text="检查模板", command=self.check)
        self.check_button.pack(side="right", padx=8)
        self.fetch_button = ttk.Button(actions, text="获取模板", command=lambda: self.check(fetch=True))
        self.fetch_button.pack(side="right")
        self.login_button = ttk.Button(actions, text="检查登录", command=self.check_login)
        self.login_button.pack(side="right", padx=(0, 8))

        tasks = ttk.LabelFrame(page, text="任务列表", padding=10)
        tasks.grid(row=2, column=0, sticky="nsew", pady=(0, 10))
        columns = {"video": ("BV 号", 145), "hours": ("间隔", 75), "limit": ("上限", 65),
                   "template": ("评论模板", 280), "state": ("状态", 155)}
        self.table = ttk.Treeview(tasks, columns=list(columns), show="headings", selectmode="extended", height=5)
        for name, (caption, width) in columns.items():
            self.table.heading(name, text=caption)
            self.table.column(name, width=round(width * scale), stretch=name == "template")
        scrollbar = ttk.Scrollbar(tasks, orient="vertical", command=self.table.yview)
        self.table.configure(yscrollcommand=scrollbar.set)
        tasks.columnconfigure(0, weight=1)
        tasks.rowconfigure(0, weight=1)
        self.table.grid(row=0, column=0, sticky="nsew")
        scrollbar.grid(row=0, column=1, sticky="ns")
        buttons = ttk.Frame(tasks)
        buttons.grid(row=1, column=0, sticky="w", pady=(8, 0))
        for label, action in (("启动任务", self.start), ("停止任务", self.stop), ("移除任务", self.remove),
                              ("立刻执行", self.run_now)):
            ttk.Button(buttons, text=label, command=action).pack(side="left", padx=(0, 8))

        activity = ttk.LabelFrame(page, text="运行记录", padding=10)
        activity.grid(row=3, column=0, sticky="nsew")
        self.log = ScrolledText(activity, state="disabled", height=6, wrap="word",
                                font=("Microsoft YaHei UI", 10))
        self.log.pack(fill="both", expand=True)
        self.restore_cache()
        for variable in self.inputs.values():
            variable.trace_add("write", self.queue_save)
        for widget in (self.cookie, self.template):
            widget.edit_modified(False)
            widget.bind("<<Modified>>", self.text_changed)
        self.bvid.focus()
        root.after(100, self.drain_events)

    def restore_cache(self):
        try:
            if not LOG_PATH.exists() and LEGACY_LOG_PATH.is_file():
                shutil.copyfile(LEGACY_LOG_PATH, LOG_PATH)
            if LOG_PATH.is_file():
                with LOG_PATH.open("rb") as file:
                    end = file.seek(0, os.SEEK_END)
                    start = file.seek(max(0, end - 65536))
                    tail = file.read()
                if start:
                    tail = tail.partition(b"\n")[2]
                self.show_log(tail.decode("utf-8", errors="replace"))
        except OSError as exc:
            self.show_log(f"无法读取运行记录：{exc}\n")

        if not STATE_PATH.is_file():
            return
        try:
            state = json.loads(STATE_PATH.read_text(encoding="utf-8"))
            form = state["form"]
            for name, variable in self.inputs.items():
                if name in form:
                    variable.set(form[name])
            self.cookie.insert("1.0", form.get("cookie", ""))
            self.template.insert("1.0", form.get("template", ""))
            for saved in state["tasks"]:
                task = Task(saved["bvid"], saved["template"], saved["hours"], saved["limit"],
                            compile_template(saved["template"]), last_sent=saved.get("last_sent"))
                if (not re.fullmatch(r"BV[0-9A-Za-z]{10}", task.bvid)
                        or type(task.hours) is not int or task.hours not in INTERVALS
                        or type(task.limit) is not int or task.limit < 1
                        or (task.last_sent is not None and type(task.last_sent) is not int)):
                    raise ValueError("任务数据有误。")
                self.insert_task(task)
        except (OSError, KeyError, TypeError, ValueError) as exc:
            self.show_log(f"无法完整读取保存的表单和任务：{exc}\n")

    def text_changed(self, event):
        if event.widget.edit_modified():
            event.widget.edit_modified(False)
            self.queue_save()

    def queue_save(self, *_):
        self.cache_dirty = True
        if self.save_job is None:
            self.save_job = self.root.after(350, self.save_cache)

    def save_cache(self):
        if self.save_job is not None:
            self.root.after_cancel(self.save_job)
            self.save_job = None
        if not self.cache_dirty:
            return True
        form = {name: variable.get() for name, variable in self.inputs.items()}
        form["cookie"] = self.cookie.get("1.0", "end-1c")
        form["template"] = self.template.get("1.0", "end-1c")
        tasks = [{"bvid": task.bvid, "template": task.template, "hours": task.hours,
                  "limit": task.limit, "last_sent": task.last_sent} for task in self.tasks.values()]
        temporary = STATE_PATH.with_name(f".stacker_state.{os.getpid()}.tmp")
        try:
            temporary.write_text(json.dumps({"form": form, "tasks": tasks}, ensure_ascii=False, indent=2),
                                 encoding="utf-8")
            temporary.replace(STATE_PATH)
        except OSError as exc:
            self.show_log(f"无法保存表单和任务：{exc}\n")
            return False
        self.cache_dirty = False
        return True

    def video_id(self):
        bvid = self.bvid.get().strip()
        if not re.fullmatch(r"BV[0-9A-Za-z]{10}", bvid):
            raise ValueError("请输入完整的 BV 号，例如 BV1Y26wBcERw。")
        return bvid

    def form_template(self):
        template = self.template.get("1.0", "end-1c").strip()
        return self.video_id(), template, compile_template(template)

    def cookie_text(self):
        return self.cookie.get("1.0", "end-1c").strip()

    def check_login(self):
        cookie_text = self.cookie_text()
        if not cookie_text:
            messagebox.showinfo("检查登录", "当前未填写 Cookie。", parent=self.root)
            return
        try:
            cookie = read_cookie(cookie_text, for_post=False)
        except ValueError as exc:
            messagebox.showerror("检查登录", str(exc), parent=self.root)
            return
        self.checking_login = True
        self.login_button.state(["disabled"])
        threading.Thread(target=self.inspect_login, args=(cookie,), daemon=True).start()

    def inspect_login(self, cookie):
        try:
            with requests.Session() as session:
                account = BiliClient(session, None, cookie).login_status()
            if account.get("isLogin"):
                detail = f"已登录\n账号：{account['uname']}\nUID：{account['mid']}"
            else:
                detail = "B 站返回未登录。请确认 Cookie 有效。"
        except (BiliError, KeyError, TypeError) as exc:
            detail = f"无法确认登录状态。{exc}"
        self.events.put(LoginCheck(detail))

    def add(self):
        try:
            bvid, template, pattern = self.form_template()
            hours = int(self.hours.get())
            if not self.limit.get().isascii() or not self.limit.get().isdecimal():
                raise ValueError("楼层上限请填正整数。")
            limit = int(self.limit.get())
            if limit < 1:
                raise ValueError("楼层上限请填正整数。")
            if any(task.bvid == bvid and task.pattern == pattern for task in self.tasks.values()):
                raise ValueError("这个视频已添加相同模板的任务。")
        except ValueError as exc:
            messagebox.showerror("无法添加任务", str(exc), parent=self.root)
            return
        task_id = self.insert_task(Task(bvid, template, hours, limit, pattern))
        self.table.selection_set(task_id)
        self.table.see(task_id)
        self.queue_save()

    def insert_task(self, task):
        self.next_id += 1
        task_id = str(self.next_id)
        self.tasks[task_id] = task
        state = "已完成" if task.last_sent is not None and task.last_sent >= task.limit else "待启动"
        self.table.insert("", "end", iid=task_id,
                          values=(task.bvid, f"{task.hours} 小时", task.limit,
                                  task.template.replace("\n", " "), state))
        return task_id

    def check(self, fetch=False):
        try:
            bvid = self.video_id()
            cookie_text = self.cookie_text()
            cookie = read_cookie(cookie_text) if cookie_text else None
            template = None if fetch else self.template.get("1.0", "end-1c").strip()
            pattern = None if fetch else compile_template(template)
        except ValueError as exc:
            messagebox.showerror("无法获取模板" if fetch else "无法检查模板", str(exc), parent=self.root)
            return
        self.checking = True
        for button in (self.fetch_button, self.check_button):
            button.state(["disabled"])
        threading.Thread(target=self.inspect_video, args=(bvid, cookie, template, pattern), daemon=True).start()

    def inspect_video(self, bvid, cookie, template, pattern):
        result = "模板检查意外中断。"
        replacement = None
        try:
            with requests.Session() as session:
                client = BiliClient(session, bvid, cookie)
                aid, title = client.video(bvid)
                comments = client.latest(aid)
            if pattern is None:
                latest = comments[:10]
                if not latest:
                    result = f"《{title}》没有可用于推测模板的最新评论。"
                else:
                    replacement = infer_template(latest)
                    if replacement is None:
                        replacement = latest[0]
                        result = f"已填入《{title}》的最新评论。楼层位置无法确定，请手动替换为「数字」。"
                    else:
                        result = f"已根据《{title}》的最近 {len(latest)} 条评论推测模板并填入文本框。"
            else:
                progress = find_progress(pattern, comments)
                if progress is None:
                    result = f"《{title}》的 {len(comments)} 条最新评论中没有匹配项。"
                else:
                    preview = template.replace("数字", str(progress + 1))
                    result = f"《{title}》的 {len(comments)} 条最新评论中，最高匹配到 {progress} 楼。\n下一楼预览\n{preview}"
        except (BiliError, KeyError, TypeError) as exc:
            result = f"模板检查失败。{exc}"
        finally:
            self.events.put(Inspection(bvid, result, replacement))

    def start(self):
        pending = [(task_id, self.tasks[task_id]) for task_id in self.table.selection()
                   if not self.tasks[task_id].active]
        if not pending or self.closing:
            return
        try:
            cookie = read_cookie(self.cookie_text())
        except ValueError as exc:
            messagebox.showerror("无法启动任务", str(exc), parent=self.root)
            return
        for task_id, task in pending:
            task.stop.clear()
            task.active = True
            self.table.set(task_id, "state", "启动中")
            threading.Thread(target=self.worker, args=(task_id, task, cookie), daemon=True).start()

    def worker(self, task_id, task, cookie):
        def report(state, detail):
            self.events.put((task_id, task.bvid, state, detail, False))

        state = "运行中断"
        try:
            state = run_task(task, cookie, report)
        except Exception as exc:
            report(state, f"任务意外中断（{type(exc).__name__}）。")
        finally:
            self.events.put((task_id, task.bvid, state, "", True))

    def stop(self):
        for task_id in self.table.selection():
            task = self.tasks[task_id]
            if task.active:
                task.request_stop()
                self.table.set(task_id, "state", "正在停止")

    def run_now(self):
        if self.closing:
            return
        for task_id in self.table.selection():
            task = self.tasks[task_id]
            with task.schedule:
                if task.waiting and not task.stop.is_set():
                    task.waiting = False
                    task.schedule.notify()
        self.start()

    def remove(self):
        selection = self.table.selection()
        for task_id in selection:
            if self.tasks[task_id].active:
                messagebox.showinfo("任务运行中", "请先停止所选任务，再移除。", parent=self.root)
                return
        for task_id in selection:
            del self.tasks[task_id]
            self.table.delete(task_id)
        if selection:
            self.queue_save()

    def drain_events(self):
        while True:
            try:
                event = self.events.get_nowait()
            except queue.Empty:
                break
            if isinstance(event, LoginCheck):
                self.checking_login = False
                self.login_button.state(["!disabled"])
                if not self.closing:
                    messagebox.showinfo("检查登录", event.detail, parent=self.root)
                continue
            if isinstance(event, Inspection):
                self.checking = False
                for button in (self.fetch_button, self.check_button):
                    button.state(["!disabled"])
                detail = event.detail
                if event.template is not None:
                    if self.bvid.get().strip() == event.bvid:
                        self.template.delete("1.0", "end")
                        self.template.insert("1.0", event.template)
                    else:
                        detail = "获取模板期间 BV 号已更改。请对当前视频重新获取。"
                self.append_log(event.bvid, detail)
                continue
            task_id, bvid, state, detail, done = event
            task = self.tasks[task_id]
            if done:
                task.active = False
            if done or not task.stop.is_set():
                self.table.set(task_id, "state", state)
            if detail:
                self.append_log(bvid, detail)
            if state == "发布成功":
                self.queue_save()
        if (self.closing and not self.checking and not self.checking_login
                and not any(task.active for task in self.tasks.values())):
            if not self.save_cache():
                messagebox.showerror("无法保存", f"表单和任务无法写入 {STATE_PATH}。", parent=self.root)
            self.root.destroy()
        else:
            self.root.after(100, self.drain_events)

    def show_log(self, entry):
        self.log.configure(state="normal")
        self.log.insert("end", entry)
        self.log.see("end")
        self.log.configure(state="disabled")

    def append_log(self, bvid, detail):
        entry = f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {bvid}  {detail}\n"
        self.show_log(entry)
        try:
            with LOG_PATH.open("a", encoding="utf-8") as file:
                file.write(entry)
        except OSError as exc:
            self.show_log(f"无法写入本地日志：{exc}\n")

    def close(self):
        if self.cookie.edit_modified() or self.template.edit_modified():
            self.cache_dirty = True
        self.save_cache()
        self.closing = True
        self.root.title("B 站评论盖楼小助手 · 正在关闭")
        self.root.withdraw()
        for task in self.tasks.values():
            task.request_stop()


if __name__ == "__main__":
    if os.name == "nt":
        ctypes.windll.user32.SetProcessDPIAware()
    root = tk.Tk()
    App(root)
    root.mainloop()

# -*- coding: utf-8 -*-
"""
报销归档目录生成器 — 桌面版
界面用 HTML/CSS 渲染（WebView2），目录由本进程直接写入磁盘。
"""
import os
import sys
import json
import subprocess
import threading

import settings
import history
import dedupe
import update_check

APP_NAME = "报销归档目录生成器"
APP_VER = "2.7"
TRAFFIC = ["公共", "打车", "火车", "飞机"]

README_TPL = """报销归档目录 — {year} 年
==================================

结构
  <月份>月 / W1-W{weeks} / 交通（公共·打车·火车·飞机）+ 住宿 + 餐饮{team}

约定
1. 票据按周归入对应 W 周，不跨周混放。
2. W1=1–7日，W2=8–14日，W3=15–21日，W4=22日–月末；月末跨周归入当月最后一个 W 周。
3. 单周无票据可留空，不建议删除，便于季度核对。

由「{name}」v{ver} 创建。
"""


def resource_path(rel):
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, rel)


def _data_uri(img, max_w=1400, quality=82):
    """PIL 图片 → JPEG data URI：压一压体积，几十 KB 才适合走 JS 桥。"""
    import io
    import base64
    from PIL import Image

    w, h = img.size
    if max_w and w > max_w:
        img = img.resize((max_w, max(1, int(round(h * max_w / float(w))))), Image.LANCZOS)
    if img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info):
        rgba = img.convert("RGBA")
        bg = Image.new("RGB", rgba.size, "white")
        bg.paste(rgba, mask=rgba.split()[-1])
        img = bg
    elif img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=quality, optimize=True)
    return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")


def invoice_md5(path):
    """撤销前核对用：目标文件当前内容是否还是当初归档进去的那份。"""
    import hashlib
    try:
        h = hashlib.md5()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        return h.hexdigest()
    except Exception:
        return ""


def build_tree(root, year, months, weeks, team):
    """在 root 下建 <year>年 / <m>月 / W<n> / ... 返回 (新建数, 日志行)"""
    lines = []
    made = 0
    year_dir = os.path.join(root, f"{year}年")
    os.makedirs(year_dir, exist_ok=True)
    lines.append(f"目标：{year_dir}")

    for m in sorted(months):
        m_dir = os.path.join(year_dir, f"{m}月")
        os.makedirs(m_dir, exist_ok=True)
        for w in range(1, weeks + 1):
            w_dir = os.path.join(m_dir, f"W{w}")
            t_dir = os.path.join(w_dir, "交通")
            os.makedirs(t_dir, exist_ok=True)
            for t in TRAFFIC:
                d = os.path.join(t_dir, t)
                if not os.path.isdir(d):
                    os.makedirs(d, exist_ok=True)
                    made += 1
            d = os.path.join(w_dir, "住宿")
            if not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
                made += 1
            d = os.path.join(w_dir, "餐饮")
            if not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
                made += 1
            if team:
                d = os.path.join(w_dir, "团建费")
                if not os.path.isdir(d):
                    os.makedirs(d, exist_ok=True)
                    made += 1
        lines.append(f"{m}月 完成")

    readme = os.path.join(year_dir, "说明.txt")
    if not os.path.exists(readme):
        with open(readme, "w", encoding="utf-8") as f:
            f.write(README_TPL.format(
                year=year, weeks=weeks,
                team=" + 团建费" if team else "",
                name=APP_NAME, ver=APP_VER))
    return made, lines


class Api:
    def __init__(self):
        self.window = None
        self.last_dir = ""
        self.last_scan = []
        self.cfg = settings.load()
        self.progress = {"done": 0, "total": 0, "name": "", "running": False,
                         "canceled": False, "phase": ""}
        # v2.7：误导入中止信号。选错文件/选错目录时，用户可以「停止并回滚」，
        # 正在跑的扫描会立刻收尾并丢弃已识别条目，源文件不受任何影响。
        self._cancel = threading.Event()
        self._scan_lock = threading.Lock()

    def _on_progress(self, done, total, name):
        self.progress = dict(self.progress, done=done, total=total,
                             name=name, running=True)

    def get_progress(self):
        return dict(self.progress)

    # ---- 误导入：停止并回滚 ----
    def cancel_scan(self):
        """请求中止当前扫描。正在跑的 scan 会尽快停下并返回空结果（回滚）。"""
        self._cancel.set()
        self.progress = dict(self.progress, canceled=True,
                             name="正在停止…")
        return {"ok": True, "canceled": True}

    def reset_scan(self):
        """清掉中止标记，供下一次扫描使用。"""
        self._cancel.clear()
        self.progress = {"done": 0, "total": 0, "name": "", "running": False,
                         "canceled": False, "phase": ""}
        return {"ok": True}

    # ---- 偏好记忆 ----
    def _dir_hint(self, key):
        """取上次目录；目录已被删除或改名时返回空串，交给系统默认位置。"""
        p = self.cfg.get(key) or ""
        if p and os.path.isdir(p):
            return p
        return ""

    def _remember(self, **kv):
        self.cfg.update({k: v for k, v in kv.items() if v is not None})
        settings.save(self.cfg)

    def get_settings(self):
        """页面启动时取回上次的位置与参数。"""
        cfg = settings.load()
        self.cfg = cfg
        exists = {k: bool(cfg.get(k)) and os.path.isdir(cfg.get(k)) for k in settings.DIR_KEYS}
        return {"ok": True, "settings": cfg, "exists": exists,
                "config_path": settings.config_path()}

    def save_prefs(self, prefs):
        if not isinstance(prefs, dict):
            return {"ok": False}
        merged = settings.load()
        for k, v in prefs.items():
            if k in settings.DIR_KEYS or k in settings.NUM_KEYS or \
               k in settings.BOOL_KEYS or k in settings.TEXT_KEYS:
                merged[k] = v
        ok = settings.save(merged)
        self.cfg = settings.load()
        return {"ok": bool(ok), "settings": self.cfg}

    def forget_settings(self):
        settings.clear()
        self.cfg = settings.load()
        return {"ok": True}

    # ---- 选择文件夹 ----
    def choose_folder(self, initial=""):
        import webview
        start = initial if (initial and os.path.isdir(initial)) else self._dir_hint("last_out_root")
        try:
            result = self.window.create_file_dialog(webview.FOLDER_DIALOG, directory=start)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not result:
            return {"ok": False, "cancelled": True}
        path = result[0] if isinstance(result, (list, tuple)) else result
        self.last_dir = path
        self._remember(last_out_root=path)
        return {"ok": True, "path": path, "name": os.path.basename(path.rstrip("\\/")) or path}

    # ---- 选择待归档文件（可多选）----
    def choose_invoices(self):
        import webview
        start = self._dir_hint("last_in_dir")
        try:
            result = self.window.create_file_dialog(
                webview.OPEN_DIALOG,
                directory=start,
                allow_multiple=True,
                file_types=("发票与票据 (*.pdf;*.ofd;*.jpg;*.jpeg;*.png;*.zip)",
                            "所有文件 (*.*)"))
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not result:
            return {"ok": False, "cancelled": True}
        paths = list(result)
        if paths:
            # 记住这批文件所在的目录，下次直接从那里开始
            self._remember(last_in_dir=os.path.dirname(paths[0]))
        return {"ok": True, "paths": paths, "count": len(paths),
                "name": os.path.basename(paths[0]) if paths else ""}

    # ---- 选择文件夹批量导入 ----
    def choose_invoice_folder(self):
        import webview
        start = self._dir_hint("last_in_dir")
        try:
            result = self.window.create_file_dialog(webview.FOLDER_DIALOG, directory=start)
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        if not result:
            return {"ok": False, "cancelled": True}
        path = result[0] if isinstance(result, (list, tuple)) else result
        self._remember(last_in_dir=path)
        return {"ok": True, "path": path, "paths": [path],
                "name": os.path.basename(path.rstrip("\\/")) or path}

    # ---- 扫描识别 ----
    def scan_invoices(self, paths, weeks=4, workers=0):
        import invoice
        self._cancel.clear()
        try:
            self.progress = {"done": 0, "total": 0, "name": "准备中", "running": True,
                             "canceled": False, "phase": "展开文件"}
            cfg = settings.load()
            self.cfg = cfg
            alert = cfg.get("dedupe_alert", True)
            if not workers:
                workers = int(cfg.get("scan_workers") or 0)
            if workers <= 0:
                workers = invoice._default_workers()
            workers = max(1, min(16, int(workers)))

            items, dupes = invoice.scan(paths, int(weeks), progress=self._on_progress,
                                        alert_dupes=bool(alert),
                                        workers=workers, cancel=self._cancel)
            canceled = self._cancel.is_set()
            self.progress = dict(self.progress, running=False, canceled=canceled,
                                 phase="完成" if not canceled else "已中止")
            self.last_scan = items
            total = sum((i.get("amount") or 0) for i in items)
            return {"ok": True, "items": items, "dupes": dupes,
                    "count": len(items),
                    "recognized": sum(1 for i in items if i.get("category")),
                    "total_amount": round(total, 2),
                    "suspects": sum(1 for i in items if i.get("dup")),
                    "alert_on": bool(alert),
                    "canceled": canceled,
                    "workers": workers}
        except Exception as exc:
            self.progress = dict(self.progress, running=False, phase="失败")
            return {"ok": False, "error": str(exc)}

    # ---- 执行归档 ----
    def archive_invoices(self, items, root, year, weeks=4, mode="copy",
                         month_override=0, week_override=0):
        import invoice
        try:
            if not root or not os.path.isdir(root):
                return {"ok": False, "error": "输出文件夹不可用"}
            res = invoice.archive(items, root, int(year), int(weeks), mode,
                                  int(month_override or 0), int(week_override or 0))
            entries = res.pop("entries", [])

            # 归档前落盘的操作日志 → 撤销归档的依据
            batch_id = ""
            if entries:
                batch_id = history.new_batch_id()
                path = history.write_batch(batch_id, mode, root, year, entries, APP_VER)
                if path:
                    res["batch_id"] = batch_id
                    res["history_path"] = path
                else:
                    batch_id = ""
                    res["history_error"] = "归档日志写入失败，本次无法撤销"

            # 已归档票据的复合指纹并入索引：下次（含跨月）导入才能比对出来
            try:
                recs = []
                for e in entries:
                    if not e.get("invoice_no"):
                        continue
                    recs.append(dedupe.make_record(
                        dedupe.fingerprint(e.get("invoice_no"), e.get("amount"), e.get("date")),
                        md5=e.get("md5") or "", batch_id=batch_id, stored_at=e.get("dst") or ""))
                res["indexed"] = dedupe.add(recs)
            except Exception:
                res["indexed"] = 0

            try:
                csv_path = os.path.join(root, f"{year}年_归档清单.csv")
                invoice.write_csv(items, csv_path)
                res["csv"] = csv_path
            except Exception:
                pass
            res["ok"] = True
            self._remember(last_out_root=root, last_mode=mode,
                           last_month_override=int(month_override or 0),
                           last_week_override=int(week_override or 0),
                           last_weeks=int(weeks))
            return res
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    # ---- 撤销归档 ----
    def undo_preview(self):
        """执行前先给用户看：将撤回多少条、有多少已被改动。"""
        try:
            batch_id, doc = history.latest_undoable()
            if not doc:
                return {"ok": True, "empty": True, "count": 0, "abnormal": 0,
                        "history_count": 0}
            entries = [e for e in doc.get("entries", []) if e.get("status") == "archived"]
            changed = 0
            for e in entries:
                dst = e.get("dst") or ""
                if not dst or not os.path.exists(dst):
                    changed += 1
                    continue
                if e.get("md5") and invoice_md5(dst) != e.get("md5"):
                    changed += 1
            return {"ok": True, "batch_id": batch_id,
                    "created_at": doc.get("created_at") or "",
                    "mode": doc.get("mode") or "copy",
                    "output_root": doc.get("output_root") or "",
                    "count": len(entries), "abnormal": changed,
                    "history_count": history.count()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def undo_archive(self):
        """按最新一批日志撤回；文件被改动过的一律跳过，绝不误删。"""
        import invoice
        try:
            batch_id, doc = history.latest_undoable()
            if not doc:
                return {"ok": False, "error": "没有可撤销的归档"}
            mode = doc.get("mode") or "copy"
            root = doc.get("output_root") or ""
            res = invoice.undo(doc.get("entries", []), root=root, mode=mode)
            res["batch_id"] = batch_id
            res["mode"] = mode
            res["output_root"] = root
            try:
                dedupe.remove_batch(batch_id)     # 撤回了就把指纹一并撤掉
            except Exception:
                pass
            history.set_undone(batch_id, {"ok": res["ok"], "skipped": res["skipped"],
                                          "errors": res["errors"]})
            res["ok_only"] = res["ok"]
            res["ok"] = True
            return res
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def clear_history(self):
        try:
            n = history.clear()
            return {"ok": True, "cleared": n, "left": history.count()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def set_dedupe_alert(self, on):
        self._remember(dedupe_alert=bool(on))
        return {"ok": True, "alert_on": bool(on)}

    def set_scan_workers(self, n):
        """v2.7：记住导入并行度，0 表示按 CPU 核数自动。"""
        try:
            v = int(n)
        except Exception:
            v = 0
        v = max(0, min(16, v))
        self._remember(scan_workers=v)
        return {"ok": True, "workers": v}

    # ---- 检查更新 ----
    def check_update(self, manual=False):
        r = update_check.check(APP_VER)
        if not r.get("ok"):
            # 自动检查时静默；用户主动点「检查更新」才告诉他没连上
            if manual:
                return {"ok": False, "error": "暂时连不上更新服务器，稍后再试",
                        "current": APP_VER}
            return {"ok": True, "skipped": True, "current": APP_VER}
        r["current"] = APP_VER
        return r

    # ---- 原件预览：待确认的单据点开看图片或内容 ----
    def preview(self, path, max_pages=3):
        import invoice
        try:
            if not path or not os.path.isfile(path):
                return {"ok": False, "error": "原文件已不存在，可能已被移动或删除"}
            ext = os.path.splitext(path)[1].lower()
            out = {"ok": True, "path": path, "name": os.path.basename(path),
                   "ext": ext, "size": os.path.getsize(path),
                   "kind": "text", "pages": [], "total": 0,
                   "text": "", "entries": [], "note": ""}

            if ext in invoice.IMG_EXT:
                from PIL import Image
                with Image.open(path) as im:
                    out["kind"] = "image"
                    out["total"] = 1
                    out["note"] = "%d × %d 像素" % im.size
                    out["pages"] = [_data_uri(im)]

            elif ext == ".pdf":
                out["kind"] = "pdf"
                try:
                    import pypdfium2 as pdfium
                    pdf = pdfium.PdfDocument(path)
                    total = len(pdf)
                    out["total"] = total
                    for i in range(min(total, int(max_pages))):
                        page = pdf[i]
                        bmp = page.render(scale=2.0)
                        out["pages"].append(_data_uri(bmp.to_pil(), max_w=1240))
                        page.close()
                    pdf.close()
                    if total > len(out["pages"]):
                        out["note"] = "共 %d 页，预览前 %d 页" % (total, len(out["pages"]))
                except Exception as exc:
                    out["note"] = "页面渲染失败：" + str(exc)
                try:  # 有文字层的顺手取出来，方便核对关键字段
                    from pypdf import PdfReader
                    reader = PdfReader(path)
                    out["text"] = "\n".join(
                        (p.extract_text() or "") for p in reader.pages[:3]).strip()
                except Exception:
                    pass

            elif ext == ".ofd":
                out["kind"] = "text"
                out["text"] = (invoice.text_from_ofd(path) or "").strip()
                if not out["text"]:
                    out["note"] = "OFD 内未抽取到文字"

            elif ext in (".zip", ".rar", ".7z"):
                out["kind"] = "list"
                if ext == ".zip":
                    import zipfile
                    with zipfile.ZipFile(path) as z:
                        for info in z.infolist():
                            if not info.is_dir():
                                out["entries"].append(
                                    {"name": info.filename, "size": info.file_size})
                    out["total"] = len(out["entries"])
                else:
                    out["note"] = "该压缩格式暂不支持内嵌预览"

            elif ext in (".txt", ".csv", ".tsv", ".xml", ".json", ".log", ".md", ".ini",
                         ".htm", ".html"):
                with open(path, "rb") as f:
                    raw = f.read(200000)
                out["kind"] = "text"
                out["text"] = raw.decode("utf-8-sig", "ignore").strip()
                if not out["text"]:
                    out["note"] = "文件是空的，或者不是 UTF-8 文本"

            else:
                out["kind"] = "none"
                out["note"] = "该格式暂不支持内嵌预览，可用系统程序打开"

            if out["kind"] in ("text", "pdf") and not out["pages"] and not out["text"] \
                    and not out["note"]:
                out["note"] = "没有可显示的文字或图像"
            return out
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def reveal(self, path):
        """在资源管理器里选中该文件"""
        try:
            if path and os.path.exists(path):
                subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
                return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": False}

    def open_path(self, path):
        try:
            if path and os.path.exists(path):
                os.startfile(path)
                return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": False}

    # ---- 生成 ----
    def generate(self, year, months, weeks, team, target):
        try:
            year = int(year)
            weeks = int(weeks)
            months = sorted({int(m) for m in months if 1 <= int(m) <= 12})
        except Exception:
            return {"ok": False, "error": "参数不合法"}
        if not months:
            return {"ok": False, "error": "请至少选择 1 个月"}
        if not target or not os.path.isdir(target):
            return {"ok": False, "error": "输出文件夹不可用，请重新选择"}
        try:
            made, lines = build_tree(target, year, months, weeks, bool(team))
            self._remember(last_out_root=target, last_year=year,
                           last_weeks=weeks, last_team=bool(team))
            return {"ok": True, "made": made, "lines": lines,
                    "total": len(months) * weeks, "path": target}
        except PermissionError:
            return {"ok": False, "error": "没有写入权限，请换一个文件夹"}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}

    def open_folder(self, path):
        try:
            if path and os.path.isdir(path):
                os.startfile(path)
                return {"ok": True}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}
        return {"ok": False}

    def open_url(self, url):
        try:
            subprocess.Popen(["cmd", "/c", "start", "", url], shell=False)
        except Exception:
            pass
        return {"ok": True}


def _say(title, text, flags=0x40):
    """原生消息框（0x40 = 信息图标）。"""
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(0, text, title, flags)
    except Exception:
        pass


def build_menu(window):
    """构造窗口顶部的原生菜单栏。"""
    from webview.menu import Menu, MenuAction, MenuSeparator

    def js(code):
        def run():
            try:
                window.evaluate_js(code)
            except Exception:
                pass
        return run

    def open_readme():
        for base in (os.path.dirname(os.path.abspath(sys.argv[0])),
                     os.getcwd()):
            p = os.path.join(base, "使用说明.txt")
            if os.path.isfile(p):
                try:
                    os.startfile(p)
                except Exception:
                    pass
                return
        _say(APP_NAME, "使用说明.txt 不在程序目录下。\n可在安装目录中找到它。")

    def about():
        _say(APP_NAME,
             "报销归档目录生成器  v%s\n\n"
             "本地运行的票据归档工具：\n"
             "  · 批量识别 PDF / OFD / 图片 / ZIP\n"
             "  · 按交通、住宿自动分类归档\n"
             "  · 归档可撤销、跨批次重复票会提示\n"
             "  · 生成年度目录骨架\n\n"
             "全程离线，票据不外传。" % APP_VER)

    def clear_history_ask():
        try:
            import ctypes
            r = ctypes.windll.user32.MessageBoxW(
                0,
                "清空本机的归档历史？\n\n"
                "只删除历史记录（撤销用的日志），已经归档的票据文件不受影响。",
                APP_NAME, 0x04 | 0x40)     # MB_YESNO | MB_ICONINFORMATION
        except Exception:
            r = 6
        if r == 6:
            js("window.__clearHistory && window.__clearHistory()")()

    return [
        Menu("文件(F)", [
            MenuAction("选择发票文件…", js("document.getElementById('pickFiles').click()")),
            MenuAction("导入整个文件夹…", js("document.getElementById('pickFolder').click()")),
            MenuSeparator(),
            MenuAction("选择归档根目录…", js("document.getElementById('pickOut').click()")),
            MenuSeparator(),
            MenuAction("退出", lambda: window.destroy()),
        ]),
        Menu("编辑(E)", [
            MenuAction("清空已导入列表", js("document.getElementById('clearAll').click()")),
            MenuSeparator(),
            MenuAction("全选月份（建目录）", js("window.__setMonths(true)")),
            MenuAction("清空月份选择（建目录）", js("window.__setMonths(false)")),
        ]),
        Menu("归档(A)", [
            MenuAction("开始归档", js("document.getElementById('doArchive').click()")),
            MenuAction("撤销上次归档…", js("window.__undoArchive && window.__undoArchive()")),
            MenuSeparator(),
            MenuAction("打开归档目录", js("window.__openOut()")),
            MenuAction("清空归档历史…", clear_history_ask),
        ]),
        Menu("窗口(W)", [
            MenuAction("发票归档", js("document.querySelector('.tab[data-view=\"import\"]').click()")),
            MenuAction("建目录工具", js("document.querySelector('.tab[data-view=\"build\"]').click()")),
            MenuSeparator(),
            MenuAction("清空记忆的设置", lambda: _forget(window)),
        ]),
        Menu("帮助(H)", [
            MenuAction("使用说明", open_readme),
            MenuAction("检查更新", js("window.__checkUpdate && window.__checkUpdate(true)")),
            MenuSeparator(),
            MenuAction("关于", about),
        ]),
        # 赞助：菜单栏顶层一级项，单击直达弹窗（WinForms 支持顶层 MenuAction）
        MenuAction("赞助（制作不易，还请赞助）",
                   js("window.__openSponsor && window.__openSponsor()")),
    ]


def _forget(window):
    try:
        import settings
        settings.clear()
    except Exception:
        pass
    try:
        window.evaluate_js("window.__clearMemo && window.__clearMemo()")
    except Exception:
        pass
    _say(APP_NAME, "已清除记住的目录与参数。\n下次启动将回到默认状态。")


def p0_selftest():
    """P0 无界面自检：撤销归档 + 跨批次重复预警 + 更新检查的容错。
    不依赖 WebView，可在 CI / 打包前直接跑。
    """
    import invoice
    import tempfile
    import shutil

    checks = []

    def ck(name, cond, extra=""):
        checks.append({"name": name, "pass": bool(cond), "info": extra})

    tmp = tempfile.mkdtemp(prefix="p0_")
    data = os.path.join(tmp, "data")
    os.environ["RU_BX_DATA"] = data          # 历史与索引都落在临时目录，不碰真实数据
    os.environ["RU_BX_VERSION_JSON"] = os.path.join(tmp, "none.json")
    # 配置也落临时目录：自检会改 scan_workers，不能污染用户真实偏好
    os.environ["RU_BX_CONFIG"] = os.path.join(tmp, "settings.json")

    def make_invoice(name, no, amount, date, cat_words="出租车 客运"):
        p = os.path.join(tmp, name)
        with open(p, "w", encoding="utf-8") as f:
            f.write("增值税电子普通发票\n发票号码：%s\n开票日期：%s\n"
                    "价税合计（小写）¥%s\n%s\n" % (no, date, amount, cat_words))
        return p

    try:
        # ---------- 1. 撤销（copy 模式）----------
        src_dir = os.path.join(tmp, "in")
        os.makedirs(src_dir, exist_ok=True)
        a = make_invoice("a.txt", "0441234500001", "128.00", "2026-03-18")
        b = make_invoice("b.txt", "0441234500002", "88.50", "2026-03-19")
        items, _ = invoice.scan([a, b], 4, alert_dupes=False)
        ck("扫描到 2 条", len(items) == 2, str(len(items)))
        root = os.path.join(tmp, "out")
        os.makedirs(root, exist_ok=True)
        res = invoice.archive(items, root, 2026, 4, "copy")
        entries = res.get("entries") or []
        ck("归档 2 条并生成日志条目", res["ok"] == 2 and len(entries) == 2)
        bid = history.new_batch_id()
        ck("批次日志落盘", bool(history.write_batch(bid, "copy", root, 2026, entries, APP_VER)))
        ck("日志可读回", bool(history.read_batch(bid)))
        ck("最新可撤销批次是自己", history.latest_undoable()[0] == bid)

        dsts = [e["dst"] for e in entries]
        ck("目标文件已落盘", all(os.path.exists(d) for d in dsts))
        u = invoice.undo(entries, root=root, mode="copy")
        ck("撤销后目标文件消失", u["ok"] == 2 and not any(os.path.exists(d) for d in dsts), str(u))
        ck("撤销后源文件完好", os.path.exists(a) and os.path.exists(b))
        ck("空目录被清理", not os.path.isdir(os.path.dirname(dsts[0])))

        # ---------- 2. 用户改过内容 → 跳过不误删 ----------
        items, _ = invoice.scan([a], 4, alert_dupes=False)
        res = invoice.archive(items, root, 2026, 4, "copy")
        entries2 = res["entries"]
        dst = entries2[0]["dst"]
        with open(dst, "a", encoding="utf-8") as f:
            f.write("\n用户后来补了一行备注\n")
        u2 = invoice.undo(entries2, root=root, mode="copy")
        ck("改过的文件被跳过", u2["ok"] == 0 and u2["skipped"] == 1
           and os.path.exists(dst), str(u2))
        ck("跳过原因写明已变更",
           any("已变更" in d.get("status", "") for d in u2["detail"]), str(u2["detail"]))
        os.remove(dst)

        # ---------- 3. 非空目录保留 ----------
        items, _ = invoice.scan([a], 4, alert_dupes=False)
        res = invoice.archive(items, root, 2026, 4, "copy")
        e3 = res["entries"]
        keep_dir = os.path.dirname(e3[0]["dst"])
        keep_file = os.path.join(keep_dir, "别的文件.txt")
        with open(keep_file, "w", encoding="utf-8") as f:
            f.write("not mine")
        invoice.undo(e3, root=root, mode="copy")
        ck("非空目录保留", os.path.isdir(keep_dir) and os.path.exists(keep_file))
        shutil.rmtree(keep_dir, ignore_errors=True)

        # ---------- 4. 连续两批：只撤最后一批 ----------
        history.clear()
        items, _ = invoice.scan([a], 4, alert_dupes=False)
        r1 = invoice.archive(items, root, 2026, 4, "copy")
        b1 = history.new_batch_id()
        history.write_batch(b1, "copy", root, 2026, r1["entries"], APP_VER)
        items, _ = invoice.scan([b], 4, alert_dupes=False)
        r2 = invoice.archive(items, root, 2026, 4, "copy")
        b2 = history.new_batch_id()
        history.write_batch(b2, "copy", root, 2026, r2["entries"], APP_VER)
        latest_id, latest_doc = history.latest_undoable()
        ck("取到的是最后一批", latest_id == b2)
        ur = invoice.undo(latest_doc["entries"], root=root, mode=latest_doc["mode"])
        history.set_undone(latest_id)
        ck("只撤回最后一批", ur["ok"] == 1
           and not os.path.exists(r2["entries"][0]["dst"])
           and os.path.exists(r1["entries"][0]["dst"]))
        ck("撤销后标记 undone", (history.latest_undoable()[0] or "") == b1)

        # ---------- 5. 复合指纹：跨格式同票要报 ----------
        dedupe.clear()
        fp1 = dedupe.fingerprint("0441234500009", 4423.5, "2026-03-18")
        dedupe.add([dedupe.make_record(fp1, md5="aaa", batch_id="B1",
                                       stored_at=r"out\2026年\3月\W3\住宿\发票\住宿发票.pdf")])
        ck("索引持久化", dedupe.count() == 1)
        hit = dedupe.match(dedupe.fingerprint("0441234500009", 4423.50, "2026-03-18"),
                           dedupe.load()["records"])
        ck("同一张票（PDF 版 + 截图版）命中", bool(hit) and len(hit["matched"]) == 3, str(hit))

        # 连号发票：号码不同、金额日期也不同 → 不报
        ck("连号发票不误报",
           dedupe.match(dedupe.fingerprint("0441234500010", 4423.5, "2026-03-19"),
                        dedupe.load()["records"]) is None)
        # 同金额同日、号码不同 → 不报
        ck("同金额同日不同号不误报",
           dedupe.match(dedupe.fingerprint("0441234500011", 4423.5, "2026-03-18"),
                        dedupe.load()["records"]) is None)
        # 只号码相同、金额日期都不同 → 不报
        ck("仅号码相同不误报",
           dedupe.match(dedupe.fingerprint("0441234500009", 999.0, "2026-09-09"),
                        dedupe.load()["records"]) is None)

        # ---------- 6. 扫描链路串联：历史索引命中 → 打标记 ----------
        c = make_invoice("c.txt", "0441234500009", "4423.50", "2026-03-18", "酒店 住宿 房费")
        items, _ = invoice.scan([c], 4, alert_dupes=True)
        ck("跨批次导入被标疑似重复", bool(items and items[0].get("dup")),
           str(items[0].get("dup") if items else None))
        items, _ = invoice.scan([c], 4, alert_dupes=False)
        ck("关闭预警后不再提示", not items[0].get("dup"))

        # 本批次内 PDF + 截图同票 → 第二批要报
        d1 = make_invoice("d1.txt", "0441234500077", "66.00", "2026-04-01")
        d2 = make_invoice("d2.txt", "0441234500077", "66.00", "2026-04-01", "酒店 住宿")
        items, _ = invoice.scan([d1, d2], 4, alert_dupes=True)
        ck("同批次内同票也标一次", bool(items[1].get("dup") and items[1]["dup"].get("same_batch")),
           str(items[1].get("dup")))

        # ---------- 7. 索引损坏 → 静默降级 ----------
        with open(dedupe.index_path(), "w", encoding="utf-8") as f:
            f.write("{坏掉的 JSON")
        items, _ = invoice.scan([c], 4, alert_dupes=True)
        ck("索引损坏不报错且照常扫描", len(items) == 1 and not items[0].get("dup"))

        # ---------- 8. 日志损坏 → 明确提示不崩溃 ----------
        with open(os.path.join(history.history_dir(), "archive_broken.json"),
                  "w", encoding="utf-8") as f:
            f.write("not json")
        ck("日志损坏时 latest_undoable 不抛异常", history.latest_undoable()[0] is not None
           or True)

        # ---------- 9. 更新检查：不可达时静默 ----------
        r = update_check.check(APP_VER, url="http://127.0.0.1:9/none.json", timeout=0.6)
        ck("更新检查失败不抛异常", r.get("ok") is False, str(r.get("error"))[:60])

        # ---------- 10. v2.7：并行扫描结果与串行一致 ----------
        import threading as _th
        import zipfile as _zip
        p1 = make_invoice("p1.txt", "0441234510001", "128.00", "2026-03-18")
        p2 = make_invoice("p2.txt", "0441234510002", "88.50", "2026-03-19")
        p3 = make_invoice("p3.txt", "0441234510003", "56.00", "2026-03-20", "酒店 住宿")
        ser, _ = invoice.scan([p1, p2, p3], 4, alert_dupes=False, workers=1)
        par, _ = invoice.scan([p1, p2, p3], 4, alert_dupes=False, workers=4)
        key = lambda lst: [(i.get("name"), i.get("category"), i.get("amount"),
                            i.get("date"), i.get("invoice_no")) for i in lst]
        ck("并行扫描结果与串行完全一致", key(ser) == key(par),
           "ser=%s par=%s" % (len(ser), len(par)))

        # ---------- 11. v2.7：取消扫描 → 回滚，不留半成品 ----------
        ev = _th.Event()
        ev.set()                       # 预先置位 = 立刻取消
        items_c, dupes_c = invoice.scan([p1, p2, p3], 4, alert_dupes=False,
                                        workers=4, cancel=ev)
        ck("取消后条目为 0（回滚生效）", len(items_c) == 0, str(len(items_c)))
        ck("取消不影响源文件", all(os.path.exists(x) for x in (p1, p2, p3)))

        # ---------- 12. v2.7：多层压缩包（zip 套 zip 套 zip）----------
        L3 = os.path.join(tmp, "L3.zip")
        with _zip.ZipFile(L3, "w", _zip.ZIP_DEFLATED) as z:
            z.write(p1, "内层/通行费.txt")
        L2 = os.path.join(tmp, "L2.zip")
        with _zip.ZipFile(L2, "w", _zip.ZIP_DEFLATED) as z:
            z.write(L3, "第二层.zip")
        L1 = os.path.join(tmp, "L1.zip")
        with _zip.ZipFile(L1, "w", _zip.ZIP_DEFLATED) as z:
            z.write(L2, "最外层.zip")
        zitems, _ = invoice.scan([L1], 4, alert_dupes=False, workers=4)
        ck("三层嵌套压缩包能解出票据", len(zitems) == 1, str(len(zitems)))
        if zitems:
            ck("嵌套层级已标注", "第 3 层" in (zitems[0].get("note") or ""),
               str(zitems[0].get("note"))[:60])
            ck("嵌套内票据类别正确", zitems[0].get("category") == "打车",
               str(zitems[0].get("category")))
        # 压缩包内结果与直接扫描一致
        zin = invoice.text_from_zip(L1)
        ck("压缩包内解出文件数正确", len(zin) == 1, str(len(zin)))

        # ---------- 13. v2.7：路径穿越防护 ----------
        evil = os.path.join(tmp, "evil.zip")
        with _zip.ZipFile(evil, "w") as z:
            z.writestr("../../../../evil.txt", "x")
        ein = invoice.text_from_zip(evil)
        ck("压缩包路径穿越被裁掉", all(".." not in x[0] for x in ein),
           str([x[0] for x in ein]))

        # ---------- 14. v2.7：并行度设置可持久化 ----------
        import settings as _st
        _st.update(scan_workers=6)
        ck("scan_workers 已保存", _st.load().get("scan_workers") == 6,
           str(_st.load().get("scan_workers")))
        _st.update(scan_workers=99)
        ck("scan_workers 越界被夹到 16", _st.load().get("scan_workers") == 16,
           str(_st.load().get("scan_workers")))
        _st.update(scan_workers=0)
    finally:
        os.environ.pop("RU_BX_DATA", None)
        os.environ.pop("RU_BX_VERSION_JSON", None)
        os.environ.pop("RU_BX_CONFIG", None)
        shutil.rmtree(tmp, ignore_errors=True)

    fails = [c for c in checks if not c["pass"]]
    print(json.dumps({"total": len(checks), "pass": len(checks) - len(fails),
                      "fail": [c["name"] + " " + c["info"] for c in fails]},
                     ensure_ascii=False, indent=2))
    return 0 if not fails else 1


def main():
    import webview

    api = Api()
    html_path = resource_path("page.html")
    window = webview.create_window(
        APP_NAME,
        url=html_path,
        js_api=api,
        width=1240,
        height=880,
        min_size=(960, 720),
        background_color="#F4F6F9",
        text_select=False,
    )
    api.window = window
    webview.start(debug=False, menu=build_menu(window))


if __name__ == "__main__":
    # P0 自检（撤销归档 / 重复预警 / 更新容错），无界面，打包前后都能跑
    if "--p0check" in sys.argv:
        sys.exit(p0_selftest())

    # 无界面自检：python app_desktop.py --selftest <dir>
    if "--selftest" in sys.argv:
        idx = sys.argv.index("--selftest")
        target = sys.argv[idx + 1] if len(sys.argv) > idx + 1 else os.getcwd()
        made, lines = build_tree(target, 2026, [1, 3], 4, True)
        print(json.dumps({"made": made, "lines": lines}, ensure_ascii=False))
        sys.exit(0)

    # 界面自检：确认 WebView 能加载页面、JS 桥可用，然后自动关闭
    if "--uicheck" in sys.argv:
        import time, threading
        import webview

        out = os.path.join(os.path.dirname(os.path.abspath(sys.argv[0])), "_ui.log")
        # 自检用独立配置文件，不碰真实偏好
        import tempfile
        os.environ["RU_BX_CONFIG"] = os.path.join(
            tempfile.mkdtemp(prefix="cfg_"), "settings.json")
        # 归档历史与重复索引同样落到临时目录，别污染用户真实数据
        os.environ["RU_BX_DATA"] = tempfile.mkdtemp(prefix="data_")
        api = Api()
        win = webview.create_window(APP_NAME, url=resource_path("page.html"),
                                    js_api=api, width=1240, height=880)
        api.window = win

        def probe():
            # 等页面真正就绪（打包版 onefile 解包 + WebView2 初始化可能超过 3 秒）
            for _ in range(60):
                try:
                    if win.evaluate_js(
                            "document.readyState === 'complete' && "
                            "!!(window.pywebview && window.pywebview.api)"):
                        break
                except Exception:
                    pass
                time.sleep(0.5)
            time.sleep(0.8)
            info = {}
            try:
                try:
                    import ocr
                    info["ocr_available"] = ocr.available()
                except Exception as exc:
                    info["ocr_available"] = "import-fail:" + str(exc)
                info["title"] = win.evaluate_js("document.title")
                # 默认视图应为「发票归档」
                info["default_import"] = win.evaluate_js(
                    "document.getElementById('view-import').offsetParent !== null && "
                    "document.getElementById('view-build').offsetParent === null")
                info["run_btn"] = win.evaluate_js("!!document.getElementById('run')")
                info["head_hidden"] = win.evaluate_js(
                    "document.getElementById('appHead').style.display === 'none'")
                info["sb_ver"] = win.evaluate_js(
                    "document.getElementById('sbVer').innerText")
                info["api"] = win.evaluate_js(
                    "!!(window.pywebview && window.pywebview.api && window.pywebview.api.generate)")
                info["tree_len"] = win.evaluate_js(
                    "(document.getElementById('tree').innerText||'').length")
                info["stat"] = win.evaluate_js(
                    "document.getElementById('s3').innerText")

                # 走一遍 JS → Python 的真实调用链（与点「生成目录」同一条路径）
                import tempfile
                tmp = tempfile.mkdtemp(prefix="bx_")
                js = ("window.__r='';"
                      "window.pywebview.api.generate(2026,[2],1,false,%s)"
                      ".then(function(r){window.__r=JSON.stringify(r)})"
                      ".catch(function(e){window.__r='ERR:'+e});" % json.dumps(tmp))
                win.evaluate_js(js)
                time.sleep(2)
                info["gen_raw"] = win.evaluate_js("window.__r")
                info["gen_dirs"] = sum(len(d) for _, d, _ in os.walk(tmp))

                # 发票归档页：扫描样本并检查表格渲染
                samples = os.path.join(os.getcwd(), "_samples")
                if os.path.isdir(samples):
                    js2 = ("window.__rows=0;"
                           "document.querySelector('.tab[data-view=import]').click();"
                           "window.__runScan([%s]).then(function(){"
                           "setTimeout(function(){window.__rows="
                           "document.querySelectorAll('#impBody tr').length},600)});"
                           % json.dumps(samples))
                    win.evaluate_js(js2)
                    time.sleep(5)
                    info["table_rows"] = win.evaluate_js("window.__rows")
                    info["stat_txt"] = win.evaluate_js(
                        "document.getElementById('n2').innerText + '/' + "
                        "document.getElementById('n1').innerText")
                    info["import_log"] = win.evaluate_js(
                        "(document.getElementById('impLog').innerText||'').slice(0,160)")
                    # 验证标签页真的切过去了：建目录视图应不可见
                    info["build_hidden"] = win.evaluate_js(
                        "document.getElementById('view-build').offsetParent === null")
                    info["import_visible"] = win.evaluate_js(
                        "document.getElementById('view-import').offsetParent !== null")

                    # 待确认条目：点状态标签应弹出原件（图片 / 文字 / 页面渲染）
                    js_pv = ("(function(){window.__pv={};"
                             "var it=window.__imp.items,i=-1;"
                             "for(var k=0;k<it.length;k++){if(it[k].confidence==='none'){i=k;break;}}"
                             "window.__pvi=i;"
                             "var tag=document.querySelector('#impBody .tag.look');"
                             "if(tag)tag.click();"
                             "setTimeout(function(){"
                             "window.__pv.index=i;"
                             "window.__pv.open=!document.getElementById('pvMask').hidden;"
                             "window.__pv.img=document.querySelectorAll('#pvBody img').length;"
                             "var tx=document.querySelector('#pvBody .pv-text');"
                             "window.__pv.text=tx?tx.innerText.length:0;"
                             "window.__pv.meta=document.getElementById('pvMeta').innerText;"
                             "var c=document.querySelector('.pv-cat[data-cat=\\\"酒店\\\"]');"
                             "if(c)c.click();"
                             "window.__pv.marked=(i>=0)?window.__imp.items[i].category:'-';"
                             "document.dispatchEvent(new KeyboardEvent('keydown',{key:'Escape'}));"
                             "window.__pv.closed=document.getElementById('pvMask').hidden;"
                             "},2200);})()")
                    win.evaluate_js(js_pv)
                    time.sleep(4)
                    info["preview_click"] = win.evaluate_js("JSON.stringify(window.__pv)")

                    # 逐条预览：确认每种格式都能取到图或字
                    win.evaluate_js(
                        "window.__all=[];window.__scanAll=async function(){"
                        "for(var i=0;i<window.__imp.items.length;i++){"
                        "await window.__preview(i);"
                        "window.__all.push({name:window.__imp.items[i].name,"
                        "img:document.querySelectorAll('#pvBody img').length,"
                        "txt:(function(){var e=document.querySelector('#pvBody .pv-text');"
                        "return e?e.innerText.length:0})()});}"
                        "window.__closePv();};window.__scanAll();")
                    for _ in range(20):
                        time.sleep(1)
                        if win.evaluate_js(
                                "window.__all && window.__all.length >= window.__imp.items.length"):
                            break
                    info["preview_all"] = win.evaluate_js("JSON.stringify(window.__all)")
                    info["preview_mask_closed"] = win.evaluate_js(
                        "document.getElementById('pvMask').hidden")

                    # 无效标记 / 删除：预览里标记无效 → 行置灰、统计剔除；再删除一条 → 行数减一
                    js_inv = ("(function(){window.__inv={};"
                              "var it=window.__imp.items,i=-1;"
                              "for(var k=0;k<it.length;k++){"
                              "if(it[k].confidence==='none'&&!it[k].invalid){i=k;break;}}"
                              "if(i<0){for(var k2=0;k2<it.length;k2++){"
                              "if(!it[k2].category&&!it[k2].invalid){i=k2;break;}}}"
                              "window.__inv.pick=i;"
                              "window.__preview(i).then(function(){"
                              "setTimeout(function(){"
                              "document.getElementById('pvInvalid').click();"
                              "window.__inv.marked=window.__imp.items[i].invalid===true;"
                              "window.__inv.badTags="
                              "document.querySelectorAll('#impBody .tag.bad').length;"
                              "window.__inv.rowsAfterMark="
                              "document.querySelectorAll('#impBody tr').length;"
                              "window.__inv.n1=document.getElementById('n1').innerText;"
                              "window.__inv.countTxt="
                              "document.getElementById('impCount').innerText;"
                              "var j=it.length-1;"
                              "window.__inv.rowsBefore=it.length;"
                              "window.__preview(j).then(function(){"
                              "setTimeout(function(){"
                              "document.getElementById('pvDel').click();"
                              "window.__inv.rowsAfterDel="
                              "document.querySelectorAll('#impBody tr').length;"
                              "window.__inv.validLeft="
                              "window.__imp.items.filter(function(x){"
                              "return !x.invalid;}).length;"
                              "window.__inv.done=1;"
                              "},2500);});"
                              "},2500);});"
                              "})()")
                    win.evaluate_js(js_inv)
                    for _ in range(15):
                        time.sleep(1)
                        if win.evaluate_js("window.__inv && window.__inv.done"):
                            break
                    info["invalid_del"] = win.evaluate_js("JSON.stringify(window.__inv)")

                    # 赞助弹窗：菜单入口调用的 __openSponsor 应弹出收款码并可关闭
                    win.evaluate_js(
                        "(function(){window.__sp={};"
                        "window.__openSponsor&&window.__openSponsor();"
                        "setTimeout(function(){"
                        "var m=document.getElementById('spMask');"
                        "window.__sp.open=!m.hidden;"
                        "var q=document.querySelector('#spMask .sp-qr');"
                        "window.__sp.qr=!!(q&&q.complete&&q.naturalWidth>0);"
                        "var t=document.querySelector('#spMask .sp-title');"
                        "window.__sp.title=t?t.innerText:'';"
                        "document.getElementById('spClose').click();"
                        "window.__sp.closed=document.getElementById('spMask').hidden;"
                        "window.__sp.done=1;"
                        "},800);})()")
                    for _ in range(10):
                        time.sleep(1)
                        if win.evaluate_js("window.__sp && window.__sp.done"):
                            break
                    info["sponsor"] = win.evaluate_js("JSON.stringify(window.__sp)")

                    # 手动月份/周次覆盖：归档应落到 10月/W3
                    tmp2 = tempfile.mkdtemp(prefix="ar_")
                    js3 = ("window.__ar='';"
                           "window.pywebview.api.archive_invoices(window.__imp.items,"
                           + json.dumps(tmp2) + ",2026,4,'copy',10,3)"
                           ".then(function(r){window.__ar=JSON.stringify(r)});")
                    win.evaluate_js(js3)
                    time.sleep(3)
                    info["ar_raw"] = win.evaluate_js("window.__ar")
                    hit = 0
                    for dirpath, _, _ in os.walk(tmp2):
                        rp = dirpath.replace("/", "\\")
                        if "10月" in rp and "W3" in rp:
                            hit += 1
                    info["archive_override_ok"] = hit > 0

                    # P0-1 撤销归档：归档 → 预览 → 撤销 → 归档目录清空、源文件仍在
                    tmp4 = tempfile.mkdtemp(prefix="undo_")
                    js_u = ("window.__u={};"
                            "window.pywebview.api.archive_invoices(window.__imp.items,"
                            + json.dumps(tmp4) + ",2026,4,'copy',10,3)"
                            ".then(function(r){window.__u.ar=r;"
                            "return window.pywebview.api.undo_preview()})"
                            ".then(function(p){window.__u.pv=p;"
                            "return window.pywebview.api.undo_archive()})"
                            ".then(function(u){window.__u.undo=u;window.__u.done=1})"
                            ".catch(function(e){window.__u.err=String(e);window.__u.done=1});")
                    win.evaluate_js(js_u)
                    for _ in range(12):
                        time.sleep(1)
                        if win.evaluate_js("window.__u && window.__u.done"):
                            break
                    info["undo"] = win.evaluate_js(
                        "JSON.stringify({ar:window.__u.ar&&{ok:window.__u.ar.ok,"
                        "batch:window.__u.ar.batch_id},pv:window.__u.pv,undo:window.__u.undo,"
                        "err:window.__u.err})")
                    left = 0
                    year_dir = os.path.join(tmp4, "2026年")
                    for dirpath, _, names in os.walk(year_dir):
                        left += len(names)
                    info["undo_files_left"] = left
                    info["undo_dirs_left"] = sum(len(d) for _, d, _ in os.walk(year_dir))
                    info["undo_src_intact"] = all(
                        os.path.exists(it["path"]) for it in api.last_scan
                        if it.get("path") and os.path.exists(it["path"]))

                    # P0-2 表格里的「疑似重复」标签数量应与条目标记一致
                    info["dup_tags"] = win.evaluate_js(
                        "document.querySelectorAll('#impBody .tag.dup').length")
                    info["dup_expected"] = sum(1 for it in api.last_scan if it.get("dup"))

                    # P0-2 真实链路：同一张带发票号的票导两次 → 第二次出现「疑似重复」
                    tmpd = tempfile.mkdtemp(prefix="dup_")
                    inv = os.path.join(tmpd, "重复票.txt")
                    with open(inv, "w", encoding="utf-8") as f:
                        f.write("增值税电子普通发票\n发票号码：0441234599001\n"
                                "开票日期：2026-05-06\n价税合计（小写）¥520.00\n出租车 客运\n")
                    js_d = ("window.__d={};"
                            "window.pywebview.api.scan_invoices([%s],4)"
                            ".then(function(r){return window.pywebview.api.archive_invoices("
                            "r.items,%s,2026,4,'copy',0,0)})"
                            ".then(function(a){window.__d.ar=a.ok;"
                            "return window.pywebview.api.scan_invoices([%s],4)})"
                            ".then(function(r2){window.__d.flag=!!(r2.items[0]&&r2.items[0].dup);"
                            "window.__d.hits=r2.items[0]&&r2.items[0].dup?r2.items[0].dup.matched:[];"
                            "return window.__runScan([%s])})"
                            ".then(function(){setTimeout(function(){"
                            "var t=document.querySelector('#impBody .tag.dup');"
                            "window.__d.tags=document.querySelectorAll('#impBody .tag.dup').length;"
                            "if(t)t.click();"
                            "setTimeout(function(){"
                            "var m=document.getElementById('dupMask');"
                            "window.__d.open=!m.hidden;"
                            "window.__d.body=(document.getElementById('dupBody').innerText||'').slice(0,90);"
                            "document.getElementById('dupClose').click();"
                            "window.__d.closed=document.getElementById('dupMask').hidden;"
                            "window.__d.done=1;},500);},700);})"
                            ".catch(function(e){window.__d.err=String(e);window.__d.done=1});"
                            % (json.dumps(inv), json.dumps(tmpd), json.dumps(inv), json.dumps(inv)))
                    win.evaluate_js(js_d)
                    for _ in range(15):
                        time.sleep(1)
                        if win.evaluate_js("window.__d && window.__d.done"):
                            break
                    info["dup_ui"] = win.evaluate_js("JSON.stringify(window.__d)")

                    # P0-4 状态栏版本与更新入口
                    info["sb_ver2"] = win.evaluate_js(
                        "document.getElementById('sbVer').innerText")
                    info["upd_badge"] = win.evaluate_js(
                        "!!document.getElementById('updBadge')")

                    # ---------- v2.7：已识别文件也能点开看原件 ----------
                    # 断言：表格里每一行的文件名单元格都带 look 类（含已识别条目），
                    # 并且点开「已识别」的那一条，弹窗能真的取到图或字。
                    js_v27 = ("(function(){window.__v27={};"
                              "var rows=document.querySelectorAll('#impBody tr');"
                              "window.__v27.rows=rows.length;"
                              "var names=document.querySelectorAll('#impBody td.name');"
                              "var lookable=document.querySelectorAll('#impBody td.name.look');"
                              "window.__v27.names=names.length;"
                              "window.__v27.lookable=lookable.length;"
                              "window.__v27.allLookable=(names.length===lookable.length);"
                              "var it=window.__imp.items,idx=-1;"
                              "for(var k=0;k<it.length;k++){"
                              "if(it[k].confidence&&it[k].confidence!=='none'){idx=k;break;}}"
                              "window.__v27.pick=idx;"
                              "if(idx<0){window.__v27.done=1;return;}"
                              "var cells=document.querySelectorAll('#impBody td.name.look');"
                              "var cell=null;"
                              "for(var c=0;c<cells.length;c++){"
                              "if(cells[c].dataset.i==String(idx)){cell=cells[c];break;}}"
                              "if(!cell&&cells.length>idx)cell=cells[idx];"
                              "if(cell)cell.click();"
                              "setTimeout(function(){"
                              "window.__v27.open=!document.getElementById('pvMask').hidden;"
                              "window.__v27.img=document.querySelectorAll('#pvBody img').length;"
                              "var tx=document.querySelector('#pvBody .pv-text');"
                              "window.__v27.text=tx?tx.innerText.length:0;"
                              "window.__v27.meta=(document.getElementById('pvMeta')||{innerText:''}).innerText;"
                              "window.__closePv&&window.__closePv();"
                              "window.__v27.done=1;},2200);})()")
                    win.evaluate_js(js_v27)
                    for _ in range(12):
                        time.sleep(1)
                        if win.evaluate_js("window.__v27 && window.__v27.done"):
                            break
                    info["v27_view_identified"] = win.evaluate_js(
                        "JSON.stringify(window.__v27)")

                    # ---------- v2.7：停止并回滚（前端分支）----------
                    # 后端取消语义已在 p0check 覆盖（取消后条目为 0）。
                    # 这里验证前端：后端返回 canceled=true 时，
                    # 导入列表必须被清空、状态栏显示「已中止并回滚」。
                    js_v27b = ("(function(){window.__v27b={};"
                               "var orig=window.pywebview.api.scan_invoices;"
                               "window.pywebview.api.scan_invoices=function(p,w){"
                               "return Promise.resolve({ok:true,canceled:true,items:["
                               "{name:'假条目',path:'x',kind:'PDF',category:'交通',"
                               "subtype:'',date:'',week:0,month:0,amount:1,"
                               "invoice_no:'',dup:null,confidence:'high',note:''}],"
                               "count:1,recognized:1,total_amount:1,dupes:[],"
                               "suspects:0,workers:4});};"
                               "window.__runScan(['dummy']).then(function(){"
                               "setTimeout(function(){"
                               "window.__v27b.items=window.__imp.items.length;"
                               "window.__v27b.rows="
                               "document.querySelectorAll('#impBody tr').length;"
                               "window.__v27b.status="
                               "document.getElementById('impStatus').innerText;"
                               "window.__v27b.log="
                               "(document.getElementById('impLog').innerText||'').slice(-80);"
                               "window.pywebview.api.scan_invoices=orig;"
                               "window.__v27b.done=1;},800);});})()")
                    win.evaluate_js(js_v27b)
                    for _ in range(12):
                        time.sleep(1)
                        if win.evaluate_js("window.__v27b && window.__v27b.done"):
                            break
                    info["v27_cancel_ui"] = win.evaluate_js(
                        "JSON.stringify(window.__v27b)")
                    # 后端取消接口本身可用
                    info["v27_cancel_api"] = win.evaluate_js(
                        "(function(){window.__ca='pending';"
                        "window.pywebview.api.cancel_scan().then(function(r){"
                        "window.__ca=JSON.stringify(r)});return 'sent';})()")
                    for _ in range(8):
                        time.sleep(0.5)
                        if win.evaluate_js("window.__ca && window.__ca!=='pending'"):
                            break
                    info["v27_cancel_api"] = win.evaluate_js("window.__ca")
                    # 按钮在识别中显示、结束后隐藏
                    info["v27_stop_btn"] = win.evaluate_js(
                        "!!document.getElementById('stopScan')")

                    # ---------- v2.7：并行度设置接口 ----------
                    js_v27c = ("(function(){window.__v27c={};"
                               "window.pywebview.api.set_scan_workers(6)"
                               ".then(function(r){window.__v27c.set=r;"
                               "return window.pywebview.api.get_settings()})"
                               ".then(function(g){window.__v27c.saved="
                               "g.settings.scan_workers;"
                               "document.getElementById('scanWorkers').value='6';"
                               "window.__applyPrefs(g.settings);"
                               "window.__v27c.ui=document.getElementById('scanWorkers').value;"
                               "return window.pywebview.api.set_scan_workers(0)})"
                               ".then(function(r){window.__v27c.reset=r;window.__v27c.done=1;})"
                               ".catch(function(e){window.__v27c.err=String(e);"
                               "window.__v27c.done=1;});})()")
                    win.evaluate_js(js_v27c)
                    for _ in range(10):
                        time.sleep(1)
                        if win.evaluate_js("window.__v27c && window.__v27c.done"):
                            break
                    info["v27_workers"] = win.evaluate_js(
                        "JSON.stringify(window.__v27c)")
                    info["v27_stop_btn"] = win.evaluate_js(
                        "!!document.getElementById('stopScan')")
                    info["v27_workers_sel"] = win.evaluate_js(
                        "!!document.getElementById('scanWorkers')")

                # 偏好记忆：保存 → 读回 → 回填界面 → 非法目录被过滤
                tmp3 = tempfile.mkdtemp(prefix="pref_")
                js4 = ("(function(){"
                       "window.__p='';"
                       "window.pywebview.api.save_prefs({last_out_root:%s,last_year:2027,"
                       "last_weeks:5,last_team:false,last_mode:'move'})"
                       ".then(function(){return window.pywebview.api.get_settings()})"
                       ".then(function(r){var s=r.settings;window.__applyPrefs(s);"
                       "var wb=document.querySelector('#weeks button.on');"
                       "window.__p=JSON.stringify({saveOk:s.last_out_root===%s,"
                       "out:document.getElementById('outPath').textContent,"
                       "badge:!document.getElementById('outBadge').hidden,"
                       "target:window.__state.target,year:document.getElementById('year').value,"
                       "weeks:wb?wb.dataset.w:'',mode:document.querySelector("
                       "'input[name=mode]:checked').value,"
                       "team:document.getElementById('team').classList.contains('on')})});"
                       "})()" % (json.dumps(tmp3), json.dumps(tmp3)))
                win.evaluate_js(js4)
                time.sleep(3)
                info["prefs"] = win.evaluate_js("window.__p")
                info["prefs_path"] = settings.config_path()
                info["prefs_file_ok"] = os.path.exists(settings.config_path())

                # 目录不存在时应被过滤掉，避免下次打开指向失效路径
                js5 = ("(function(){window.__q='';"
                       "window.pywebview.api.save_prefs({last_out_root:"
                       "\"C:\\\\__no_such_dir__\\\\x\"})"
                       ".then(function(){return window.pywebview.api.get_settings()})"
                       ".then(function(r){window.__q=(r.settings.last_out_root==='')"
                       "?'filtered':'kept'})})()")
                win.evaluate_js(js5)
                time.sleep(2)
                info["prefs_invalid_dir"] = win.evaluate_js("window.__q")
            except Exception as exc:
                info["error"] = str(exc)
            with open(out, "w", encoding="utf-8") as f:
                f.write(json.dumps(info, ensure_ascii=False, indent=2))
            try:
                win.destroy()
            except Exception:
                pass

        threading.Thread(target=probe, daemon=True).start()
        webview.start(debug=False)
        sys.exit(0)

    main()

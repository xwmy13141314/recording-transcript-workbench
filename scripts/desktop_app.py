"""录音转写工作台 · 桌面应用（原生窗口，非浏览器网页）。

数据与音频全部来自本机；通过本地 API 与界面通信，不联网。
打包：见 打包exe.bat / 使用说明.md
"""
from __future__ import annotations

import json
import os
import sys
import threading
from pathlib import Path

import webview

if getattr(sys, "frozen", False):
    ROOT = Path(sys.executable).resolve().parent
    SCRIPTS = ROOT / "scripts"
else:
    SCRIPTS = Path(__file__).resolve().parent
    ROOT = SCRIPTS.parent
sys.path.insert(0, str(SCRIPTS))

from config import DATA, INBOX, ensure_dirs  # noqa: E402
from build_app import build_payload  # noqa: E402 — 顶层导入，确保打包进 exe
import cloud_summary  # noqa: E402,F401 — 顶层导入，确保打包进 exe
from settings import (  # noqa: E402
    load_settings, public_settings, save_settings, scan_recordings, mark_scanned,
    record_dir_path,
)

APP_NAME = "录音转写工作台"
WINDOW = None
LOG = DATA / "启动日志.txt"

PROCESS_STATE = {"running": False, "done": 0, "total": 0, "current": "", "message": ""}
PROCESS_LOCK = threading.Lock()
CLOUD_STATE = {"running": False, "done": 0, "total": 1, "current": "", "message": "", "ok": None, "meeting_id": ""}
CLOUD_LOCK = threading.Lock()


def log(msg: str) -> None:
    try:
        ensure_dirs()
        with LOG.open("a", encoding="utf-8") as f:
            from datetime import datetime
            f.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
    except Exception:
        pass


def _trash(path: Path) -> bool:
    """把文件移入 Windows 回收站（可恢复），失败返回 False。不直接永久删除。"""
    try:
        if not path.exists():
            return True
        if sys.platform != "win32":
            return False
        import ctypes
        from ctypes import wintypes

        class SHFILEOPSTRUCTW(ctypes.Structure):
            _fields_ = [
                ("hwnd", wintypes.HWND),
                ("wFunc", wintypes.UINT),
                ("pFrom", wintypes.LPCWSTR),
                ("pTo", wintypes.LPCWSTR),
                ("fFlags", ctypes.c_uint16),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", wintypes.LPCWSTR),
            ]

        FO_DELETE = 3
        FOF_ALLOWUNDO = 0x40
        FOF_NOCONFIRMATION = 0x10
        FOF_SILENT = 0x4
        op = SHFILEOPSTRUCTW()
        op.hwnd = 0
        op.wFunc = FO_DELETE
        op.pFrom = str(path) + "\0\0"
        op.pTo = None
        op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT
        res = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        return res == 0 and not op.fAnyOperationsAborted
    except Exception as exc:  # noqa: BLE001
        log(f"_trash 失败 {path}: {exc}")
        return False


class Api:
    """暴露给前端的本地 API。所有方法只操作本机文件。"""

    def get_data(self) -> str:
        try:
            return json.dumps(build_payload(), ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"get_data 失败: {exc}")
            return json.dumps({"meetings": [], "audioBase": str(DATA), "error": str(exc)}, ensure_ascii=False)

    def get_settings(self) -> str:
        try:
            return json.dumps(public_settings(), ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"error": str(exc)}, ensure_ascii=False)

    def cloud_summarize(self, meeting_id: str) -> str:
        """后台线程用云端模型重写某场会议的总结，立即返回；用 cloud_status 轮询。

        与录音处理互不阻塞：两者用不同状态，索引写入由文件锁串行化。
        """
        with CLOUD_LOCK:
            if CLOUD_STATE["running"]:
                return json.dumps({"started": False, "error": "已有云端总结在进行中"}, ensure_ascii=False)
            CLOUD_STATE.update(running=True, done=0, total=1, current="", message="准备云端总结…", ok=None, meeting_id=meeting_id)
        threading.Thread(target=self._cloud_worker, args=(meeting_id,), daemon=True).start()
        return json.dumps({"started": True}, ensure_ascii=False)

    def cloud_status(self) -> str:
        with CLOUD_LOCK:
            return json.dumps(dict(CLOUD_STATE), ensure_ascii=False)

    def _cloud_worker(self, meeting_id: str) -> None:
        try:
            from cloud_summary import summarize_remote, to_markdown, attach_speakers
            from config import INDEX
            from settings import mutate_index

            idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {"meetings": []}
            m = next((x for x in idx.get("meetings", []) if x.get("id") == meeting_id), None)
            if not m:
                raise RuntimeError("找不到会议")
            def _report(done, total, message):
                with CLOUD_LOCK:
                    CLOUD_STATE.update(done=done, total=total, message=message)

            _report(0, 1, "云端总结中（仅文字）…")
            obj = summarize_remote(
                m.get("segments", []), title=m.get("title", ""),
                duration=m.get("duration", 0), progress=_report,
            )
            md = to_markdown(obj, m.get("title", ""), m.get("segments", []))
            spath = DATA / m.get("summary", "")
            spath.parent.mkdir(parents=True, exist_ok=True)
            spath.write_text(md, encoding="utf-8")
            inferred = obj.get("speakers") or []
            segs = attach_speakers(m.get("segments", []), obj)
            speaker_map = {i: s["speaker"] for i, s in enumerate(segs) if s.get("speaker")}

            def _merge(latest: dict):
                target = next((x for x in latest.get("meetings", []) if x.get("id") == meeting_id), None)
                if not target:
                    return
                target["cloud_summary"] = True
                target["speakers_inferred"] = inferred
                for i, name in speaker_map.items():
                    if i < len(target.get("segments", [])):
                        target["segments"][i]["speaker"] = name

            mutate_index(_merge)
            # 总结更新后，同步刷新这场会议的长期记忆
            try:
                import memory as memmod
                memmod.ingest_meeting(m)
            except Exception as exc:  # noqa: BLE001
                log(f"云端总结后抽取记忆失败: {exc}")
        except Exception as exc:  # noqa: BLE001
            log(f"cloud_summarize 失败: {exc}")
            with CLOUD_LOCK:
                CLOUD_STATE.update(message="云端总结失败：" + str(exc)[:120], ok=False)
        else:
            with CLOUD_LOCK:
                CLOUD_STATE["ok"] = True
        finally:
            with CLOUD_LOCK:
                CLOUD_STATE.update(running=False, done=1)

    def save_speakers(self, meeting_id: str, mapping_json: str) -> str:
        """保存用户对说话人的手动对应：{段索引: 人名}。"""
        try:
            from settings import mutate_index
            mapping = json.loads(mapping_json) if isinstance(mapping_json, str) else mapping_json
            found = [False]

            def _merge(idx: dict):
                m = next((x for x in idx.get("meetings", []) if x.get("id") == meeting_id), None)
                if not m:
                    return
                found[0] = True
                for k, v in mapping.items():
                    i = int(k)
                    if 0 <= i < len(m.get("segments", [])):
                        m["segments"][i]["speaker"] = v
                m["speakers_confirmed"] = True

            mutate_index(_merge)
            if not found[0]:
                return json.dumps({"ok": False, "error": "找不到会议"}, ensure_ascii=False)
            return json.dumps({"ok": True}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def save_settings(self, cfg_json: str) -> str:
        try:
            cfg = json.loads(cfg_json) if isinstance(cfg_json, str) else cfg_json
            saved = save_settings(cfg)
            return json.dumps({"ok": True, "settings": saved}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def read_clipboard(self) -> str:
        """读取 Windows 剪贴板文本（供 API Key 粘贴用，绕过 WebView2 粘贴限制）。"""
        try:
            import ctypes
            from ctypes import wintypes
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            # 显式签名：64 位下 HANDLE/指针会被默认 c_int 截断，必须声明
            user32.OpenClipboard.argtypes = [wintypes.HWND]
            user32.OpenClipboard.restype = wintypes.BOOL
            user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
            user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
            user32.GetClipboardData.argtypes = [wintypes.UINT]
            user32.GetClipboardData.restype = wintypes.HANDLE
            user32.CloseClipboard.restype = wintypes.BOOL
            kernel32.GlobalLock.argtypes = [wintypes.HANDLE]
            kernel32.GlobalLock.restype = wintypes.LPVOID
            kernel32.GlobalUnlock.argtypes = [wintypes.HANDLE]
            CF_UNICODETEXT = 13
            if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return ""
            if not user32.OpenClipboard(0):
                return ""
            try:
                handle = user32.GetClipboardData(CF_UNICODETEXT)
                if not handle:
                    return ""
                ptr = kernel32.GlobalLock(handle)
                if not ptr:
                    return ""
                try:
                    return ctypes.wstring_at(ptr)
                finally:
                    kernel32.GlobalUnlock(handle)
            finally:
                user32.CloseClipboard()
        except Exception as exc:  # noqa: BLE001
            log(f"read_clipboard 失败: {exc}")
            return ""

    def choose_folder(self) -> str:
        """打开系统文件夹选择框，返回选中的路径（取消返回空）。"""
        try:
            result = WINDOW.create_file_dialog(webview.FOLDER_DIALOG) if WINDOW else None
            if result:
                return str(result[0]) if isinstance(result, (list, tuple)) else str(result)
            return ""
        except Exception as exc:  # noqa: BLE001
            log(f"choose_folder 失败: {exc}")
            return ""

    def open_folder(self, which: str = "record") -> str:
        try:
            cfg = load_settings()
            target = record_dir_path(cfg) if which == "record" else DATA
            target.mkdir(parents=True, exist_ok=True)
            os.startfile(str(target))  # noqa: S606 — Windows 资源管理器
            return "ok"
        except Exception as exc:  # noqa: BLE001
            return str(exc)

    def scan(self) -> str:
        try:
            return json.dumps(scan_recordings(), ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"scan 失败: {exc}")
            return json.dumps({"error": str(exc), "new": [], "new_count": 0}, ensure_ascii=False)

    def process_status(self) -> str:
        """返回当前处理进度（前端轮询用）。"""
        with PROCESS_LOCK:
            return json.dumps(dict(PROCESS_STATE), ensure_ascii=False)

    def process_new(self, keys_json: str) -> str:
        """后台线程处理新录音，立即返回；用 process_status 轮询进度。"""
        keys = json.loads(keys_json) if isinstance(keys_json, str) else keys_json
        with PROCESS_LOCK:
            if PROCESS_STATE["running"]:
                return json.dumps({"started": False, "error": "已有任务在处理中"}, ensure_ascii=False)
            PROCESS_STATE.update(running=True, done=0, total=len(keys), current="", message="准备中…")
        threading.Thread(target=self._process_worker, args=(keys,), daemon=True).start()
        return json.dumps({"started": True, "total": len(keys)}, ensure_ascii=False)

    def _process_worker(self, keys) -> None:
        done, failed = [], []
        try:
            from process import load_index, process_one
            from transcribe import Transcriber
            from settings import load_scan_state, save_scan_state

            ensure_dirs()
            idx = load_index()
            with PROCESS_LOCK:
                PROCESS_STATE["message"] = "加载本机转写模型…"
            tr = Transcriber()
            state = load_scan_state()
            for i, key in enumerate(keys):
                path = key.rsplit("|", 1)[0]
                p = Path(path)
                with PROCESS_LOCK:
                    PROCESS_STATE["current"] = p.name
                    PROCESS_STATE["message"] = f"转写中 {i + 1}/{len(keys)}"
                if not p.exists():
                    failed.append(f"文件不存在: {p}")
                    continue
                try:
                    process_one(p, tr, idx)
                    state.setdefault("files", {})[key] = {"at": "processed"}
                    done.append(p.name)
                except Exception as exc:  # noqa: BLE001
                    failed.append(f"{p.name}: {exc}")
                with PROCESS_LOCK:
                    PROCESS_STATE["done"] = i + 1
            from datetime import datetime
            state["last_scan"] = datetime.now().isoformat(timespec="seconds")
            save_scan_state(state)
            # 新录音转写归档后，把它们的总结沉淀进记忆库
            try:
                import memory as memmod
                from config import INDEX as _IDX
                latest = json.loads(_IDX.read_text(encoding="utf-8")) if _IDX.exists() else {"meetings": []}
                done_set = set(done)
                for m in latest.get("meetings", []):
                    if m.get("title", "") in done_set or (m.get("source", "") in done_set):
                        memmod.ingest_meeting(m)
            except Exception as exc:  # noqa: BLE001
                log(f"处理新录音后抽取记忆失败: {exc}")
        except Exception as exc:  # noqa: BLE001
            log(f"process_new 失败: {exc}")
            failed.append(str(exc))
        finally:
            with PROCESS_LOCK:
                PROCESS_STATE.update(running=False, message="完成" if not failed else "部分失败",
                                     done=PROCESS_STATE["total"])
            try:
                if WINDOW:
                    WINDOW.evaluate_js(f"window.__processResult={json.dumps({'done':done,'failed':failed,'count':len(done)}, ensure_ascii=False)}; window.onProcessFinished && window.onProcessFinished(window.__processResult);")
            except Exception as exc:  # noqa: BLE001
                log(f"回调前端失败: {exc}")

    def open_audio(self, rel_path: str) -> str:
        p = DATA / rel_path
        if not p.exists():
            return f"文件不存在: {p}"
        try:
            os.startfile(str(p))  # noqa: S606
            return "ok"
        except Exception as exc:  # noqa: BLE001
            return str(exc)

    def export_meeting(self, meeting_id: str, kind: str = "summary") -> str:
        """导出会议资料到本机指定位置。

        kind: summary(总结.md) / transcript(逐字稿.md) / audio(原音) / all(zip 打包)。
        使用系统「另存为」对话框，用户选路径后复制；取消返回空。
        """
        import shutil
        import zipfile
        from config import INDEX

        def _safe(name: str) -> str:
            s = "".join(c if c not in '<>:"/\\|?*' else "_" for c in str(name or ""))
            return s.strip() or "会议"

        try:
            idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {"meetings": []}
            m = next((x for x in idx.get("meetings", []) if x.get("id") == meeting_id), None)
            if not m:
                return json.dumps({"ok": False, "error": "找不到会议"}, ensure_ascii=False)

            base = _safe(m.get("title") or m.get("date") or "会议")
            summary_p = DATA / m.get("summary", "")
            transcript_p = DATA / m.get("transcript", "")
            audio_p = DATA / m.get("audio", "")

            if kind == "summary":
                src, default, ftypes = summary_p, base + "_总结.md", ["Markdown 文件 (*.md)", "所有文件 (*.*)"]
            elif kind == "transcript":
                src, default, ftypes = transcript_p, base + "_逐字稿.md", ["Markdown 文件 (*.md)", "所有文件 (*.*)"]
            elif kind == "audio":
                src, default, ftypes = audio_p, audio_p.name or (base + audio_p.suffix), ["音频文件 (*.m4a *.mp3 *.wav *.flac)", "所有文件 (*.*)"]
            elif kind == "all":
                src, default, ftypes = None, base + "_资料包.zip", ["ZIP 压缩包 (*.zip)", "所有文件 (*.*)"]
            else:
                return json.dumps({"ok": False, "error": "未知的导出类型"}, ensure_ascii=False)

            if kind != "all" and not src.exists():
                return json.dumps({"ok": False, "error": "源文件不存在"}, ensure_ascii=False)
            if kind == "all" and not any(p.exists() for p in (summary_p, transcript_p, audio_p)):
                return json.dumps({"ok": False, "error": "没有可导出的资料"}, ensure_ascii=False)

            if not WINDOW:
                return json.dumps({"ok": False, "error": "窗口未就绪"}, ensure_ascii=False)
            result = WINDOW.create_file_dialog(
                webview.SAVE_DIALOG, save_filename=default, file_types=tuple(ftypes)
            )
            if not result:
                return json.dumps({"ok": False, "cancelled": True}, ensure_ascii=False)
            target = Path(result[0] if isinstance(result, (list, tuple)) else result)
            target.parent.mkdir(parents=True, exist_ok=True)

            if kind == "all":
                if target.suffix.lower() != ".zip":
                    target = target.with_suffix(".zip")
                with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
                    for p, label in ((summary_p, "会议总结.md"), (transcript_p, "逐字稿.md"), (audio_p, "")):
                        if p.exists():
                            zf.write(p, label or p.name)
            else:
                shutil.copy2(str(src), str(target))

            log(f"导出成功: {kind} -> {target}")
            return json.dumps({"ok": True, "path": str(target)}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"export_meeting 失败: {exc}")
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def get_memory(self) -> str:
        """读取记忆库视图：待办/人物/项目/统计。"""
        try:
            import memory as memmod
            return json.dumps(memmod.get_memory_view(), ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"get_memory 失败: {exc}")
            return json.dumps({"items": [], "people": [], "projects": [], "stats": {}, "error": str(exc)}, ensure_ascii=False)

    def rebuild_memory(self) -> str:
        """对全部会议重建记忆库（保留用户改过的状态）。"""
        try:
            import memory as memmod
            r = memmod.ingest_all()
            log(f"记忆库重建: {r}")
            return json.dumps({"ok": True, **r}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"rebuild_memory 失败: {exc}")
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def extract_memory(self, meeting_id: str) -> str:
        """对单场会议抽取记忆并合并（供手动触发/新会议后调用）。"""
        try:
            import memory as memmod
            from config import INDEX
            idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {"meetings": []}
            m = next((x for x in idx.get("meetings", []) if x.get("id") == meeting_id), None)
            if not m:
                return json.dumps({"ok": False, "error": "找不到会议"}, ensure_ascii=False)
            r = memmod.ingest_meeting(m)
            return json.dumps({"ok": True, **r}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"extract_memory 失败: {exc}")
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def update_memory_item(self, item_id: str, status: str = "", note: str = "") -> str:
        """更新记忆条目的状态/备注。"""
        try:
            import memory as memmod
            r = memmod.update_item(item_id, status or None, note if note != "" else None)
            return json.dumps(r, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"update_memory_item 失败: {exc}")
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def get_reminders(self, days: int = 14) -> str:
        """主动回顾：哪些旧事因最近会议重新变得重要。"""
        try:
            import memory as memmod
            rem = memmod.compute_reminders(days=int(days or 14))
            return json.dumps({"reminders": rem}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"get_reminders 失败: {exc}")
            return json.dumps({"reminders": [], "error": str(exc)}, ensure_ascii=False)

    def mark_reminders_seen(self, ids_json: str) -> str:
        """标记提醒已查看，进入冷却期避免反复打扰。"""
        try:
            import memory as memmod
            ids = json.loads(ids_json) if isinstance(ids_json, str) else ids_json
            memmod.mark_surfaced(ids or [])
            return json.dumps({"ok": True}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"mark_reminders_seen 失败: {exc}")
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def delete_meeting(self, meeting_id: str, delete_source: bool = False) -> str:
        """删除一场会议：索引条目 + 归档文件（转写/总结/音频）+ 记忆条目。

        文件移入 Windows 回收站（可恢复），不永久删除。
        delete_source=True 时同时删除录音目录里的源文件。
        """
        try:
            from config import INDEX
            from settings import load_scan_state, save_scan_state, mutate_index
            import memory as memmod

            idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {"meetings": []}
            m = next((x for x in idx.get("meetings", []) if x.get("id") == meeting_id), None)
            if not m:
                return json.dumps({"ok": False, "error": "找不到会议"}, ensure_ascii=False)

            removed, errors = [], []
            data_root = DATA.resolve()

            # 1) 归档文件（转写/总结/音频副本），仅允许 DATA 目录内
            for key in ("audio", "transcript", "summary"):
                rel = m.get(key) or ""
                if not rel:
                    continue
                p = (DATA / rel)
                try:
                    p = p.resolve()
                    p.relative_to(data_root)
                except (ValueError, OSError):
                    errors.append(f"路径不在工作台目录内，跳过：{rel}")
                    continue
                if p.exists():
                    if _trash(p):
                        removed.append(str(p))
                    else:
                        errors.append(f"无法移入回收站：{p.name}")

            # 2) 源录音文件（可选）
            src_removed = ""
            delete_source = delete_source in (True, 1, "1", "true", "True")
            if delete_source:
                state = load_scan_state()
                files = state.get("files", {})
                src_name = m.get("source") or ""
                size = m.get("size")
                for k in list(files.keys()):
                    if src_name and src_name in k and (size is None or k.endswith(f"|{size}")):
                        sp = Path(k.rsplit("|", 1)[0])
                        if sp.exists():
                            if _trash(sp):
                                src_removed = str(sp)
                                removed.append(str(sp))
                            else:
                                errors.append(f"无法移入回收站：{sp.name}")
                        files.pop(k, None)
                save_scan_state(state)

            # 3) 移除索引条目（文件锁内）
            def _drop(latest: dict):
                latest["meetings"] = [x for x in latest.get("meetings", []) if x.get("id") != meeting_id]

            mutate_index(_drop)

            # 4) 清理记忆库
            mem_res = {"removed_items": 0}
            try:
                mem_res = memmod.remove_meeting(meeting_id)
            except Exception as exc:  # noqa: BLE001
                errors.append(f"记忆库清理失败：{exc}")

            log(f"删除会议成功: {meeting_id} | 文件 {len(removed)} 个 | 记忆 {mem_res.get('removed_items', 0)} 条")
            return json.dumps({
                "ok": True, "removed_files": removed, "removed_items": mem_res.get("removed_items", 0),
                "source_removed": src_removed, "errors": errors,
            }, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"delete_meeting 失败: {exc}")
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def export_batch(self, meeting_ids_json: str, kinds_json: str) -> str:
        """批量导出多场会议资料，按日期分目录打包成一个 zip。

        meeting_ids_json: JSON 数组，会议 id 列表
        kinds_json: JSON 数组，可选 summary/transcript/audio
        """
        import zipfile
        from config import INDEX

        def _safe(name: str) -> str:
            s = "".join(c if c not in '<>:"/\\|?*' else "_" for c in str(name or ""))
            return s.strip() or "会议"

        try:
            ids = json.loads(meeting_ids_json) if isinstance(meeting_ids_json, str) else meeting_ids_json
            kinds = json.loads(kinds_json) if isinstance(kinds_json, str) else kinds_json
            if not ids:
                return json.dumps({"ok": False, "error": "没有选中任何会议"}, ensure_ascii=False)
            kinds = [k for k in kinds if k in ("summary", "transcript", "audio")] or ["summary"]
            idx = json.loads(INDEX.read_text(encoding="utf-8")) if INDEX.exists() else {"meetings": []}
            by_id = {x.get("id"): x for x in idx.get("meetings", [])}
            picked = [by_id[i] for i in ids if i in by_id]
            if not picked:
                return json.dumps({"ok": False, "error": "选中的会议都不存在"}, ensure_ascii=False)

            if not WINDOW:
                return json.dumps({"ok": False, "error": "窗口未就绪"}, ensure_ascii=False)
            from datetime import datetime
            default = f"会议资料批量导出_{datetime.now():%Y%m%d}.zip"
            result = WINDOW.create_file_dialog(
                webview.SAVE_DIALOG, save_filename=default,
                file_types=(("ZIP 压缩包 (*.zip)", "所有文件 (*.*)")),
            )
            if not result:
                return json.dumps({"ok": False, "cancelled": True}, ensure_ascii=False)
            target = Path(result[0] if isinstance(result, (list, tuple)) else result)
            target.parent.mkdir(parents=True, exist_ok=True)
            if target.suffix.lower() != ".zip":
                target = target.with_suffix(".zip")

            count = 0
            with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
                for m in picked:
                    date = _safe(m.get("record_date") or m.get("date") or "未标日期")
                    base = _safe(m.get("title") or "会议")
                    folder = f"{date}/{date}_{base}"
                    for kind, path_key, label in (
                        ("summary", "summary", "会议总结.md"),
                        ("transcript", "transcript", "逐字稿.md"),
                        ("audio", "audio", ""),
                    ):
                        if kind not in kinds:
                            continue
                        p = DATA / m.get(path_key, "")
                        if p.exists():
                            zf.write(p, f"{folder}/{label or p.name}")
                            count += 1
            log(f"批量导出成功: {len(picked)} 场 / {count} 文件 -> {target}")
            return json.dumps({"ok": True, "path": str(target),
                               "meetings": len(picked), "files": count}, ensure_ascii=False)
        except Exception as exc:  # noqa: BLE001
            log(f"export_batch 失败: {exc}")
            return json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False)

    def quit(self) -> None:
        if WINDOW:
            WINDOW.destroy()


def html_path() -> Path:
    ensure_dirs()
    out = DATA / "工作台.html"
    if not out.exists():
        from build_app import main as build_main
        build_main()
    return out


def main() -> None:
    global WINDOW
    try:
        log(f"启动 ROOT={ROOT}")
        from build_app import main as build_main
        build_main()
        log("界面已重建")
        path = html_path()
        log(f"加载 {path}")
        WINDOW = webview.create_window(
            APP_NAME,
            url=path.as_uri(),
            js_api=Api(),
            width=1360,
            height=860,
            min_size=(1024, 640),
            resizable=True,
            background_color="#F5F5F7",
        )
        log("窗口已创建，进入事件循环")
        webview.start()
        log("事件循环结束")
    except Exception as exc:  # noqa: BLE001
        log(f"启动失败: {type(exc).__name__}: {exc}")
        raise


if __name__ == "__main__":
    main()

"""研究缺口挖掘助手 MVP — Python 标准库 HTTP 服务。

启动：python3 server.py（或 ./run.sh）
环境变量见 README.md。
"""
import cgi
import hmac
import json
import os
import re
import shutil
import socket
import tempfile
import threading
import traceback
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import db
import llm
import pipeline

VERSION = "0.5"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
STATIC_DIR = os.path.join(BASE_DIR, "static")
APP_PORT = int(os.environ.get("APP_PORT") or 8080)
APP_TOKEN = (os.environ.get("APP_TOKEN") or "").strip()
MAX_JSON_BODY = 2 * 1024 * 1024

_ACTIVE = set()
_ACTIVE_LOCK = threading.Lock()


class ApiError(Exception):
    def __init__(self, code, message, status=400, details=None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details


def _batch_or_error(conn, batch_id):
    batch = db.get_batch(conn, batch_id)
    if not batch:
        raise ApiError("BAD_STATE", "批次不存在或已过期。", 404)
    return batch


def _ensure_not_running(batch):
    if batch.get("status") in ("parsing", "extracting"):
        raise ApiError("ANALYSIS_RUNNING", "分析正在进行，请等待完成或先取消。", 409)


def _ensure_mutable(batch):
    _ensure_not_running(batch)
    if batch.get("status") not in ("ready", "failed"):
        raise ApiError("BAD_STATE", "当前批次状态不可修改，请先完成分析。", 409)


def _start_worker(batch_id, target, *args):
    with _ACTIVE_LOCK:
        if batch_id in _ACTIVE:
            return False
        _ACTIVE.add(batch_id)

    def run():
        try:
            target(batch_id, *args)
        finally:
            with _ACTIVE_LOCK:
                _ACTIVE.discard(batch_id)

    thread = threading.Thread(target=run, name="analysis-%s" % batch_id, daemon=True)
    thread.start()
    return True


def _batch_payload(batch):
    data = dict(batch)
    data["confirmed"] = bool(data.get("confirmed_at"))
    data["demo"] = bool(data.get("demo"))
    data["canceled"] = bool(data.get("canceled"))
    data["cost_limit_hit"] = bool(data.get("cost_limit_hit"))
    return data


def _record_interrupted_upload(mode="quick", received=0, declared=0, reason=""):
    """E-11：为中断的上传保留一条可追溯会话，提示客户端清单仍应保留并可重传。"""
    batch_id = db.new_id("b")
    now = db.utcnow()
    warning = (
        "上传中断：已接收 %d/%d 字节。浏览器端已选文件清单仍保留（客户端未清空时），"
        "请重新上传或重试；服务端已记录本次中断会话。%s"
        % (received, declared, ("原因：" + reason) if reason else "")
    )
    conn = db.connect()
    try:
        conn.execute(
            "INSERT INTO batches (id, mode, status, stage, progress, current_file, created_at, updated_at, "
            "uploaded, valid, unique_count, analyzed, failed, duplicate, error, warning, canceled, demo, "
            "llm_mode, llm_model, confirmed_at, cost_limit_cny) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                batch_id, mode, "failed", "上传中断", 0, "", now, now,
                0, 0, 0, 0, 0, 0,
                "UPLOAD_INTERRUPTED：上传未完成（已接收 %d/%d 字节），请重传。" % (received, declared),
                warning, 0, 0, llm.get_config()["mode"], llm.get_config()["model"] or "", "",
                llm.get_cost_config()["budget_cny"],
            ),
        )
        conn.commit()
    finally:
        db.close_quietly(conn)
    return batch_id


def _paper_payload(paper, theme_map=None, suggestion=True):
    data = dict(paper)
    data["theme"] = (theme_map or {}).get(paper["id"], "未分类")
    data["garbled"] = paper.get("text_quality") == "garbled"
    if suggestion and paper.get("parse_status") == "failed":
        data["suggestion"] = pipeline._suggestion_for_error(paper.get("error"))
    return data


def _theme_map(conn, batch_id):
    mapping = {}
    for theme in db.list_themes(conn, batch_id):
        for paper_id in theme.get("paper_ids") or []:
            mapping[paper_id] = theme["name"]
    return mapping


def _evidence_payload(conn, batch_id):
    evidence = db.list_evidence(conn, batch_id)
    theme_map = _theme_map(conn, batch_id)
    for ev in evidence:
        ev["field_label"] = pipeline.FIELD_LABELS.get(ev["field"], ev["field"])
        ev["theme"] = theme_map.get(ev["paper_id"], "未分类")
        ev["garbled"] = ev.get("text_quality") == "garbled"
        ev["paper_partial"] = ev.get("parse_status") == "partial"
    return evidence


def _read_json(handler):
    try:
        length = int(handler.headers.get("Content-Length") or 0)
    except ValueError:
        length = 0
    if length <= 0:
        return {}
    if length > MAX_JSON_BODY:
        raise ApiError("BAD_STATE", "请求体过大。", 413)
    raw = handler.rfile.read(length)
    try:
        data = json.loads(raw.decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        raise ApiError("BAD_STATE", "请求体不是有效 JSON。", 400)
    if not isinstance(data, dict):
        raise ApiError("BAD_STATE", "请求体必须是 JSON 对象。", 400)
    return data


def _decode_upload_filename(name):
    """浏览器 multipart 的中文文件名常以 UTF-8 原始字节到达；cgi 可能按 latin-1 解码。"""
    if not name:
        return name
    try:
        if any(ord(char) > 127 for char in name):
            repaired = name.encode("latin-1").decode("utf-8")
            if repaired:
                return repaired
    except (UnicodeEncodeError, UnicodeDecodeError):
        pass
    return name


def _safe_filename(name):
    name = (name or "").replace("\\", "/").split("/")[-1].replace("\x00", "").strip()
    if not name:
        return "document.pdf"
    return name[:180]


def _multipart_boundary(content_type):
    match = re.search(r'boundary=(?:"([^"]+)"|([^;]+))', content_type or "", re.I)
    if not match:
        return ""
    return (match.group(1) or match.group(2) or "").strip()


class Handler(BaseHTTPRequestHandler):
    server_version = "GapMinerMVP/0.1"
    protocol_version = "HTTP/1.1"

    # ------------------------------------------------------------------ util
    def log_message(self, fmt, *args):
        path = (self.path or "").split("?", 1)[0]
        print("[%s] %s %s" % (self.log_date_time_string(), self.command, path), flush=True)

    def _send(self, status, body, content_type, extra_headers=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for key, value in (extra_headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def _json(self, payload, status=200):
        self._send(status, json.dumps(payload, ensure_ascii=False), "application/json; charset=utf-8")

    def _error(self, code, message, status=400, details=None):
        payload = {"error": {"code": code, "message": message}}
        if details is not None:
            payload["error"]["details"] = details
        self._json(payload, status)

    def _authorized(self, parsed):
        if not APP_TOKEN:
            return True
        provided = self.headers.get("X-App-Token") or ""
        if not provided:
            values = urllib.parse.parse_qs(parsed.query).get("token") or []
            provided = values[0] if values else ""
        return bool(provided) and hmac.compare_digest(provided, APP_TOKEN)

    def _dispatch(self, method):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        if path != "/api/health" and path.startswith("/api/") and not self._authorized(parsed):
            self._error("UNAUTHORIZED", "需要访问口令：请在请求头 X-App-Token 或 URL 参数 token 中提供。", 401)
            return
        try:
            if path.startswith("/api/"):
                self._handle_api(method, path, parsed)
            else:
                if method != "GET":
                    self._error("BAD_STATE", "静态资源只支持 GET。", 405)
                    return
                self._handle_static(path)
        except ApiError as exc:
            self._error(exc.code, exc.message, exc.status, exc.details)
        except pipeline.PipelineError as exc:
            self._error(exc.code, exc.message, exc.http_status, exc.details)
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:
            traceback.print_exc()
            self._error("INTERNAL", "服务器内部错误：%s" % str(exc)[:300], 500)

    def do_GET(self):
        self._dispatch("GET")

    def do_POST(self):
        self._dispatch("POST")

    def do_PATCH(self):
        self._dispatch("PATCH")

    def do_DELETE(self):
        self._dispatch("DELETE")

    # ------------------------------------------------------------------ api
    def _handle_api(self, method, path, parsed):
        segments = [segment for segment in path.split("/") if segment]
        # /api/health
        if segments == ["api", "health"] and method == "GET":
            self._json({"ok": True, "version": VERSION, "pdftext_ready": os.path.exists(pipeline.PDFTEXT_BIN)})
            return
        if segments == ["api", "config"] and method == "GET":
            cfg = llm.get_config()
            self._json({
                "version": VERSION,
                "llm_mode": cfg["mode"],
                "llm_configured": cfg["configured"],
                "model": cfg["model"] or "",
                "demo_available": True,
                "app_token_required": bool(APP_TOKEN),
                "limits": {
                    "files_min": pipeline.MIN_FILES,
                    "files_max": pipeline.MAX_FILES,
                    "file_mb": pipeline.MAX_FILE_BYTES // (1024 * 1024),
                    "batch_mb": pipeline.MAX_BATCH_BYTES // (1024 * 1024),
                    "pages_max": pipeline.MAX_PAGES,
                    "parse_timeout": pipeline.PARSE_TIMEOUT,
                },
                "cost": {
                    "budget_cny": cfg["budget_cny"],
                    "price_input_per_1k": cfg["price_input_per_1k"],
                    "price_output_per_1k": cfg["price_output_per_1k"],
                    "mock_estimate": cfg["mode"] == "mock",
                },
            })
            return
        if segments == ["api", "batches"] and method == "POST":
            self._handle_upload()
            return
        if segments == ["api", "demo"] and method == "POST":
            self._handle_demo()
            return
        if len(segments) == 4 and segments[0] == "api" and segments[1] == "batches":
            batch_id, action = segments[2], segments[3]
            if action == "analyze" and method == "POST":
                self._handle_analyze(batch_id)
                return
            if action == "status" and method == "GET":
                self._handle_status(batch_id)
                return
            if action == "papers" and method == "GET":
                self._handle_papers(batch_id)
                return
            if action == "evidence" and method == "GET":
                self._handle_evidence(batch_id)
                return
            if action == "gaps" and method == "GET":
                self._handle_gaps(batch_id)
                return
            if action == "topics" and method == "GET":
                self._handle_topics(batch_id)
                return
            if action == "search" and method == "GET":
                query = (urllib.parse.parse_qs(parsed.query).get("q") or [""])[0]
                self._json(pipeline.search_batch(batch_id, query))
                return
            if action == "confirm" and method == "POST":
                self._handle_confirm(batch_id)
                return
            if action == "export" and method == "GET":
                self._handle_export(batch_id)
                return
            if action == "cancel" and method == "POST":
                self._handle_cancel(batch_id)
                return
            if action == "retry" and method == "POST":
                self._handle_retry(batch_id)
                return
        if len(segments) == 5 and segments[0] == "api" and segments[1] == "batches" \
                and segments[3] == "duplicates" and segments[4] == "keep" and method == "POST":
            self._handle_keep_duplicate(segments[2])
            return
        if len(segments) == 5 and segments[0] == "api" and segments[1] == "batches" \
                and segments[4] == "generate" and segments[3] == "topics" and method == "POST":
            self._handle_generate_topics(segments[2])
            return
        if len(segments) == 3 and segments[0] == "api" and segments[1] == "batches" and method == "DELETE":
            self._handle_delete_batch(segments[2])
            return
        if len(segments) == 3 and segments[0] == "api" and segments[1] == "gaps" and method == "PATCH":
            self._handle_patch_gap(segments[2])
            return
        if len(segments) == 3 and segments[0] == "api" and segments[1] == "topics" and method == "PATCH":
            self._handle_patch_topic(segments[2])
            return
        if len(segments) == 3 and segments[0] == "api" and segments[1] == "papers" and method == "DELETE":
            self._handle_delete_paper(segments[2])
            return
        if len(segments) == 3 and segments[0] == "api" and segments[1] == "evidence" and method == "PATCH":
            self._handle_patch_evidence(segments[2])
            return
        if len(segments) == 4 and segments[0] == "api" and segments[1] == "evidence" \
                and segments[3] == "page" and method == "GET":
            self._handle_evidence_page(segments[2])
            return
        if len(segments) == 4 and segments[0] == "api" and segments[1] == "papers" \
                and segments[3] == "pdf" and method == "GET":
            self._handle_pdf(segments[2])
            return
        raise ApiError("BAD_STATE", "接口不存在：%s %s" % (method, path), 404)

    # ---------------------------------------------------------------- upload
    def _handle_upload(self):
        content_type = self.headers.get("Content-Type") or ""
        try:
            content_length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            content_length = 0
        if not content_type.lower().startswith("multipart/form-data"):
            if content_length <= 0:
                raise ApiError("TOO_FEW_FILES", "未选择文件；主线要求 31–60 篇 PDF。", 400)
            raise ApiError("INVALID_FILE", "请使用 multipart/form-data 上传 PDF 文件。", 400)
        boundary = _multipart_boundary(content_type)
        if not boundary:
            raise ApiError("INVALID_FILE", "上传请求缺少 multipart boundary。", 400)
        if content_length > pipeline.MAX_BATCH_BYTES + 10 * 1024 * 1024:
            self.close_connection = True
            raise ApiError("INVALID_FILE", "批次总大小超过 500MB 上限，请分批或压缩后重试。", 400)
        if content_length <= 0:
            raise ApiError("TOO_FEW_FILES", "未选择文件；主线要求 31–60 篇 PDF。", 400)

        # 自行读取完整请求体：可检测 D-02b 空 multipart / X-02 上传中断，避免 cgi 在 socket 上阻塞。
        spool = tempfile.SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")
        received = 0
        truncated = False
        read_error = ""
        remaining = content_length
        try:
            self.connection.settimeout(15)
            while remaining > 0:
                chunk = self.rfile.read(min(65536, remaining))
                if not chunk:
                    truncated = True
                    break
                spool.write(chunk)
                received += len(chunk)
                remaining -= len(chunk)
        except (socket.timeout, ConnectionError, OSError) as exc:
            truncated = True
            read_error = str(exc)
        finally:
            try:
                self.connection.settimeout(None)
            except OSError:
                pass
        if truncated or received < content_length:
            try:
                spool.close()
            except Exception:
                pass
            batch_id = _record_interrupted_upload(
                mode="quick", received=received, declared=content_length,
                reason=read_error or "客户端提前断开连接",
            )
            self.close_connection = True
            raise ApiError(
                "UPLOAD_INTERRUPTED",
                "上传中断：已接收 %d/%d 字节。已选文件清单应保留在浏览器中，请检查网络后重传；"
                "服务端已记录本次中断会话（%s）。" % (received, content_length, batch_id),
                400,
                {"batch_id": batch_id, "received": received, "declared": content_length},
            )

        spool.seek(0, 2)
        body_size = spool.tell()
        spool.seek(0)
        head = spool.read(min(65536, body_size))
        spool.seek(max(0, body_size - 4096))
        tail = spool.read(4096)
        closing = b"--" + boundary.encode("utf-8", "replace") + b"--"
        if b"Content-Disposition" not in head:
            spool.close()
            raise ApiError("TOO_FEW_FILES", "未选择文件；主线要求 31–60 篇 PDF。", 400)
        if closing not in tail:
            spool.close()
            self.close_connection = True
            raise ApiError("UPLOAD_INTERRUPTED", "上传数据不完整（缺少结束 boundary），请重传。", 400)
        spool.seek(0)
        try:
            form = cgi.FieldStorage(
                fp=spool,
                headers=self.headers,
                environ={
                    "REQUEST_METHOD": "POST",
                    "CONTENT_TYPE": content_type,
                    "CONTENT_LENGTH": str(received),
                },
            )
            mode = form.getvalue("mode") or "quick"
            if mode not in ("quick", "fine"):
                mode = "quick"
            raw_items = form["files"] if "files" in form else []
        except Exception as exc:
            spool.close()
            raise ApiError("INVALID_FILE", "上传表单解析失败：%s" % exc, 400)
        if not isinstance(raw_items, list):
            raw_items = [raw_items]
        files = [item for item in raw_items if getattr(item, "filename", None)]
        if not files:
            spool.close()
            raise ApiError("TOO_FEW_FILES", "未选择文件；主线要求 31–60 篇 PDF。", 400)
        invalid = []
        total_size = 0
        for item in files:
            filename = _safe_filename(_decode_upload_filename(item.filename))
            if not filename.lower().endswith(".pdf"):
                invalid.append({"filename": filename, "reason": "非 PDF 文件"})
                continue
            try:
                item.file.seek(0, 2)
                size = item.file.tell()
                item.file.seek(0)
            except Exception:
                size = int(getattr(item, "length", 0) or 0)
            if size <= 0:
                invalid.append({"filename": filename, "reason": "空文件"})
                continue
            if size > pipeline.MAX_FILE_BYTES:
                invalid.append({"filename": filename, "reason": "单文件超过 50MB"})
                continue
            header = item.file.read(5)
            item.file.seek(0)
            if header != b"%PDF-":
                invalid.append({"filename": filename, "reason": "文件内容不是有效 PDF"})
                continue
            total_size += size
        if invalid:
            spool.close()
            raise ApiError("INVALID_FILE", "存在无法接受的文件，请移除或替换后重试。", 400, invalid)
        if len(files) < pipeline.MIN_FILES:
            spool.close()
            raise ApiError("TOO_FEW_FILES", "当前 %d 篇，少于 31 篇；主线要求 31–60 篇 PDF。" % len(files), 400)
        if len(files) > pipeline.MAX_FILES:
            spool.close()
            raise ApiError("TOO_MANY_FILES", "当前 %d 篇，超过 60 篇上限；请移除多余文件。" % len(files), 400)
        if total_size > pipeline.MAX_BATCH_BYTES:
            spool.close()
            raise ApiError("INVALID_FILE", "批次总大小超过 500MB 上限，请分批或压缩后重试。", 400)
        batch_id = db.new_id("b")
        upload_dir = os.path.join(db.DATA_DIR, "uploads", batch_id)
        os.makedirs(upload_dir, exist_ok=True)
        saved = []
        try:
            for item in files:
                filename = _safe_filename(_decode_upload_filename(item.filename))
                base, ext = os.path.splitext(filename)
                candidate = filename
                counter = 2
                while os.path.exists(os.path.join(upload_dir, candidate)):
                    candidate = "%s_%d%s" % (base, counter, ext)
                    counter += 1
                destination = os.path.join(upload_dir, candidate)
                item.file.seek(0)
                with open(destination, "wb") as handle:
                    shutil.copyfileobj(item.file, handle)
                saved.append((filename, candidate, destination, os.path.getsize(destination)))
        except Exception as exc:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise ApiError("INVALID_FILE", "文件保存失败：%s" % exc, 500)
        now = db.utcnow()
        conn = db.connect()
        try:
            conn.execute(
                "INSERT INTO batches (id, mode, status, stage, progress, current_file, created_at, updated_at, "
                "uploaded, valid, unique_count, analyzed, failed, duplicate, error, warning, canceled, demo, "
                "llm_mode, llm_model, confirmed_at, cost_limit_cny) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch_id, mode, "uploaded", "等待分析", 0, "", now, now,
                    len(files), len(files), 0, 0, 0, 0, "", "", 0, 0,
                    llm.get_config()["mode"], llm.get_config()["model"] or "", "",
                    llm.get_cost_config()["budget_cny"],
                ),
            )
            for original, stored, path, size in saved:
                conn.execute(
                    "INSERT INTO papers (id, batch_id, filename, original_name, title, authors, year, "
                    "language, page_count, analyzed_pages, parse_status, error, duplicate_of, size_bytes, "
                    "doi, file_path, mtime, text_chars) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        db.new_id("p"), batch_id, stored, original, "", "", None, "",
                        0, 0, "pending", "", "", size, "", path,
                        os.path.getmtime(path), 0,
                    ),
                )
            conn.commit()
            batch_payload = _batch_payload(db.get_batch(conn, batch_id))
        except Exception:
            shutil.rmtree(upload_dir, ignore_errors=True)
            raise
        finally:
            db.close_quietly(conn)
        try:
            spool.close()
        except Exception:
            pass
        self._json({
            "batch_id": batch_id,
            "batch": batch_payload,
            "mode": mode,
        }, 201)

    def _handle_demo(self):
        body = _read_json(self)
        mode = body.get("mode") or "quick"
        if mode not in ("quick", "fine"):
            mode = "quick"
        batch_id = db.new_id("b")
        now = db.utcnow()
        conn = db.connect()
        try:
            conn.execute(
                "INSERT INTO batches (id, mode, status, stage, progress, current_file, created_at, updated_at, "
                "uploaded, valid, unique_count, analyzed, failed, duplicate, error, warning, canceled, demo, "
                "llm_mode, llm_model, confirmed_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    batch_id, mode, "uploaded", "载入演示数据", 0, "", now, now,
                    0, 0, 0, 0, 0, 0, "", "", 0, 1, "demo", "内置示例数据", "",
                ),
            )
            conn.commit()
        finally:
            db.close_quietly(conn)
        try:
            pipeline.load_demo_batch(batch_id)
        except Exception:
            db.delete_batch(batch_id)
            raise
        conn = db.connect()
        try:
            batch = db.get_batch(conn, batch_id)
        finally:
            db.close_quietly(conn)
        self._json({"batch_id": batch_id, "batch": _batch_payload(batch), "demo": True}, 201)

    # --------------------------------------------------------------- analyze
    def _handle_analyze(self, batch_id):
        _read_json(self)  # 消费请求体，避免 HTTP/1.1 keep-alive 残留污染下一条请求
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
        finally:
            db.close_quietly(conn)
        if batch.get("demo"):
            raise ApiError("DEMO_ONLY", "演示批次为内置样例，不支持重新分析；请新建真实批次上传 PDF。", 409)
        if batch.get("status") in ("parsing", "extracting") or batch_id in _ACTIVE:
            raise ApiError("ANALYSIS_RUNNING", "分析已在进行中，请等待或先取消。", 409)
        if not llm.analysis_available():
            raise ApiError(
                "NO_LLM_KEY",
                "未配置 LLM。请设置 LLM_API_KEY / LLM_API_BASE / LLM_MODEL，或使用演示模式；LLM_MODE=mock 可用于测试。",
                400,
            )
        cost_cfg = llm.get_cost_config()
        if float(batch.get("cost_cny") or 0) >= cost_cfg["budget_cny"]:
            raise ApiError(
                "COST_LIMIT",
                "COST_LIMIT：本批累计估算费用 ¥%.4f 已达到/超过预算 ¥%.2f，已停止后续模型调用。"
                % (float(batch.get("cost_cny") or 0), cost_cfg["budget_cny"]),
                402,
            )
        previous_status = batch.get("status") or "uploaded"
        conn = db.connect()
        try:
            db.update_batch(
                conn, batch_id, status="parsing", stage="准备分析", progress=0,
                error="", warning="", canceled=0, confirmed_at="",
            )
        finally:
            db.close_quietly(conn)
        if not _start_worker(batch_id, pipeline.analyze_batch):
            conn = db.connect()
            try:
                db.update_batch(conn, batch_id, status=previous_status, stage="")
            finally:
                db.close_quietly(conn)
            raise ApiError("ANALYSIS_RUNNING", "分析已在进行中。", 409)
        self._json({"batch_id": batch_id, "status": "parsing"}, 202)

    def _handle_cancel(self, batch_id):
        _read_json(self)  # 消费请求体
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            if batch.get("demo"):
                raise ApiError("DEMO_ONLY", "演示批次没有运行中的分析。", 409)
            if batch.get("status") not in ("parsing", "extracting") and batch_id not in _ACTIVE:
                raise ApiError("BAD_STATE", "当前没有运行中的分析。", 409)
            db.update_batch(conn, batch_id, canceled=1, stage="正在取消…")
        finally:
            db.close_quietly(conn)
        self._json({"batch_id": batch_id, "cancel_requested": True}, 202)

    def _handle_retry(self, batch_id):
        body = _read_json(self)
        paper_id = body.get("paper_id") or None
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            if batch.get("demo"):
                raise ApiError("DEMO_ONLY", "演示批次不支持重试。", 409)
            if batch.get("status") in ("parsing", "extracting") or batch_id in _ACTIVE:
                raise ApiError("ANALYSIS_RUNNING", "分析已在进行中，请等待或先取消。", 409)
            if not llm.analysis_available():
                raise ApiError("NO_LLM_KEY", "未配置 LLM，无法重试分析。", 400)
            cost_cfg = llm.get_cost_config()
            if float(batch.get("cost_cny") or 0) >= cost_cfg["budget_cny"]:
                raise ApiError(
                    "COST_LIMIT",
                    "COST_LIMIT：本批累计估算费用 ¥%.4f 已达到/超过预算 ¥%.2f，无法继续重试。"
                    % (float(batch.get("cost_cny") or 0), cost_cfg["budget_cny"]),
                    402,
                )
            failed = [p for p in db.list_papers(conn, batch_id) if p.get("parse_status") == "failed"]
            if paper_id:
                paper = db.get_paper(conn, paper_id)
                if not paper or paper["batch_id"] != batch_id or paper.get("parse_status") != "failed":
                    raise ApiError("BAD_STATE", "该文件不在失败清单中，无法重试。", 400)
            elif not failed:
                raise ApiError("BAD_STATE", "没有可重试的失败文件。", 400)
            previous_status = batch.get("status") or "ready"
            previous_stage = batch.get("stage") or ""
            db.update_batch(
                conn, batch_id, status="extracting", stage="重试失败文件", progress=5,
                canceled=0, error="", confirmed_at="",
            )
        finally:
            db.close_quietly(conn)
        if not _start_worker(batch_id, pipeline.retry_failed, paper_id):
            conn = db.connect()
            try:
                db.update_batch(conn, batch_id, status=previous_status, stage=previous_stage)
            finally:
                db.close_quietly(conn)
            raise ApiError("ANALYSIS_RUNNING", "分析已在进行中。", 409)
        self._json({"batch_id": batch_id, "retrying": paper_id or "failed"}, 202)

    # ----------------------------------------------------------------- reads
    def _handle_status(self, batch_id):
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            papers = db.list_papers(conn, batch_id)
            theme_map = _theme_map(conn, batch_id)
            payload = _batch_payload(batch)
            payload["active"] = batch_id in _ACTIVE
            payload["failed_papers"] = [
                _paper_payload(p, theme_map) for p in papers if p.get("parse_status") == "failed"
            ]
            payload["duplicate_papers"] = [
                {
                    "id": p["id"], "filename": p["original_name"], "duplicate_of": p.get("duplicate_of"),
                    "kept_title": next(
                        (q.get("title") or q.get("original_name") for q in papers if q["id"] == p.get("duplicate_of")),
                        "",
                    ),
                }
                for p in papers if p.get("parse_status") == "duplicate"
            ]
            payload["partial_papers"] = [
                {"id": p["id"], "filename": p["original_name"], "error": p.get("error")}
                for p in papers if p.get("parse_status") == "partial"
            ]
            payload["garbled_papers"] = [
                {
                    "id": p["id"], "filename": p["original_name"],
                    "title": p.get("title") or "", "quality_note": p.get("quality_note") or "",
                }
                for p in papers if p.get("text_quality") == "garbled"
            ]
            payload["duplicate_groups"] = pipeline.duplicate_groups(conn, batch_id)
            payload["cost"] = {
                "prompt_tokens": payload.get("prompt_tokens") or 0,
                "completion_tokens": payload.get("completion_tokens") or 0,
                "llm_calls": payload.get("llm_calls") or 0,
                "cost_cny": payload.get("cost_cny") or 0,
                "budget_cny": payload.get("cost_limit_cny") or 0,
                "cost_limit_hit": bool(payload.get("cost_limit_hit")),
                "estimated": (payload.get("llm_mode") in ("mock", "demo")),
            }
            self._json(payload)
        finally:
            db.close_quietly(conn)

    def _handle_papers(self, batch_id):
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            papers = db.list_papers(conn, batch_id)
            theme_map = _theme_map(conn, batch_id)
            self._json({
                "batch": _batch_payload(batch),
                "papers": [_paper_payload(p, theme_map) for p in papers],
                "duplicate_groups": pipeline.duplicate_groups(conn, batch_id),
            })
        finally:
            db.close_quietly(conn)

    def _handle_evidence(self, batch_id):
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            papers = db.list_papers(conn, batch_id)
            theme_map = _theme_map(conn, batch_id)
            evidence = _evidence_payload(conn, batch_id)
            counts = {"verified": 0, "unverified": 0, "user_edited": 0}
            for ev in evidence:
                counts[ev["verification_status"]] = counts.get(ev["verification_status"], 0) + 1
            self._json({
                "batch": _batch_payload(batch),
                "papers": [_paper_payload(p, theme_map) for p in papers],
                "evidence": evidence,
                "themes": db.list_themes(conn, batch_id),
                "stats": counts,
            })
        finally:
            db.close_quietly(conn)

    def _handle_gaps(self, batch_id):
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            gaps = db.list_gaps(conn, batch_id)
            papers = db.list_papers(conn, batch_id)
            paper_map = {p["id"]: p for p in papers}
            evidence_map = {ev["id"]: ev for ev in db.list_evidence(conn, batch_id)}
            for gap in gaps:
                gap["type_label"] = pipeline.GAP_TYPE_LABELS.get(gap["type"], gap["type"])
                involved_ids = set(gap.get("paper_ids") or [])
                for eid in gap.get("evidence_ids") or []:
                    ev = evidence_map.get(eid)
                    if ev:
                        involved_ids.add(ev["paper_id"])
                partial = [
                    (paper_map[pid].get("title") or paper_map[pid].get("original_name"))
                    for pid in involved_ids
                    if pid in paper_map and paper_map[pid].get("parse_status") == "partial"
                ]
                gap["degraded"] = bool(partial)
                gap["partial_papers"] = partial
                if partial:
                    gap["degraded_reason"] = "涉及部分字段缺失文献，缺口可用性需人工复核"
            type_counts = {gap_type: 0 for gap_type in pipeline.GAP_TYPE_ORDER}
            type_candidates = {gap_type: 0 for gap_type in pipeline.GAP_TYPE_ORDER}
            status_counts = {}
            for gap in gaps:
                status_counts[gap["status"]] = status_counts.get(gap["status"], 0) + 1
                if gap["type"] in type_counts and gap["status"] != "stale":
                    type_counts[gap["type"]] += 1
                if gap["type"] in type_candidates and gap["status"] in ("pending", "accepted", "needs_review"):
                    type_candidates[gap["type"]] += 1
            self._json({
                "batch": _batch_payload(batch),
                "gaps": gaps,
                "type_counts": type_counts,
                "type_candidates": type_candidates,
                "status_counts": status_counts,
                "accepted_count": sum(1 for g in gaps if g["status"] == "accepted"),
                "types_evaluated": list(pipeline.GAP_TYPE_ORDER),
            })
        finally:
            db.close_quietly(conn)

    def _handle_topics(self, batch_id):
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            topics = db.list_topics(conn, batch_id)
            gaps = db.list_gaps(conn, batch_id)
            gap_map = {g["id"]: g for g in gaps}
            papers = db.list_papers(conn, batch_id)
            paper_map = {p["id"]: p for p in papers}
            evidence_map = {ev["id"]: ev for ev in db.list_evidence(conn, batch_id)}
            for topic in topics:
                topic["gap_titles"] = [
                    gap_map[gid]["title"] for gid in topic.get("gap_ids") or [] if gid in gap_map
                ]
                paper_ids = set()
                for eid in topic.get("evidence_ids") or []:
                    ev = evidence_map.get(eid)
                    if ev:
                        paper_ids.add(ev["paper_id"])
                for gid in topic.get("gap_ids") or []:
                    paper_ids.update((gap_map.get(gid) or {}).get("paper_ids") or [])
                partial = [
                    (paper_map[pid].get("title") or paper_map[pid].get("original_name"))
                    for pid in paper_ids
                    if pid in paper_map and paper_map[pid].get("parse_status") == "partial"
                ]
                topic["degraded"] = bool(partial)
                topic["partial_papers"] = partial
                if partial:
                    topic["degraded_reason"] = "涉及部分字段缺失文献，选题依据需人工复核"
            accepted_gaps = sum(1 for g in gaps if g["status"] == "accepted")
            accepted_topics = sum(1 for t in topics if t["status"] == "accepted")
            self._json({
                "batch": _batch_payload(batch),
                "topics": topics,
                "accepted_gaps": accepted_gaps,
                "accepted_topics": accepted_topics,
                "below_target": 0 < accepted_topics < 3,
            })
        finally:
            db.close_quietly(conn)

    def _handle_evidence_page(self, evidence_id):
        conn = db.connect()
        try:
            evidence = db.get_evidence(conn, evidence_id)
            if not evidence:
                raise ApiError("BAD_STATE", "证据不存在。", 404)
            paper = db.get_paper(conn, evidence["paper_id"])
            if not paper:
                raise ApiError("BAD_STATE", "证据对应文献不存在。", 404)
            page_rows = db.list_pages(conn, paper["id"])
            page_map = {int(row["page_index"]): row for row in page_rows}
            claimed = int(evidence.get("page_index") or 1)
            page_row = page_map.get(claimed)
            pages_for_verify = [
                {"page_index": int(row["page_index"]), "text": row.get("text") or ""}
                for row in page_rows
            ]
            verification = pipeline.verify_quote(pages_for_verify, evidence.get("quote") or "", claimed)
            response = {
                "evidence": evidence,
                "paper": {
                    "id": paper["id"], "filename": paper["original_name"], "title": paper["title"],
                    "authors": paper["authors"], "year": paper["year"], "language": paper["language"],
                    "page_count": paper["page_count"],
                },
                "page_index": claimed,
                "printed_page": (page_row or {}).get("printed_page") or evidence.get("printed_page") or "",
                "page_text": (page_row or {}).get("text") or "",
                "page_found": bool(page_row),
                "span_start": verification.get("start"),
                "span_end": verification.get("end"),
                "page_end": verification.get("page_end") or claimed,
                "quote": evidence.get("quote") or "",
                "verification_status": evidence.get("verification_status"),
            }
            if not paper.get("duplicate_of") and not self._is_demo_batch(conn, paper["batch_id"]) and paper.get("file_path"):
                response["pdf_url"] = "/api/papers/%s/pdf" % paper["id"]
            self._json(response)
        finally:
            db.close_quietly(conn)

    def _is_demo_batch(self, conn, batch_id):
        batch = db.get_batch(conn, batch_id)
        return bool(batch and batch.get("demo"))

    def _handle_pdf(self, paper_id):
        conn = db.connect()
        try:
            paper = db.get_paper(conn, paper_id)
            if not paper or not paper.get("file_path"):
                raise ApiError("BAD_STATE", "原文 PDF 不可用（演示数据不含用户文件）。", 404)
            batch = db.get_batch(conn, paper["batch_id"])
            if batch and batch.get("demo"):
                raise ApiError("DEMO_ONLY", "演示数据没有原始 PDF。", 404)
            path = os.path.abspath(paper["file_path"])
            uploads_root = os.path.abspath(os.path.join(db.DATA_DIR, "uploads"))
            if not path.startswith(uploads_root + os.sep) or not os.path.exists(path):
                raise ApiError("BAD_STATE", "原始文件不存在。", 404)
            with open(path, "rb") as handle:
                data = handle.read()
            filename = os.path.basename(path)
            self._send(
                200, data, "application/pdf",
                {"Content-Disposition": "inline; filename*=UTF-8''%s" % urllib.parse.quote(filename)},
            )
        finally:
            db.close_quietly(conn)

    # --------------------------------------------------------------- patches
    def _handle_patch_gap(self, gap_id):
        body = _read_json(self)
        conn = db.connect()
        try:
            gap = db.get_gap(conn, gap_id)
            if not gap:
                raise ApiError("BAD_STATE", "缺口不存在。", 404)
            batch = _batch_or_error(conn, gap["batch_id"])
            _ensure_mutable(batch)
            updates = {}
            status = body.get("status")
            if status is not None:
                if status not in ("pending", "accepted", "rejected", "needs_review"):
                    raise ApiError("BAD_STATE", "无效的缺口状态。", 400)
                updates["status"] = status
            for field in ("title", "description", "why_gap"):
                if field in body:
                    value = str(body.get(field) or "").strip()
                    if not value:
                        raise ApiError("BAD_STATE", "缺口字段不能为空：%s" % field, 400)
                    updates[field] = value
            if not updates:
                raise ApiError("BAD_STATE", "没有可更新的字段。", 400)
            editing = any(field in updates for field in ("title", "description", "why_gap"))
            if editing and "status" not in updates:
                updates["status"] = "needs_review"
            updates["updated_at"] = db.utcnow()
            sets = ", ".join("%s=?" % key for key in updates)
            conn.execute("UPDATE gaps SET %s WHERE id=?" % sets, tuple(updates.values()) + (gap_id,))
            affected_topics = 0
            if edits_dependencies(updates, editing):
                rows = db.list_topics(conn, gap["batch_id"])
                for topic in rows:
                    if gap_id in (topic.get("gap_ids") or []) and topic["status"] not in ("stale", "rejected"):
                        conn.execute(
                            "UPDATE topics SET status='needs_review', updated_at=? WHERE id=?",
                            (db.utcnow(), topic["id"]),
                        )
                        affected_topics += 1
            conn.execute("UPDATE batches SET confirmed_at='', updated_at=? WHERE id=?", (db.utcnow(), gap["batch_id"]))
            conn.commit()
            updated = db.get_gap(conn, gap_id)
            updated["type_label"] = pipeline.GAP_TYPE_LABELS.get(updated["type"], updated["type"])
            self._json({"gap": updated, "affected_topics": affected_topics})
        finally:
            db.close_quietly(conn)

    def _handle_patch_topic(self, topic_id):
        body = _read_json(self)
        conn = db.connect()
        try:
            topic = db.get_topic(conn, topic_id)
            if not topic:
                raise ApiError("BAD_STATE", "选题不存在。", 404)
            batch = _batch_or_error(conn, topic["batch_id"])
            _ensure_mutable(batch)
            updates = {}
            status = body.get("status")
            if status is not None:
                if status not in ("pending", "accepted", "rejected", "needs_review"):
                    raise ApiError("BAD_STATE", "无效的选题状态。", 400)
                updates["status"] = status
            editable = (
                "title", "research_question", "method_clues", "data_clues",
                "feasibility", "risks", "difference_from_existing",
            )
            editing = False
            for field in editable:
                if field in body:
                    value = str(body.get(field) or "").strip()
                    if not value:
                        raise ApiError("BAD_STATE", "选题字段不能为空：%s" % field, 400)
                    updates[field] = value
                    editing = True
            if not updates:
                raise ApiError("BAD_STATE", "没有可更新的字段。", 400)
            if editing and "status" not in updates:
                updates["status"] = "needs_review"
            updates["updated_at"] = db.utcnow()
            sets = ", ".join("%s=?" % key for key in updates)
            conn.execute("UPDATE topics SET %s WHERE id=?" % sets, tuple(updates.values()) + (topic_id,))
            conn.execute("UPDATE batches SET confirmed_at='', updated_at=? WHERE id=?", (db.utcnow(), topic["batch_id"]))
            conn.commit()
            self._json({"topic": db.get_topic(conn, topic_id)})
        finally:
            db.close_quietly(conn)

    def _handle_patch_evidence(self, evidence_id):
        body = _read_json(self)
        value = str(body.get("value") or "").strip()
        if not value:
            raise ApiError("BAD_STATE", "抽取值不能为空。", 400)
        if len(value) > 5000:
            raise ApiError("BAD_STATE", "抽取值过长（上限 5000 字）。", 400)
        conn = db.connect()
        try:
            evidence = db.get_evidence(conn, evidence_id)
            if not evidence:
                raise ApiError("BAD_STATE", "证据不存在。", 404)
            if "quote" in body and str(body.get("quote") or "") not in ("", evidence.get("quote") or ""):
                raise ApiError("BAD_STATE", "引文（quote）为只读字段，不能修改；只能编辑抽取值（value）。", 400)
            batch = _batch_or_error(conn, evidence["batch_id"])
            _ensure_mutable(batch)
            if value == evidence.get("value") and evidence.get("verification_status") == "user_edited":
                self._json({"evidence": evidence, "affected_gaps": 0, "affected_topics": 0})
                return
            history = evidence.get("edit_history") or []
            if not isinstance(history, list):
                history = []
            history.append({
                "from": evidence.get("value") or "",
                "to": value,
                "at": db.utcnow(),
            })
            conn.execute(
                "UPDATE evidence SET value=?, edited=1, verification_status='user_edited', "
                "edit_history=?, updated_at=? WHERE id=?",
                (value, json.dumps(history, ensure_ascii=False), db.utcnow(), evidence_id),
            )
            affected_gap_ids = set()
            affected_topics = 0
            for gap in db.list_gaps(conn, evidence["batch_id"]):
                if evidence_id in (gap.get("evidence_ids") or []) and gap["status"] in (
                    "pending", "accepted", "needs_review"
                ):
                    conn.execute(
                        "UPDATE gaps SET status='needs_review', updated_at=? WHERE id=?",
                        (db.utcnow(), gap["id"]),
                    )
                    affected_gap_ids.add(gap["id"])
            for topic in db.list_topics(conn, evidence["batch_id"]):
                related_gap = any(gid in affected_gap_ids for gid in topic.get("gap_ids") or [])
                if (evidence_id in (topic.get("evidence_ids") or []) or related_gap) and topic["status"] in (
                    "pending", "accepted", "needs_review"
                ):
                    conn.execute(
                        "UPDATE topics SET status='needs_review', updated_at=? WHERE id=?",
                        (db.utcnow(), topic["id"]),
                    )
                    affected_topics += 1
            conn.execute("UPDATE batches SET confirmed_at='', updated_at=? WHERE id=?", (db.utcnow(), evidence["batch_id"]))
            conn.commit()
            updated = db.get_evidence(conn, evidence_id)
            self._json({
                "evidence": updated,
                "affected_gaps": len(affected_gap_ids),
                "affected_topics": affected_topics,
            })
        finally:
            db.close_quietly(conn)

    # ------------------------------------------------------- topics / confirm
    def _handle_generate_topics(self, batch_id):
        _read_json(self)  # 消费请求体
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            _ensure_not_running(batch)
            if batch.get("status") != "ready":
                raise ApiError("BAD_STATE", "批次尚未分析完成，无法生成选题。", 409)
        finally:
            db.close_quietly(conn)
        result = pipeline.generate_topics(batch_id)
        conn = db.connect()
        try:
            batch = db.get_batch(conn, batch_id)
            gaps = db.list_gaps(conn, batch_id)
            accepted_gaps = sum(1 for g in gaps if g["status"] == "accepted")
            accepted_topics = sum(1 for t in result["topics"] if t["status"] == "accepted")
            result["batch"] = _batch_payload(batch)
            result["accepted_gaps"] = accepted_gaps
            result["accepted_topics"] = accepted_topics
            result["below_target"] = accepted_gaps < 3 or len(result["topics"]) < 3
            self._json(result)
        finally:
            db.close_quietly(conn)

    def _handle_confirm(self, batch_id):
        body = _read_json(self)
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            _ensure_not_running(batch)
            if batch.get("status") != "ready":
                raise ApiError("BAD_STATE", "批次尚未分析完成，无法定稿。", 409)
            gaps = db.list_gaps(conn, batch_id)
            topics = db.list_topics(conn, batch_id)
            accepted_gaps = [g for g in gaps if g["status"] == "accepted"]
            accepted_topics = [t for t in topics if t["status"] == "accepted"]
            review_gaps = [g for g in gaps if g["status"] == "needs_review"]
            review_topics = [t for t in topics if t["status"] == "needs_review"]
            if not accepted_gaps:
                raise ApiError("BAD_STATE", "没有已采纳缺口，不能定稿或导出。请先采纳至少 1 条缺口。", 400)
            gaps_only = bool(body.get("gaps_only"))
            if not accepted_topics and not gaps_only:
                raise ApiError(
                    "BAD_STATE",
                    "没有已采纳选题。若只想导出缺口清单，请确认「仅导出缺口」后再定稿。",
                    400,
                )
            mode = body.get("mode")
            if mode not in ("quick", "fine"):
                mode = batch.get("mode") or "quick"
            confirmed_at = db.utcnow()
            db.update_batch(conn, batch_id, confirmed_at=confirmed_at, mode=mode, updated_at=confirmed_at)
            warnings = []
            if accepted_topics and len(accepted_topics) < 3:
                warnings.append("已采纳选题 %d 个，低于目标 3–5；报告会标注。" % len(accepted_topics))
            if not accepted_topics:
                warnings.append("未采纳选题：报告仅包含缺口清单。")
            insufficient = [g["title"] for g in accepted_gaps if g.get("sufficiency") == "insufficient"]
            if insufficient:
                warnings.append("以下缺口证据不足，导出会标注且不支撑确定结论：" + "；".join(insufficient))
            no_verified = []
            for gap in accepted_gaps:
                has_verified = False
                for eid in gap.get("evidence_ids") or []:
                    ev = db.get_evidence(conn, eid)
                    if ev and ev.get("verification_status") == "verified":
                        has_verified = True
                        break
                if not has_verified:
                    no_verified.append(gap["title"])
            if no_verified:
                warnings.append("以下缺口没有 verified 证据：" + "；".join(no_verified))
            if review_gaps or review_topics:
                warnings.append("存在待复核项：缺口 %d 条、选题 %d 条，将列入导出附录。" % (
                    len(review_gaps), len(review_topics)))
            self._json({
                "batch": _batch_payload(db.get_batch(conn, batch_id)),
                "confirmed": True,
                "accepted_gaps": len(accepted_gaps),
                "accepted_topics": len(accepted_topics),
                "warnings": warnings,
            })
        finally:
            db.close_quietly(conn)

    def _handle_export(self, batch_id):
        result = pipeline.export_markdown(batch_id)
        encoded = urllib.parse.quote(result["filename"])
        self._send(
            200, result["markdown"], "text/markdown; charset=utf-8",
            {"Content-Disposition": "attachment; filename*=UTF-8''%s" % encoded},
        )

    def _handle_delete_batch(self, batch_id):
        if batch_id in _ACTIVE:
            raise ApiError("ANALYSIS_RUNNING", "分析进行中，请先取消并等待停止后再删除批次。", 409)
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
        finally:
            db.close_quietly(conn)
        db.delete_batch(batch_id)
        upload_dir = os.path.join(db.DATA_DIR, "uploads", batch_id)
        if os.path.isdir(upload_dir):
            shutil.rmtree(upload_dir, ignore_errors=True)
        self._json({"deleted": True, "batch_id": batch_id, "demo": bool(batch.get("demo"))})

    def _handle_keep_duplicate(self, batch_id):
        body = _read_json(self)
        paper_id = str(body.get("paper_id") or "").strip()
        if not paper_id:
            raise ApiError("BAD_STATE", "缺少 paper_id。", 400)
        conn = db.connect()
        try:
            batch = _batch_or_error(conn, batch_id)
            _ensure_not_running(batch)
            if batch.get("status") not in ("ready", "failed"):
                raise ApiError("BAD_STATE", "当前批次状态不可切换重复保留版本。", 409)
        finally:
            db.close_quietly(conn)
        result = pipeline.keep_duplicate(batch_id, paper_id)
        conn = db.connect()
        try:
            result["batch"] = _batch_payload(db.get_batch(conn, batch_id))
            result["papers"] = [_paper_payload(p, _theme_map(conn, batch_id)) for p in db.list_papers(conn, batch_id)]
        finally:
            db.close_quietly(conn)
        self._json(result)

    def _handle_delete_paper(self, paper_id):
        conn = db.connect()
        try:
            paper = db.get_paper(conn, paper_id)
            if not paper:
                raise ApiError("BAD_STATE", "文献不存在。", 404)
            batch = _batch_or_error(conn, paper["batch_id"])
            if batch.get("demo"):
                raise ApiError("DEMO_ONLY", "演示批次为内置样例，不能移除文献。", 409)
            _ensure_not_running(batch)
            if batch.get("status") not in ("ready", "failed", "uploaded"):
                raise ApiError("BAD_STATE", "当前批次状态不可移除文献。", 409)
            evidence_rows = db.fetchall(conn, "SELECT id FROM evidence WHERE paper_id=?", (paper_id,))
            deleted_evidence_ids = {row["id"] for row in evidence_rows}
            conn.execute("DELETE FROM pages WHERE paper_id=?", (paper_id,))
            conn.execute("DELETE FROM evidence WHERE paper_id=?", (paper_id,))
            conn.execute("DELETE FROM papers WHERE id=?", (paper_id,))
            affected_gaps = set()
            now = db.utcnow()
            for gap in db.list_gaps(conn, paper["batch_id"]):
                if gap["status"] in ("stale", "rejected"):
                    continue
                evidence_overlap = bool(deleted_evidence_ids & set(gap.get("evidence_ids") or []))
                paper_overlap = paper_id in (gap.get("paper_ids") or [])
                if evidence_overlap or paper_overlap:
                    conn.execute("UPDATE gaps SET status='needs_review', updated_at=? WHERE id=?", (now, gap["id"]))
                    affected_gaps.add(gap["id"])
            affected_topics = 0
            for topic in db.list_topics(conn, paper["batch_id"]):
                if topic["status"] in ("stale", "rejected"):
                    continue
                if (deleted_evidence_ids & set(topic.get("evidence_ids") or [])) or \
                        (set(topic.get("gap_ids") or []) & affected_gaps):
                    conn.execute("UPDATE topics SET status='needs_review', updated_at=? WHERE id=?", (now, topic["id"]))
                    affected_topics += 1
            remaining = db.list_papers(conn, paper["batch_id"])
            coverage = db.coverage_for_papers(remaining)
            status = "ready" if remaining else "failed"
            error = "" if remaining else "所有文件已移除。"
            db.update_batch(
                conn, paper["batch_id"], status=status,
                uploaded=coverage["uploaded"], valid=coverage["valid"],
                unique_count=coverage["unique"], analyzed=coverage["analyzed"],
                failed=coverage["failed"], duplicate=coverage["duplicate"],
                confirmed_at="", error=error, updated_at=db.utcnow(),
            )
            conn.commit()
            path = os.path.abspath(paper.get("file_path") or "")
            uploads_root = os.path.abspath(os.path.join(db.DATA_DIR, "uploads"))
            if path.startswith(uploads_root + os.sep) and os.path.exists(path):
                try:
                    os.remove(path)
                except OSError:
                    pass
            self._json({
                "deleted": True,
                "paper_id": paper_id,
                "batch": _batch_payload(db.get_batch(conn, paper["batch_id"])),
                "affected_gaps": len(affected_gaps),
                "affected_topics": affected_topics,
            })
        finally:
            db.close_quietly(conn)

    # --------------------------------------------------------------- static
    def _handle_static(self, path):
        if path in ("/", "/index.html"):
            target = os.path.join(STATIC_DIR, "index.html")
        elif path == "/favicon.ico":
            self.send_response(204)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        else:
            relative = path.lstrip("/")
            target = os.path.abspath(os.path.join(STATIC_DIR, relative))
            if not target.startswith(os.path.abspath(STATIC_DIR) + os.sep):
                self._error("BAD_STATE", "文件不存在。", 404)
                return
        if not os.path.isfile(target):
            self._error("BAD_STATE", "文件不存在。", 404)
            return
        content_type = {
            ".html": "text/html; charset=utf-8",
            ".js": "application/javascript; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".svg": "image/svg+xml",
            ".png": "image/png",
        }.get(os.path.splitext(target)[1].lower(), "application/octet-stream")
        with open(target, "rb") as handle:
            data = handle.read()
        self._send(200, data, content_type)


def edits_dependencies(updates, editing):
    """缺口字段编辑或状态变为 rejected 时，依赖选题需复核。"""
    if editing:
        return True
    return updates.get("status") in ("rejected", "needs_review")


def _recover_stuck_batches():
    conn = db.connect()
    try:
        rows = db.fetchall(conn, "SELECT id FROM batches WHERE status IN ('parsing','extracting')")
        for row in rows:
            db.update_batch(
                conn, row["id"], status="failed", stage="服务重启中断", current_file="",
                error="服务重启导致分析中断；已完成结果保留，可重新分析或重试失败文件。",
            )
    finally:
        db.close_quietly(conn)


def _startup_cleanup():
    for batch_id, demo in db.cleanup_old_batches(days=7):
        upload_dir = os.path.join(db.DATA_DIR, "uploads", batch_id)
        if os.path.isdir(upload_dir):
            shutil.rmtree(upload_dir, ignore_errors=True)
        print("[cleanup] removed expired batch %s (demo=%s)" % (batch_id, demo), flush=True)


def main():
    db.init_db()
    _startup_cleanup()
    _recover_stuck_batches()
    try:
        pipeline.ensure_pdftext()
        print("[startup] PDFKit helper ready: %s" % pipeline.PDFTEXT_BIN, flush=True)
    except Exception as exc:
        print("[startup] WARNING: PDF parser unavailable: %s" % exc, flush=True)
    cfg = llm.get_config()
    if cfg["mode"] == "real" and not cfg["configured"]:
        print("[startup] LLM 未配置：真实分析将被阻止，可使用演示模式。", flush=True)
    elif cfg["mode"] == "mock":
        print("[startup] LLM_MODE=mock：分析使用确定性测试替身。", flush=True)
    server = ThreadingHTTPServer(("127.0.0.1", APP_PORT), Handler)
    server.daemon_threads = True
    print("[startup] 研究缺口挖掘助手 MVP v%s 已启动：http://127.0.0.1:%d" % (VERSION, APP_PORT), flush=True)
    if APP_TOKEN:
        print("[startup] 已启用访问口令（X-App-Token 或 ?token=）", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[shutdown] 正在停止…", flush=True)
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

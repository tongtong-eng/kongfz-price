#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
孔夫子旧书网 · ISBN 查价云服务 (v3 优化版)
============================
优化内容：
  ✅ /api/health 健康检查端点（Railway 原生支持）
  ✅ JSON 响应 Gzip 压缩（减少带宽 5-10x）
  ✅ sortType=3 单页查价（从多页扫描 150 条降到 50 条）
  ✅ 线程级 HTTP 连接池复用（减少 TLS 握手开销）
  ✅ 启动加速（地址清理改为后台）
  ✅ Docker 镜像瘦身（.dockerignore + 单层构建）
"""
import http.server
import hashlib
import json
import urllib.request
import urllib.parse
import re
import os
import sys
import time
import io
import gzip
import mimetypes
import socketserver
import threading
from datetime import datetime

# ── 配置（前置：用于 import 路径） ──────────────────────────
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.path.join(BASE_DIR, "data")
_PARENT = os.path.dirname(BASE_DIR)
# 优先导入本目录（云版）模块，避免与 /Users/tong 下的本地版同名模块冲突
# 强制把 BASE_DIR 放到 sys.path 最前（先移除再插入，确保排第一）
for _p in list(sys.path):
    if _p == BASE_DIR:
        sys.path.remove(_p)
sys.path.insert(0, BASE_DIR)
if _PARENT not in sys.path:
    sys.path.append(_PARENT)

from kongfz_cookie import (
    load_cookie, save_cookie, test_cookie, get_cookie_info,
    verify_current_cookie, extract_from_curl,
    migrate_from_shelve_needed, migrate_from_shelve,
)
from kongfz_query import (
    query_isbn, batch_query, HEADERS,
    query_isbn_by_address, batch_query_by_address, _parse_province,
    _get_max_workers, batch_fetch_stock, fetch_stock,
)
from kongfz_address import cleanup_addresses, MAX_ADDRESSES, parse_address_text, add_address, delete_address, list_addresses
from kongfz_order import search_by_phone, monitor_orders

# ── 配置 ──────────────────────────────────────────────────
PORT = int(os.environ.get("PORT", 5000))
STATIC_DIR = os.path.join(BASE_DIR, "static")

# 访问口令（可选）。设置了 ACCESS_TOKEN 环境变量后，所有 /api/* 请求
# 都必须携带匹配的 X-Access-Token 请求头，否则返回 401。
# 未设置时保持开放（兼容本地开发），仅生产环境建议启用。
ACCESS_TOKEN = os.environ.get("ACCESS_TOKEN", "").strip()

# 确保 data 目录存在（用于持久化 Cookie 和历史记录）
os.makedirs(DATA_DIR, exist_ok=True)

# Cookie 存到 data/ 目录（Railway/Zeabur 持久卷，重启不丢失）
import kongfz_cookie
COOKIE_FILE = os.path.join(DATA_DIR, ".kongfz_cookies.json")
kongfz_cookie.STORAGE_FILE = COOKIE_FILE

# 首次部署：仅在本地还没有 Cookie 文件时，用环境变量做初始化种子
# 注意：已有文件绝不覆盖 —— 环境变量里往往是旧 Cookie，一旦失效，
# 每次重启/部署都会把页面上刚更新好的有效 Cookie 冲掉（本次故障的根因）
_kfz_cookie_env = os.environ.get("KONGFZ_COOKIE", "").strip()
if _kfz_cookie_env and not os.path.exists(COOKIE_FILE):
    _env_ok = kongfz_cookie.test_cookie(_kfz_cookie_env)
    if _env_ok:
        kongfz_cookie.save_cookie(_kfz_cookie_env, verified=True)
    else:
        kongfz_cookie.save_cookie(_kfz_cookie_env, verified=False)
    try:
        del os.environ["KONGFZ_COOKIE"]
    except KeyError:
        pass

HTML_FILE = os.path.join(BASE_DIR, "index.html")
HISTORY_FILE = os.path.join(DATA_DIR, "kongfz_history.json")
# ── Gzip 压缩 ────────────────────────────────────────────
_GZIP_THRESHOLD = 1024  # 超过 1KB 的响应自动 Gzip

def _gzip_encode(data_json):
    """将 JSON 数据 Gzip 压缩，返回压缩后的 bytes"""
    raw = json.dumps(data_json, ensure_ascii=False).encode("utf-8")
    if len(raw) < _GZIP_THRESHOLD:
        return raw, False
    buf = io.BytesIO()
    with gzip.GzipFile(fileobj=buf, mode="wb", compresslevel=6) as f:
        f.write(raw)
    return buf.getvalue(), True


# ── 历史记录 ───────────────────────────────────────────────

def load_history():
    if os.path.exists(HISTORY_FILE):
        try:
            with open(HISTORY_FILE, "r", encoding="utf-8") as f:
                return json.load(f)
        except Exception:
            pass
    return {"records": []}

def save_history(data):
    os.makedirs(os.path.dirname(HISTORY_FILE), exist_ok=True)
    with open(HISTORY_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)

def add_history_record(name, results, quality_filter=""):
    data = load_history()
    priced = [r for r in results if r.get("cheapest")]
    record_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    total_cost = sum(r["cheapest"]["total"] for r in priced if r.get("cheapest"))
    record = {
        "id": record_id,
        "name": name,
        "created_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "isbns": [r["isbn"] for r in results if r.get("isbn")],
        "results": results,
        "book_count": len(results),
        "priced_count": len(priced),
        "total_cost": round(total_cost, 1),
        "quality_filter": quality_filter,
    }
    data["records"].insert(0, record)
    if len(data["records"]) > 100:
        data["records"] = data["records"][:100]
    save_history(data)
    return record_id

def delete_history_record(record_id):
    data = load_history()
    data["records"] = [r for r in data["records"] if r["id"] != record_id]
    save_history(data)


# ── HTTP 处理器 ────────────────────────────────────────────

class Handler(http.server.BaseHTTPRequestHandler):

    # 禁止 BaseHTTPRequestHandler 打印每个请求到 stderr
    def log_message(self, fmt, *args):
        msg = fmt % args
        # 只打印 API 查询类请求，忽略静默轮询（健康检查、CSS/JS）
        if "/api/query" in msg or "/api/batch" in msg:
            print(f"  📡 {msg}")

    def _authorized(self):
        """校验访问口令。未配置 ACCESS_TOKEN 时放行（兼容本地开发）。
        已配置时，要求 X-Access-Token 请求头精确匹配，否则拒绝。"""
        if not ACCESS_TOKEN:
            return True
        token = self.headers.get("X-Access-Token", "")
        return token == ACCESS_TOKEN

    def _send_unauthorized(self):
        """返回 401，提示需要访问口令。"""
        self.send_response(401)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        body = json.dumps({"error": "未授权：缺少或错误的访问口令"}).encode("utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        # 静态文件
        if path.startswith("/static/"):
            self.serve_static(path)
            return

        # 鉴权：除健康检查、版本号、首页外的 /api/* 均需口令
        if path.startswith("/api/") and path not in ("/api/health", "/api/version"):
            if not self._authorized():
                self._send_unauthorized()
                return

        # API 路由
        if path == "/" or path == "/index.html":
            self.serve_html()
        elif path == "/api/health":
            # 健康检查：最快路径，无 Cookie 验证，无数据库查询
            self.send_json({"status": "ok", "time": datetime.now().isoformat()})
        elif path.startswith("/api/cookie/status"):
            self.send_json(get_cookie_info())
        elif path.startswith("/api/cookie/verify"):
            valid, msg = verify_current_cookie()
            self.send_json({"valid": valid, "message": msg, **get_cookie_info()})
        elif path.startswith("/api/query_address"):
            # 按收货地址算真实运费的单本查价（需在 /api/query 之前匹配）
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到，请先设置 Cookie"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            isbn = q.get("isbn", [""])[0]
            province = q.get("province", [""])[0]
            if not isbn:
                self.send_json({"error": "缺少 isbn 参数"})
                return
            if not province:
                self.send_json({"error": "缺少 province 参数"})
                return
            quality_filter = q.get("quality", [""])[0]
            precise = q.get("precise", [""])[0] in ("1", "true", "yes")
            user_area = q.get("user_area", [""])[0]
            pages = int(q.get("pages", ["5"])[0])
            result = query_isbn_by_address(isbn, cookie, province, quality_filter, user_area=user_area, pages=pages, precise=precise)
            self.send_json(result)
        elif path.startswith("/api/batch_query_address"):
            # 按收货地址算真实运费的批量查价（需在 /api/batch_query 之前匹配）
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到，请先设置 Cookie"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            isbns_raw = q.get("isbns", [""])[0]
            province = q.get("province", [""])[0]
            if not isbns_raw:
                self.send_json({"error": "缺少 isbns 参数（逗号分隔）"})
                return
            if not province:
                self.send_json({"error": "缺少 province 参数"})
                return
            isbns = [s.strip().replace("-", "") for s in isbns_raw.split(",") if s.strip().isdigit()]
            if not isbns:
                self.send_json({"error": "无有效 ISBN"})
                return
            quality_filter = q.get("quality", [""])[0]
            precise = q.get("precise", [""])[0] in ("1", "true", "yes")
            user_area = q.get("user_area", [""])[0]
            pages = int(q.get("pages", ["5"])[0])
            results = batch_query_by_address(isbns, cookie, province, quality_filter, user_area=user_area, pages=pages, precise=precise)
            self.send_json({"results": results, "count": len(results)})
        elif path.startswith("/api/parse_address"):
            # 解析地址里的省份
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            address = q.get("address", [""])[0]
            prov = _parse_province(address)
            self.send_json({"province": prov, "address": address})
        elif path.startswith("/api/address/list"):
            # 列出孔夫子收货地址
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到"})
                return
            try:
                addrs = list_addresses(cookie)
                simplified = [{
                    "addrId": a.get("addrId"),
                    "receiverName": a.get("receiverName", ""),
                    "mobile": a.get("mobile", ""),
                    "address": (a.get("provName") or "") + (a.get("cityName") or "") + (a.get("areaName") or "") + (a.get("address") or ""),
                    "isDefault": a.get("isDefault", 0),
                } for a in addrs]
                self.send_json({"success": True, "addresses": simplified, "count": len(simplified)})
            except Exception as e:
                self.send_json({"error": str(e)[:60]})
        elif path.startswith("/api/address/parse"):
            # 用孔夫子官方接口完整解析地址（收件人/手机号/省市区）
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            address = q.get("address", [""])[0]
            if not address:
                self.send_json({"error": "缺少 address 参数"})
                return
            info = parse_address_text(cookie, address)
            if info:
                self.send_json({"success": True, **info})
            else:
                self.send_json({"success": False, "error": "地址解析失败，请检查是否含收件人和地址"})
        elif path.startswith("/api/address/delete"):
            # 删除指定收货地址
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            addr_id = q.get("addrId", [""])[0]
            if not addr_id:
                self.send_json({"error": "缺少 addrId 参数"})
                return
            ok = delete_address(cookie, addr_id)
            self.send_json({"success": ok})
        elif path.startswith("/api/stock"):
            # 批量查库存：?items=shopId:itemId,shopId:itemId
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            raw = q.get("items", [""])[0]
            if not raw:
                self.send_json({"error": "缺少 items 参数"})
                return
            items = []
            for pair in raw.split(","):
                parts = pair.split(":")
                if len(parts) == 2 and parts[0] and parts[1]:
                    items.append({"shopId": parts[0], "itemId": parts[1]})
            if not items:
                self.send_json({"error": "items 格式错误（应为 shopId:itemId）"})
                return
            cookie = load_cookie() or ""
            stock = batch_fetch_stock(items, cookie, max_workers=3)
            self.send_json({"stock": stock, "count": len(stock)})
        elif path.startswith("/api/query"):
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到，请先设置 Cookie"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            isbn = q.get("isbn", [""])[0]
            if not isbn:
                self.send_json({"error": "缺少 isbn 参数"})
                return
            quality_filter = q.get("quality", [""])[0]
            result = query_isbn(isbn, cookie, quality_filter)
            self.send_json(result)
        elif path.startswith("/api/batch_query_stream"):
            self._do_batch_query_stream()
        elif path.startswith("/api/batch_query"):
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到，请先设置 Cookie"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            isbns_raw = q.get("isbns", [""])[0]
            if not isbns_raw:
                self.send_json({"error": "缺少 isbns 参数（逗号分隔）"})
                return
            isbns = [s.strip().replace("-", "") for s in isbns_raw.split(",") if s.strip().isdigit()]
            if not isbns:
                self.send_json({"error": "无有效 ISBN"})
                return
            quality_filter = q.get("quality", [""])[0]
            # 与 SSE 流式版统一限流策略：用 _get_max_workers() 自适应并发（失败自动降速）
            results = batch_query(isbns, cookie, quality_filter, max_concurrent=_get_max_workers())
            self.send_json({"results": results, "count": len(results)})
        elif path.startswith("/api/clearcart"):
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "未登录"})
                return
            cart_url = "https://cart.kongfz.com/jsonp/listcart"
            cart_params = urllib.parse.urlencode({"callback": "cb", "_": int(time.time())})
            try:
                req = urllib.request.Request(
                    f"{cart_url}?{cart_params}",
                    headers={**HEADERS, "Cookie": cookie},
                )
                resp = urllib.request.urlopen(req, timeout=10)
                body = resp.read().decode("utf-8", errors="replace")
                if body.startswith("cb(") and body.endswith(")"):
                    data = json.loads(body[3:-1])
                    if data.get("status") != 1:
                        self.send_json({"error": data.get("result", {}).get("errMessage", "获取购物车失败")})
                        return
                    items = data.get("result", {}).get("data", [])
                    if not items:
                        self.send_json({"success": True, "deleted": 0, "total": 0, "message": "购物车已空"})
                        return
                    from concurrent.futures import ThreadPoolExecutor, as_completed
                    total = len(items)
                    deleted = [0]
                    failed = []
                    def del_one(it):
                        cart_id = it.get("cartId") or it.get("id")
                        item_id = it.get("itemId")
                        item_name = (it.get("itemName") or "")[:30]
                        del_url = "https://cart.kongfz.com/jsonp/delCartItem?callback=cb&" + \
                            urllib.parse.urlencode({
                                f"carts[0][cartId]": cart_id,
                                f"carts[0][itemId]": item_id,
                            })
                        try:
                            dreq = urllib.request.Request(del_url, headers={**HEADERS, "Cookie": cookie})
                            dresp = urllib.request.urlopen(dreq, timeout=10)
                            dbody = dresp.read().decode("utf-8", errors="replace")
                            if dbody.startswith("cb(") and dbody.endswith(")"):
                                ddata = json.loads(dbody[3:-1])
                                if ddata.get("status") == 1:
                                    deleted[0] += 1
                                    return True
                            failed.append(item_name or str(cart_id))
                            return False
                        except Exception:
                            failed.append(item_name or str(cart_id))
                            return False
                    with ThreadPoolExecutor(max_workers=min(total, 8)) as ex:
                        futs = [ex.submit(del_one, it) for it in items]
                        for f in as_completed(futs):
                            f.result()
                    self.send_json({
                        "success": True,
                        "deleted": deleted[0],
                        "total": total,
                        "failed": failed[:10],
                        "message": f"已清空 {deleted[0]}/{total} 件" + (f"，{len(failed)} 件失败" if failed else ""),
                    })
                else:
                    self.send_json({"error": "购物车接口返回异常"})
            except Exception as e:
                self.send_json({"error": str(e)[:60]})
        elif path.startswith("/api/addtocart"):
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "未登录"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            item_id = q.get("itemId", [""])[0]
            shop_id = q.get("shopId", [""])[0]
            if not item_id or not shop_id:
                self.send_json({"error": "缺少参数"})
                return
            cart_url = "https://cart.kongfz.com/jsonp/add"
            cart_params = urllib.parse.urlencode({
                "itemId": item_id, "shopId": shop_id,
                "numbers": "1", "callback": "cb",
            })
            try:
                req = urllib.request.Request(
                    f"{cart_url}?{cart_params}",
                    headers={**HEADERS, "Cookie": cookie},
                )
                resp = urllib.request.urlopen(req, timeout=10)
                body = resp.read().decode("utf-8", errors="replace")
                if body.startswith("cb(") and body.endswith(")"):
                    data = json.loads(body[3:-1])
                    if data.get("status") == 1:
                        self.send_json({"success": True, "cartId": data.get("result", {}).get("cartId")})
                    else:
                        self.send_json({"error": data.get("errMessage", "加购失败")})
                else:
                    self.send_json({"error": "接口返回异常"})
            except Exception as e:
                self.send_json({"error": str(e)[:40]})
        elif path.startswith("/api/address/cleanup"):
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            dry_run = q.get("dry_run", [""])[0] in ("1", "true", "yes")
            max_count = int(q.get("max", [MAX_ADDRESSES])[0])
            result = cleanup_addresses(cookie, max_count=max_count, dry_run=dry_run)
            self.send_json(result)
        elif path.startswith("/api/order/search"):
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到，请先设置 Cookie"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            phone = q.get("phone", [""])[0].strip()
            if not phone or not re.match(r'^1\d{10}$', phone):
                self.send_json({"error": "请输入有效的11位手机号"})
                return
            page = int(q.get("page", ["1"])[0])
            result = search_by_phone(cookie, phone, page=page)
            self.send_json(result)
        elif path.startswith("/api/order/monitor"):
            # 全自动订单监控：翻页拉全量订单，识别取消/延迟发货
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到，请先设置 Cookie"})
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            delay = int(q.get("delay_days", ["3"])[0] or 3)
            force = q.get("force", [""])[0] in ("1", "true", "yes")
            result = get_monitor_result(cookie, delay_days=delay, force=force)
            self.send_json(result)
        elif path.startswith("/api/order/mark_handled"):
            # 标记异常订单已处理，不再显示
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            oid = q.get("order_id", [""])[0]
            if not oid:
                self.send_json({"error": "缺少 order_id 参数"})
                return
            self.send_json(mark_order_handled(oid))
        elif path.startswith("/api/history/list"):
            data = load_history()
            summaries = []
            for r in data["records"]:
                summaries.append({
                    "id": r["id"],
                    "name": r["name"],
                    "created_at": r["created_at"],
                    "book_count": r["book_count"],
                    "priced_count": r["priced_count"],
                    "total_cost": r["total_cost"],
                    "quality_filter": r.get("quality_filter", ""),
                })
            self.send_json({"records": summaries})
        elif path.startswith("/api/history/get"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rid = q.get("id", [""])[0]
            if not rid:
                self.send_json({"error": "缺少 id 参数"})
                return
            data = load_history()
            for r in data["records"]:
                if r["id"] == rid:
                    self.send_json(r)
                    return
            self.send_json({"error": "记录未找到"})
        elif path.startswith("/api/history/delete"):
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            rid = q.get("id", [""])[0]
            if not rid:
                self.send_json({"error": "缺少 id 参数"})
                return
            delete_history_record(rid)
            self.send_json({"success": True})
        elif path.startswith("/api/version"):
            # 返回当前版本标识（从 index.html 的版本号里读 commit），前端用它检测缓存并自动刷新
            ver = ""
            try:
                with open(HTML_FILE, "r", encoding="utf-8") as f:
                    m = re.search(r"id=\"appVer\"[^>]*>.*?\(([0-9a-f]{7})\)", f.read())
                    if m:
                        ver = m.group(1)
            except Exception:
                ver = ""
            self.send_json({"version": ver, "ts": datetime.now().strftime("%H:%M:%S")})
        elif path.startswith("/api/logs"):
            # 结构化日志查询：?limit=N（默认100），附带统计和熔断状态
            from kongfz_log import get_logs, get_stats
            from kongfz_query import _breaker_status
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                limit = int(q.get("limit", ["100"])[0])
            except (TypeError, ValueError):
                limit = 100
            self.send_json({
                "logs": get_logs(limit),
                "stats": get_stats(),
                "breaker": _breaker_status(),
            })
        elif path.startswith("/api/self_check"):
            self._do_self_check()
        elif path.startswith("/api/"):
            self.send_json({"error": "未知接口"})
        else:
            # SPA 回退到 index.html
            self.serve_html()

    def do_POST(self):
        # 鉴权：所有 /api/* POST 请求均需口令（无豁免）
        if self.path.startswith("/api/"):
            if not self._authorized():
                self._send_unauthorized()
                return

        if self.path.startswith("/api/address/add"):
            # 添加收货地址到孔夫子
            cookie = load_cookie()
            if not cookie:
                self.send_json({"error": "Cookie 未找到"})
                return
            body = self._read_json()
            if body is None:
                return
            receiver = body.get("receiverName", "")
            phone = body.get("phoneNum", "")
            address = body.get("address", "")
            area = body.get("area", "")
            if not receiver or not address:
                self.send_json({"error": "缺少收件人或地址"})
                return
            addr_info = {
                "receiverName": receiver,
                "phoneNum": phone,
                "mobile": body.get("mobile", ""),
                "area": area,
                "address": address,
                "zipCode": body.get("zipCode", ""),
                "isDefault": 1 if body.get("isDefault") else 0,
            }
            result = add_address(cookie, addr_info)
            self.send_json(result)
            return
        if self.path.startswith("/api/cookie/update"):
            body = self._read_json()
            if body is None:
                return
            raw = body.get("cookie", "")
            if not raw:
                self.send_json({"error": "Cookie 不能为空"})
                return
            cookie = extract_from_curl(raw)
            if not cookie:
                self.send_json({"error": "无法从输入中提取 Cookie，请检查格式"})
                return
            save_cookie(cookie)
            valid = test_cookie(cookie)
            if valid:
                self.send_json({"success": True, **get_cookie_info()})
            else:
                self.send_json({
                    "success": True,
                    "warning": "Cookie 已保存但验证未通过，请确认已登录",
                    **get_cookie_info(),
                })
        elif self.path.startswith("/api/cookie/extract"):
            body = self._read_json()
            if body is None:
                return
            text = body.get("text", "")
            cookie = extract_from_curl(text)
            if cookie:
                self.send_json({"success": True, "cookie": cookie, "len": len(cookie)})
            else:
                self.send_json({"error": "未能提取到 Cookie"})
        elif self.path.startswith("/api/history/save"):
            body = self._read_json()
            if body is None:
                return
            name = body.get("name", "")
            results = body.get("results", [])
            quality_filter = body.get("quality_filter", "")
            if not results:
                self.send_json({"error": "无数据"})
                return
            if not name:
                name = f"查询 {datetime.now().strftime('%m-%d %H:%M')}"
            rid = add_history_record(name, results, quality_filter)
            self.send_json({"success": True, "id": rid, "name": name})
        else:
            self.send_json({"error": "未知接口"})

    # ── 辅助方法 ─────────────────────────────────────────

    def _read_json(self):
        content_len = int(self.headers.get("Content-Length", 0))
        if content_len == 0:
            self.send_json({"error": "请求体为空"})
            return None
        try:
            return json.loads(self.rfile.read(content_len).decode("utf-8"))
        except json.JSONDecodeError:
            self.send_json({"error": "JSON 解析失败"})
            return None
        except Exception as e:
            self.send_json({"error": str(e)[:60]})
            return None

    def serve_static(self, path):
        """安全地提供 static/ 目录下的文件"""
        rel = path[len("/static/"):]
        rel = rel.split("?")[0].split("#")[0]
        rel = os.path.normpath(rel)
        if rel.startswith("..") or rel.startswith("/"):
            self.send_response(403)
            self.end_headers()
            return
        filepath = os.path.join(STATIC_DIR, rel)
        if not os.path.isfile(filepath):
            self.send_response(404)
            self.end_headers()
            return
        content_type, _ = mimetypes.guess_type(filepath)
        if content_type is None:
            content_type = "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "public, max-age=3600")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        with open(filepath, "rb") as f:
            self.wfile.write(f.read())

    def serve_html(self):
        # iOS Safari 缓存根治：HTML 必须每次校验，且带 ETag/Last-Modified 供校验
        data = b"<h1>index.html not found</h1>"
        etag = '"none"'
        mtime = None
        if os.path.exists(HTML_FILE):
            with open(HTML_FILE, "rb") as f:
                data = f.read()
            etag = '"%s"' % hashlib.md5(data).hexdigest()
            mtime = os.path.getmtime(HTML_FILE)
        inm = self.headers.get("If-None-Match")
        if inm and inm == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", "no-cache, must-revalidate")
            self.end_headers()
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-cache, must-revalidate")
        self.send_header("Pragma", "no-cache")
        self.send_header("ETag", etag)
        if mtime:
            self.send_header(
                "Last-Modified",
                time.strftime("%a, %d %b %Y %H:%M:%S GMT", time.gmtime(mtime)),
            )
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def send_json(self, data):
        """发送 JSON 响应，超过 1KB 自动 Gzip 压缩"""
        body, compressed = _gzip_encode(data)
        self.send_response(200)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Access-Control-Allow-Origin", "*")
        if compressed:
            self.send_header("Content-Encoding", "gzip")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _do_batch_query_stream(self):
        """SSE 流式查询，每查完一本推送进度"""
        cookie = load_cookie()
        if not cookie:
            self.send_json({"error": "Cookie 未找到"})
            return
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        isbns_raw = q.get("isbns", [""])[0]
        if not isbns_raw:
            self.send_json({"error": "缺少 isbns 参数"})
            return
        isbns = [s.strip().replace("-", "") for s in isbns_raw.split(",") if s.strip().isdigit()]
        if not isbns:
            self.send_json({"error": "无有效 ISBN"})
            return
        quality_filter = q.get("quality", [""])[0]

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()

        from kongfz_query import query_isbn as _qisbn
        from concurrent.futures import ThreadPoolExecutor, as_completed

        batch_id = str(int(time.time()))
        results = [None] * len(isbns)
        done_count = [0]

        with ThreadPoolExecutor(max_workers=min(len(isbns), _get_max_workers())) as ex:
            fut_map = {}
            for i, isbn in enumerate(isbns):
                fut = ex.submit(_qisbn, isbn, cookie, quality_filter)
                fut_map[fut] = (i, isbn)

            for f in as_completed(fut_map):
                i, isbn = fut_map[f]
                try:
                    r = f.result()
                except Exception as e:
                    r = {"isbn": isbn, "title": "—", "error": str(e)[:40]}
                r["_batchId"] = batch_id
                results[i] = r
                done_count[0] += 1

                progress = {
                    "current": done_count[0],
                    "total": len(isbns),
                    "isbn": isbn,
                    "ok": r.get("error") is None,
                    "title": (r.get("title") or "")[:30] if r.get("error") is None else "",
                    "error": r.get("error") or "",
                }
                try:
                    msg = f"event: progress\ndata: {json.dumps(progress, ensure_ascii=False)}\n\n"
                    self.wfile.write(msg.encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    break

        try:
            summary = {"batchId": batch_id, "results": results, "count": len(results)}
            msg = f"event: complete\ndata: {json.dumps(summary, ensure_ascii=False)}\n\n"
            self.wfile.write(msg.encode("utf-8"))
            self.wfile.flush()
        except Exception:
            pass

    def _do_self_check(self):
        import subprocess, hashlib
        from datetime import datetime
        result = {}

        try:
            out = subprocess.run(["git", "log", "--oneline", "-1"],
                                 capture_output=True, text=True, cwd=BASE_DIR, timeout=5)
            result["git_commit"] = out.stdout.strip() or "无"
            out2 = subprocess.run(["git", "status", "--short"],
                                  capture_output=True, text=True, cwd=BASE_DIR, timeout=5)
            dirty = [l for l in out2.stdout.strip().split("\n") if l.strip()]
            result["git_dirty"] = dirty if dirty else []
            out3 = subprocess.run(["git", "log", "--oneline", "origin/main", "-1"],
                                  capture_output=True, text=True, cwd=BASE_DIR, timeout=5)
            result["git_remote"] = out3.stdout.strip() or "无"
        except Exception:
            result["git_commit"] = "非 Git 目录"
            result["git_dirty"] = []
            result["git_remote"] = "未知"

        files = ["app.py", "index.html", "kongfz_query.py", "kongfz_cookie.py"]
        file_info = {}
        for fn in files:
            fp = os.path.join(BASE_DIR, fn)
            if os.path.exists(fp):
                s = os.stat(fp)
                with open(fp, "rb") as f:
                    h = hashlib.md5(f.read(65536)).hexdigest()[:8]
                file_info[fn] = {
                    "mtime": datetime.fromtimestamp(s.st_mtime).strftime("%m-%d %H:%M"),
                    "hash": h,
                    "size": s.st_size,
                }
            else:
                file_info[fn] = {"error": "不存在"}
        result["files"] = file_info

        cookie = load_cookie()
        info = get_cookie_info()
        result["cookie"] = {
            "has": bool(cookie),
            "valid": info.get("is_valid", False),
            "len": len(cookie) if cookie else 0,
        }

        try:
            from kongfz_query import query_isbn_simple
            r = query_isbn_simple("9787020002207", cookie)
            result["api_query"] = {
                "ok": r.get("error") is None,
                "detail": f"查到 {r.get('total_count',0)} 本, 最低¥{r.get('min_price','?')}" if r.get("error") is None else r.get("error"),
            }
        except Exception as e:
            result["api_query"] = {"ok": False, "detail": str(e)[:40]}

        if cookie:
            from kongfz_query import query_isbn
            try:
                r2 = query_isbn("9787020002207", cookie)
                c = r2.get("cheapest", {})
                if c.get("itemId") and c.get("shopId"):
                    import urllib.request, urllib.parse
                    cart_url = "https://cart.kongfz.com/jsonp/add"
                    cp = urllib.parse.urlencode({"itemId": c["itemId"], "shopId": c["shopId"], "numbers": "1", "callback": "cb"})
                    req = urllib.request.Request(f"{cart_url}?{cp}", headers={**HEADERS, "Cookie": cookie})
                    resp = urllib.request.urlopen(req, timeout=10)
                    body = resp.read().decode("utf-8", errors="replace")
                    if body.startswith("cb(") and body.endswith(")"):
                        dd = json.loads(body[3:-1])
                        result["api_addtocart"] = {"ok": dd.get("status") == 1, "detail": dd.get("errMessage", "成功")}
                    else:
                        result["api_addtocart"] = {"ok": False, "detail": "接口返回异常"}
                else:
                    result["api_addtocart"] = {"ok": False, "detail": "查价未返回商品ID"}
            except Exception as e:
                result["api_addtocart"] = {"ok": False, "detail": str(e)[:40]}
        else:
            result["api_addtocart"] = {"ok": False, "detail": "无 Cookie"}

        result["time"] = datetime.now().strftime("%m-%d %H:%M:%S")
        self.send_json(result)


# ── 后台任务 ────────────────────────────────────────────────

def _background_addr_cleanup():
    """后台静默清理收货地址（启动时不阻塞）"""
    cookie = load_cookie()
    if not cookie:
        return
    try:
        result = cleanup_addresses(cookie)
        if result.get("deleted", 0) > 0:
            print(f"  🧹 地址清理：删除了 {result['deleted']} 个旧地址")
        elif result.get("success") is False:
            pass  # Cookie 未登录地址管理，静默忽略
    except Exception:
        pass


# ── 订单异常监控（缓存 + 后台定时刷新） ─────────────────────
_MONITOR_CACHE = {"data": None, "ts": 0}
_MONITOR_INTERVAL = 600  # 10 分钟刷新一次
_HANDLED_FILE = os.path.join(DATA_DIR, "kongfz_handled_orders.json")
MONITOR_LOOKBACK_DAYS = 5  # 只显示最近5天下单的异常订单


def _load_handled():
    """已处理的取消订单 ID 集合（持久化到 JSON）"""
    if os.path.exists(_HANDLED_FILE):
        try:
            with open(_HANDLED_FILE, "r", encoding="utf-8") as f:
                d = json.load(f)
            return set(d if isinstance(d, list) else [])
        except Exception:
            pass
    return set()


def _save_handled(s):
    try:
        os.makedirs(os.path.dirname(_HANDLED_FILE), exist_ok=True)
        with open(_HANDLED_FILE, "w", encoding="utf-8") as f:
            json.dump(sorted(s), f, ensure_ascii=False)
    except Exception:
        pass


def mark_order_handled(order_id):
    """标记一个订单已处理，不再显示为异常。返回当前已处理总数。
    同时清空监控缓存，确保下次查询立即生效（不用等10分钟缓存）。"""
    s = _load_handled()
    s.add(str(order_id))
    _save_handled(s)
    # 清空监控缓存，让下次 get_monitor_result 重新扫描拿到最新 handled 记录
    _MONITOR_CACHE["data"] = None
    _MONITOR_CACHE["ts"] = 0
    return {"success": True, "handled_count": len(s)}


def get_monitor_result(cookie_str, delay_days=3, force=False):
    """返回订单监控结果，带10分钟缓存。force=True 强制重新扫描。
    只保留"今天开始"的异常订单，且过滤已处理的取消订单。"""
    import time as _t
    now = _t.time()
    if not force and _MONITOR_CACHE["data"] is not None and now - _MONITOR_CACHE["ts"] < _MONITOR_INTERVAL:
        return _filter_monitor(_MONITOR_CACHE["data"])
    try:
        result = monitor_orders(cookie_str, delay_days=delay_days)
        if not result.get("error"):  # 只有成功才缓存，失败保留旧数据
            _MONITOR_CACHE["data"] = result
            _MONITOR_CACHE["ts"] = now
        return _filter_monitor(result)
    except Exception as e:
        result = _MONITOR_CACHE["data"] or {"error": str(e)[:60], "cancelled": [], "delayed": []}
        result = dict(result)
        result["error"] = str(e)[:60]
        return _filter_monitor(result)


def _filter_monitor(result):
    """过滤监控结果：只保留最近 N 天下单的异常，过滤已处理的取消订单。"""
    from datetime import datetime, timedelta
    result = dict(result)
    # 只显示最近 MONITOR_LOOKBACK_DAYS 天下单的异常（默认5天）
    lookback = MONITOR_LOOKBACK_DAYS
    start_dt = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0) - timedelta(days=lookback - 1)
    start_ts = start_dt.timestamp()
    handled = _load_handled()

    cancels = []
    for o in result.get("cancelled", []):
        ct = o.get("created_time", 0) or 0
        try:
            ct_f = float(ct)
            if ct_f > 1e12:
                ct_f = ct_f / 1000.0
        except (TypeError, ValueError):
            continue
        # 只要最近 N 天开始的
        if ct_f < start_ts:
            continue
        # 过滤已处理
        if str(o.get("order_id")) in handled:
            continue
        cancels.append(o)

    delays = []
    for o in result.get("delayed", []):
        ct = o.get("created_time", 0) or 0
        try:
            ct_f = float(ct)
            if ct_f > 1e12:
                ct_f = ct_f / 1000.0
        except (TypeError, ValueError):
            continue
        if ct_f < start_ts:
            continue
        if str(o.get("order_id")) in handled:
            continue
        delays.append(o)

    result["cancelled"] = cancels
    result["delayed"] = delays
    result["handled_count"] = len(handled)
    return result


def _background_order_monitor():
    """后台定时扫描订单异常，预热监控缓存（启动后执行，失败静默）"""
    cookie = load_cookie()
    if not cookie:
        return
    try:
        time.sleep(5)  # 启动后稍等再扫描，避免与启动流程竞争
        get_monitor_result(cookie, delay_days=3, force=True)
        c = _MONITOR_CACHE["data"] or {}
        nc = len(c.get("cancelled", []))
        nd = len(c.get("delayed", []))
        if nc or nd:
            print(f"  🚨 订单监控：发现 {nc} 个取消订单、{nd} 个延迟发货订单")
        else:
            print(f"  ✅ 订单监控：扫描 {c.get('scanned',0)} 单，无异常")
    except Exception:
        pass


# ── 启动 ───────────────────────────────────────────────────

if __name__ == "__main__":
    if migrate_from_shelve_needed():
        print("📦 检测到旧版 shelve Cookie 存储，正在迁移到 JSON...")
        if migrate_from_shelve():
            info = get_cookie_info()
            print(f"  ✅ 迁移完成（Cookie 长度 {info['cookie_len']} 字符）")
        else:
            print("  ⚠️ 迁移失败")

    cookie = load_cookie()
    if not cookie:
        print("⚠️ 未找到 Cookie，启动后请通过页面设置 Cookie")
    else:
        print(f"🍪 Cookie 已加载（{len(cookie)} 字符）")
        # 地址清理改为后台执行，不阻塞启动
        t = threading.Thread(target=_background_addr_cleanup, daemon=True)
        t.start()
        # 订单异常监控：后台定时扫描（取消/延迟发货）
        t2 = threading.Thread(target=_background_order_monitor, daemon=True)
        t2.start()

    print("  📡 健康检查端点: /api/health")
    print("  💨 Gzip 压缩: 已启用（>1KB 自动压缩）")
    print("  ⚡ sortType=3 单页查价 + HTTP 连接池复用")

    # 多线程服务器
    class ThreadedHTTPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
        allow_reuse_address = True
        daemon_threads = True

    server = ThreadedHTTPServer(("0.0.0.0", PORT), Handler)
    server.max_children = 16
    print(f"""
╔══════════════════════════════════════════╗
║  📚 孔夫子 ISBN 查价 · 云服务 v3        ║
║                                         ║
║  👉 本机：   http://localhost:{PORT}     ║
║                                         ║
║  ⏹  按 Ctrl+C 停止                      ║
╚══════════════════════════════════════════╝
""")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
        server.server_close()

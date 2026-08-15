"""CF Temp Mail 客户端：每任务独立地址 + JWT，避免多线程验证码串号。"""
import html
import quopri
import random
import re
import string
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import requests

# 公开发行：无内置密钥/域名，须由 config.json 的 temp_mail 段填写
DEFAULT_BASE = ""
DEFAULT_DOMAIN = ""
DEFAULT_ADMIN = ""
DEFAULT_PREFIX = "orx"

# 优先带「验证码/安全代码」上下文的数字，避免误匹配邮箱本地部分里的数字
_LABELED_CODE_RES = [
    re.compile(r"(?:安全代码|验证码|security\s*code|verification\s*code)[^\d]{0,48}(\d{4,8})", re.I),
    re.compile(r"(?:输入|enter)[^\d]{0,20}(?:代码|code)[^\d]{0,20}(\d{4,8})", re.I),
    re.compile(r"(?:code|代码)\s*[：:]\s*(\d{4,8})", re.I),
]

_EMAIL_RE = re.compile(r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}")
_TAG_RE = re.compile(r"<[^>]+>")


def _as_bool(value, default=False):
    if isinstance(value, bool):
        return value
    if value is None:
        return default
    text = str(value).strip().lower()
    if text in ("1", "true", "yes", "on"):
        return True
    if text in ("0", "false", "no", "off"):
        return False
    return default


def _normalize_path(path, default):
    value = str(path or default or "").strip()
    if not value:
        value = default
    if not value.startswith("/"):
        value = "/" + value
    return value


def _pick_mail_list(data):
    if isinstance(data, list):
        return data
    if not isinstance(data, dict):
        return []
    for key in ("results", "data", "messages", "hydra:member"):
        value = data.get(key)
        if isinstance(value, list):
            return value
    nested = data.get("data")
    if isinstance(nested, dict):
        for key in ("results", "messages", "items", "mails"):
            value = nested.get(key)
            if isinstance(value, list):
                return value
    return []


def _decode_text(value):
    text = str(value or "")
    if not text:
        return ""
    # CF Worker raw 字段常见 quoted-printable / HTML 内容；轻量归一化即可满足微软数字码提取。
    try:
        text = quopri.decodestring(text.encode("utf-8", "ignore")).decode("utf-8", "ignore")
    except Exception:
        pass
    text = html.unescape(text)
    text = _TAG_RE.sub(" ", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"m=\+\d+\.\d+", " ", text)
    text = re.sub(r"\bt=\d+\b", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _parse_mail_ts(value):
    if value is None:
        return None
    try:
        if isinstance(value, (int, float)):
            ts = float(value)
            if ts > 1e12:
                ts /= 1000.0
            return ts
        text = str(value).strip()
        if not text:
            return None
        if text.isdigit():
            ts = float(text)
            if ts > 1e12:
                ts /= 1000.0
            return ts
        try:
            return parsedate_to_datetime(text).timestamp()
        except Exception:
            pass
        for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%dT%H:%M:%SZ"):
            try:
                dt = datetime.strptime(text, fmt)
                if fmt.endswith("Z"):
                    dt = dt.replace(tzinfo=timezone.utc)
                return dt.timestamp()
            except Exception:
                continue
    except Exception:
        return None
    return None


class TempMailClient:
    """线程安全：创建地址与收信均用本实例自己的 address/jwt，不共享全局邮箱。"""

    def __init__(
        self,
        base_url=DEFAULT_BASE,
        admin_password=DEFAULT_ADMIN,
        domain=DEFAULT_DOMAIN,
        name_prefix=DEFAULT_PREFIX,
        enable_prefix=False,
        timeout=30,
        provider="",
        use_admin_mails=None,
        admin_mails_path="/admin/mails",
        api_mails_path="/api/mails",
        custom_auth="",
        fingerprint="",
    ):
        self.base_url = (base_url or DEFAULT_BASE).rstrip("/")
        self.admin_password = admin_password or DEFAULT_ADMIN
        self.domain = domain or DEFAULT_DOMAIN
        self.name_prefix = name_prefix or DEFAULT_PREFIX
        self.enable_prefix = bool(enable_prefix)
        self.timeout = timeout
        self.provider = str(provider or "").strip().lower()
        self.use_admin_mails = (
            self.provider == "cfworker"
            if use_admin_mails is None
            else _as_bool(use_admin_mails, default=False)
        )
        self.admin_mails_path = _normalize_path(admin_mails_path, "/admin/mails")
        self.api_mails_path = _normalize_path(api_mails_path, "/api/mails")
        self.custom_auth = str(custom_auth or "").strip()
        self.fingerprint = str(fingerprint or "").strip()
        self._lock = threading.Lock()
        self.address = None
        self.jwt = None
        self.address_id = None
        self._session = requests.Session()
        self._session.headers.update({"User-Agent": "OutlookRegister/1.0"})

    def _unique_name(self):
        # orx + mmddHHMMSS + 线程低位 + 随机，降低多线程碰撞
        ts = time.strftime("%m%d%H%M%S")
        tid = abs(threading.get_ident()) % 10000
        rnd = "".join(random.choices(string.ascii_lowercase + string.digits, k=4))
        return f"{self.name_prefix}{ts}{tid:04d}{rnd}"

    def _admin_headers(self):
        headers = {
            "accept": "application/json, text/plain, */*",
            "Content-Type": "application/json",
            "x-admin-auth": self.admin_password,
        }
        if self.custom_auth:
            headers["x-custom-auth"] = self.custom_auth
        if self.fingerprint:
            headers["x-fingerprint"] = self.fingerprint
        return headers

    def _read_json(self, resp, action):
        body = (resp.text or "").strip()
        if resp.status_code >= 400:
            preview = body[:200] or "<empty>"
            if "private site password" in body.lower():
                raise RuntimeError(f"temp_mail {action} 需要 custom_auth 私有站点密码")
            raise RuntimeError(f"temp_mail {action} 失败: HTTP {resp.status_code} {preview}")
        try:
            return resp.json()
        except Exception as exc:
            preview = body[:200] or "<empty>"
            raise RuntimeError(f"temp_mail {action} 返回非 JSON: HTTP {resp.status_code} {preview}") from exc

    def create_address(self, name=None, domain=None):
        """POST /admin/new_address → 本实例独有 address + jwt。"""
        name = name or self._unique_name()
        domain = domain or self.domain
        url = f"{self.base_url}/admin/new_address"
        payload = {
            "enablePrefix": self.enable_prefix,
            "name": name,
            "domain": domain,
        }
        resp = self._session.post(url, json=payload, headers=self._admin_headers(), timeout=self.timeout)
        data = self._read_json(resp, "create")
        with self._lock:
            self.address = data.get("address") or data.get("email") or f"{name}@{domain}"
            self.jwt = data.get("jwt") or data.get("token")
            self.address_id = data.get("address_id") or data.get("id")
        if not self.jwt:
            raise RuntimeError(f"temp_mail create missing jwt/token: {data}")
        return self.address, self.jwt

    def _list_mails_admin(self, limit, offset):
        if not self.address:
            raise RuntimeError("temp_mail: create_address first")
        url = f"{self.base_url}{self.admin_mails_path}"
        resp = self._session.get(
            url,
            params={"limit": limit, "offset": offset, "address": self.address},
            headers=self._admin_headers(),
            timeout=self.timeout,
        )
        return _pick_mail_list(self._read_json(resp, "list_admin"))

    def _list_mails_bearer(self, limit, offset):
        if not self.jwt:
            raise RuntimeError("temp_mail: create_address first")
        url = f"{self.base_url}{self.api_mails_path}"
        headers = {"Authorization": f"Bearer {self.jwt}"}
        resp = self._session.get(
            url,
            params={"limit": limit, "offset": offset},
            headers=headers,
            timeout=self.timeout,
        )
        return _pick_mail_list(self._read_json(resp, "list_bearer"))

    def list_mails(self, limit=20, offset=0):
        """仅拉本实例邮箱的邮件，不会读到其它任务邮箱。"""
        if self.use_admin_mails:
            return self._list_mails_admin(limit, offset)
        return self._list_mails_bearer(limit, offset)

    @staticmethod
    def extract_code_from_text(text, exclude_substrings=None):
        """从邮件正文解析验证码。exclude_substrings：排除邮箱地址等中的数字片段。"""
        if not text:
            return None
        text = str(text)
        exclude = [str(x) for x in (exclude_substrings or []) if x]

        def _ok(code):
            if not code or not code.isdigit():
                return False
            # 勿把临时邮箱本地名里的连续数字当成验证码（日志曾误提 072468）
            for ex in exclude:
                if code in ex.replace("@", ""):
                    return False
            return True

        for rx in _LABELED_CODE_RES:
            m = rx.search(text)
            if m and _ok(m.group(1)):
                return m.group(1)
        # 兜底：独立 6 位（再 4-8 位），仍排除邮箱数字
        for m in re.finditer(r"(?<!\d)(\d{6})(?!\d)", text):
            if _ok(m.group(1)):
                return m.group(1)
        for m in re.finditer(r"(?<!\d)(\d{4,8})(?!\d)", text):
            if _ok(m.group(1)):
                return m.group(1)
        return None

    def _mail_blob(self, mail):
        if not isinstance(mail, dict):
            return _decode_text(mail)
        parts = []
        for k in (
            "subject", "text", "content", "raw", "html", "message",
            "source", "intro", "body", "preview", "snippet",
        ):
            v = mail.get(k)
            if v:
                parts.append(_decode_text(v))
        # 嵌套
        for k in ("mail", "data", "payload"):
            v = mail.get(k)
            if isinstance(v, dict):
                parts.append(self._mail_blob(v))
        blob = "\n".join(p for p in parts if p)
        return _EMAIL_RE.sub(" ", blob)

    def wait_for_code(self, timeout_sec=120, poll_sec=3, after_ts=None, log=None):
        """轮询本邮箱直到解析出验证码。after_ts: 只认该时间之后的信（unix）。"""
        deadline = time.time() + timeout_sec
        seen = set()
        while time.time() < deadline:
            try:
                mails = self.list_mails(limit=15, offset=0)
            except Exception as exc:
                if log:
                    log("temp_mail", f"list_mails 失败: {exc}", "WARN")
                time.sleep(poll_sec)
                continue
            for mail in mails or []:
                mid = None
                if isinstance(mail, dict):
                    mid = mail.get("id") or mail.get("mail_id") or mail.get("message_id")
                    # 时间过滤（字段名因版本而异）
                    if after_ts:
                        skip_old = False
                        for tk in ("created_at", "createdAt", "time", "date", "timestamp"):
                            tv = mail.get(tk)
                            if tv is None:
                                continue
                            ts = _parse_mail_ts(tv)
                            if ts is not None and ts + 2 < after_ts:
                                skip_old = True
                            break
                        if skip_old:
                            continue
                key = mid if mid is not None else id(mail)
                if key in seen:
                    continue
                seen.add(key)
                blob = self._mail_blob(mail)
                code = self.extract_code_from_text(
                    blob,
                    exclude_substrings=[self.address, (self.address or "").split("@")[0]],
                )
                if code:
                    if log:
                        log("temp_mail", f"解析到验证码 code={code} addr={self.address}", "OK")
                    return code
            time.sleep(poll_sec)
        if log:
            log("temp_mail", f"等待验证码超时 addr={self.address}", "FAIL")
        return None


def client_from_config(cfg):
    """从 config['temp_mail'] 构建客户端。未配置时 base/admin/domain 为空。"""
    cfg = cfg or {}
    provider = (cfg.get("provider") or cfg.get("mode") or "").strip()
    use_admin_mails = cfg.get("use_admin_mails")
    return TempMailClient(
        base_url=(cfg.get("base_url") or cfg.get("cfworker_api_url") or "").strip(),
        admin_password=(cfg.get("admin_password") or cfg.get("cfworker_admin_token") or "").strip(),
        domain=(cfg.get("domain") or cfg.get("cfworker_domain") or "").strip(),
        name_prefix=(cfg.get("name_prefix") or DEFAULT_PREFIX).strip() or DEFAULT_PREFIX,
        enable_prefix=_as_bool(cfg.get("enable_prefix", False), default=False),
        timeout=int(cfg.get("timeout", 30)),
        provider=provider,
        use_admin_mails=use_admin_mails,
        admin_mails_path=cfg.get("admin_mails_path") or cfg.get("cfworker_admin_mails_path") or "/admin/mails",
        api_mails_path=cfg.get("api_mails_path") or cfg.get("cloudflare_path_messages") or "/api/mails",
        custom_auth=(cfg.get("custom_auth") or cfg.get("cfworker_custom_auth") or "").strip(),
        fingerprint=(cfg.get("fingerprint") or cfg.get("cfworker_fingerprint") or "").strip(),
    )

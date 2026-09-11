import httpx
import logging
from typing import Dict, Any, Optional

from app.services.pan115_guard import Pan115GuardRegistry

logger = logging.getLogger("pan115_qr")

class Pan115QRLogin:

    # 115 exposes the same QR protocol under several client namespaces.  Keep
    # this allow-list deliberately small: arbitrary values would make it
    # possible to call unexpected passport endpoints.
    SUPPORTED_APPS = {
        "web", "tv", "android", "ios", "windows", "mac", "linux",
    }
    APP_TYPE = "web"

    class ResponseError(ValueError):
        """A safe, user-facing QR protocol error without provider response data."""

    @classmethod
    def normalize_app(cls, app: Optional[str]) -> str:
        value = str(app or cls.APP_TYPE).strip().lower()
        aliases = {"macos": "mac", "qandroid": "android"}
        value = aliases.get(value, value)
        if value not in cls.SUPPORTED_APPS:
            raise ValueError("不支持的 115 登录端")
        return value

    @staticmethod
    def _login_namespace(app: str) -> str:
        """Map the UI name to the namespace used by the QR login endpoint."""
        if app in {"windows", "mac", "linux"}:
            return f"os_{app}"
        return app

    @staticmethod
    def _login_headers(app: str) -> Dict[str, str]:
        # 115 requires a mobile user-agent for the iOS QR namespace.  Keep
        # this explicit so the server does not silently return an empty
        # credential for an otherwise valid QR confirmation.
        if app == "ios":
            return {"User-Agent": "UPhone/1.0.0"}
        return {}

    @staticmethod
    def _status_url(uid: str, time_val: int, sign: str) -> str:
        # 115 issues tokens for several client namespaces, but the client-
        # specific status paths for Android/iOS currently redirect to the web
        # home page.  The web status endpoint accepts every issued token and
        # returns the actual scan state immediately.
        return (
            "https://qrcodeapi.115.com/api/1.0/web/1.0/status/"
            f"?uid={uid}&time={time_val}&sign={sign}"
        )

    @classmethod
    async def _status_payload(
        cls,
        uid: str,
        time_val: int,
        sign: str,
        proxy: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Read QR state with a compatibility fallback.

        115 has served both the app-specific status path and the older
        ``/get/status/`` path. Some network edges return an HTML redirect or
        an empty body for one of them, so the other path is tried before the
        UI receives an error.
        """
        urls = [
            cls._status_url(uid, time_val, sign),
            "https://qrcodeapi.115.com/get/status/",
        ]
        last_error: Optional[Exception] = None
        for index, url in enumerate(urls):
            try:
                params = None if "?" in url else {
                    "uid": uid, "time": time_val, "sign": sign,
                }
                response = await cls._request(
                    "GET", url, proxy, params=params, timeout=8.0,
                )
                return cls._json_payload(response, "扫码状态")
            except (httpx.HTTPError, cls.ResponseError, ValueError) as exc:
                last_error = exc
                if index == 0:
                    continue
        raise cls.ResponseError("115 扫码状态接口暂不可用，请重新生成二维码") from last_error

    @staticmethod
    async def _request(method: str, url: str, proxy: Optional[str] = None, **kwargs: Any) -> httpx.Response:
        guard = Pan115GuardRegistry.get("qr-login")

        async def operation() -> httpx.Response:
            async with httpx.AsyncClient(proxy=proxy, timeout=15.0, follow_redirects=False) as client:
                return await client.request(method, url, **kwargs)

        response = await guard.execute(operation, kind="read", priority=5)
        response.raise_for_status()
        # Some client namespaces currently answer status requests with a 302
        # to www.115.com and an empty body.  Never parse that as JSON; the
        # caller will turn it into a clear unsupported-endpoint message.
        try:
            payload = response.json()
        except ValueError:
            return response
        guard.inspect_payload(payload, check_credentials=False)
        return response

    @classmethod
    async def get_qr_image(cls, uid: str, app: str = APP_TYPE, proxy: Optional[str] = None) -> httpx.Response:
        """Fetch the QR bitmap server-side so browsers do not need direct 115 access."""
        app = cls.normalize_app(app)
        if not uid or len(uid) > 512:
            raise cls.ResponseError("二维码参数无效，请重新生成二维码")
        # The token endpoint accepts Android/iOS namespaces, but their image
        # endpoints currently redirect to www.115.com.  The same UID can be
        # rendered by the web image endpoint, so fall back server-side rather
        # than exposing a broken image or asking the browser to follow it.
        namespaces = [app] if app not in {"android", "ios"} else [app, "web"]
        last_error: Optional[Exception] = None
        for namespace in namespaces:
            url = f"https://qrcodeapi.115.com/api/1.0/{namespace}/1.0/qrcode/"
            try:
                return await cls._request("GET", url, proxy, params={"uid": uid})
            except httpx.HTTPError as exc:
                last_error = exc
        raise cls.ResponseError("115 二维码图片接口暂不可用，请重新生成二维码") from last_error

    @classmethod
    def _json_payload(cls, response: httpx.Response, operation: str) -> Dict[str, Any]:
        if response.status_code in {301, 302, 303, 307, 308}:
            raise cls.ResponseError(f"115 {operation}接口返回重定向，请重新生成二维码")
        try:
            payload = response.json()
        except ValueError as exc:
            raise cls.ResponseError(f"115 {operation}接口返回格式异常，请稍后重试") from exc
        if not isinstance(payload, dict):
            raise cls.ResponseError(f"115 {operation}接口返回格式异常，请稍后重试")
        return payload

    @staticmethod
    def _extract_scan_status(resp_json: dict) -> int:
        if not isinstance(resp_json, dict):
            return 0
        state = bool(resp_json.get("state", False))
        code = resp_json.get("code", -1)

        # If 115 returns state: True and code: 0, it's either scanned (1) or confirmed (2)
        def parse_status(value: Any, default: int = 0) -> int:
            try:
                parsed = int(value)
            except (TypeError, ValueError):
                return default
            return parsed if parsed in {1, 2} else default

        if state and code == 0:
            data = resp_json.get("data")
            if isinstance(data, dict):
                return parse_status(data.get("status"), 2)
            elif isinstance(data, (int, str)):
                return parse_status(data, 2)
            # Key present or state: True with no status implies confirmed (2)
            return 2

        data = resp_json.get("data")
        if isinstance(data, dict):
            return parse_status(data.get("status"))
        elif isinstance(data, (int, str)):
            return parse_status(data)
        return 0

    @staticmethod
    async def get_token(app: str = APP_TYPE, proxy: Optional[str] = None) -> Dict[str, Any]:
        """Get a QR token for one explicitly selected 115 client namespace."""
        app = Pan115QRLogin.normalize_app(app)
        url = f"https://qrcodeapi.115.com/api/1.0/{app}/1.0/token/"
        resp = await Pan115QRLogin._request("GET", url, proxy)
        r = Pan115QRLogin._json_payload(resp, "二维码")
        if not r.get("state"):
            code = str(r.get("code") or r.get("errno") or "unknown")[:64]
            raise Pan115QRLogin.ResponseError(
                f"115 二维码接口暂不可用（错误码 {code}），请稍后重试"
            )
        data = r.get("data", {})
        if not isinstance(data, dict):
            raise Pan115QRLogin.ResponseError("115 二维码接口返回格式异常，请重新生成二维码")
        uid = data.get("uid")
        time_val = data.get("time")
        sign = data.get("sign")
        if not uid or time_val in (None, "") or not sign:
            raise Pan115QRLogin.ResponseError("115 二维码参数不完整，请重新生成二维码")
        qrcode_img_url = str(
            data.get("qrcode")
            or f"https://qrcodeapi.115.com/api/1.0/{app}/1.0/qrcode/?uid={uid}"
        )
        return {
            "uid": uid,
            "time": time_val,
            "sign": sign,
            "app": app,
            "qrcodeUrl": qrcode_img_url
        }

    @staticmethod
    async def poll_status_only(uid: str, time_val: int, sign: str, app: str = APP_TYPE, proxy: Optional[str] = None) -> Dict[str, Any]:
        """
        Lightweight poll: checks 115 QRCode scan status only.
        """
        app = Pan115QRLogin.normalize_app(app)
        r = await Pan115QRLogin._status_payload(uid, time_val, sign, proxy)
        code = r.get("code", -1)
        state = bool(r.get("state", False))

        scan_status = Pan115QRLogin._extract_scan_status(r)

        if scan_status == 1:
            return {"status": "scanned", "message": "已扫码，请在手机 115 App 上点击确认"}
        elif scan_status == 2 or (state and code == 0):
            return {"status": "confirmed", "message": "确认成功！正在自动获取凭证..."}

            # Not yet scanned
        if not state and code == 90038:
            return {"status": "waiting", "message": "等待扫码中..."}

            # Expired
        code_text = str(code)
        if not state and (
            code in {40199, 40198, -1}
            or code_text.startswith("40199")
            or code_text.startswith("40198")
        ):
            return {"status": "expired", "message": "二维码已失效，请重新生成"}

        return {"status": "waiting", "message": "等待确认中..."}

    @staticmethod
    async def exchange_cookie(uid: str, time_val: int, sign: str, app: str = APP_TYPE, proxy: Optional[str] = None) -> Dict[str, Any]:
        """
        Exchanges a confirmed QR login token for 115 session Cookies.
        """
        app = Pan115QRLogin.normalize_app(app)
        login_app = Pan115QRLogin._login_namespace(app)
        login_url = f"https://qrcodeapi.115.com/app/1.0/{login_app}/1.0/login/qrcode/"

        status_json = await Pan115QRLogin._status_payload(uid, time_val, sign, proxy)
        scan_status = Pan115QRLogin._extract_scan_status(status_json)

        if scan_status != 2:
            raise Pan115QRLogin.ResponseError("二维码尚未确认，请在 115 App 中确认后重试")

        login_resp = await Pan115QRLogin._request(
            "POST", login_url, proxy,
            data={"account": uid},
            headers=Pan115QRLogin._login_headers(app),
        )
        logger.info("115 login response received (body redacted)")

        cookie_dict = {}

            # 1. Extract from Set-Cookie headers
        for sc in login_resp.headers.get_list("set-cookie"):
            crumb = sc.split(";")[0].strip()
            if "=" in crumb:
                k, v = crumb.split("=", 1)
                if k.upper() in ["UID", "CID", "SEID", "KID"]:
                    cookie_dict[k.upper()] = v

            # 2. Extract from httpx cookie jars safely without dict() conflict
        try:
            for cookie in login_resp.cookies.jar:
                k = cookie.name.upper()
                if k in ["UID", "CID", "SEID", "KID"]:
                    # cookie.value 理论上可能是 None；str() 与之前 f-string 拼接时
                    # 的隐式转换结果一致，不改变行为，只是让类型显式。
                    cookie_dict[k] = str(cookie.value)
        except Exception as e:
            logger.warning("Error reading cookie jar: %s", e)

        # 3. Extract from JSON response payload.  The endpoint may return
        # either {cookie: {...}} or {data: {cookie: {...}}}.
        try:
            res_json = login_resp.json()
            if isinstance(res_json, dict):
                if res_json.get("state") in (False, 0):
                    code = res_json.get("errno") or res_json.get("code")
                    code_text = str(code)[:64] if code not in (None, "") else "unknown"
                    raise Pan115QRLogin.ResponseError(
                        f"115 扫码登录失败（错误码 {code_text}）"
                    )
                data_obj = res_json.get("data", res_json)
            else:
                data_obj = {}
            if isinstance(data_obj, dict):
                c_map = data_obj.get("cookie", data_obj)
                if isinstance(c_map, dict):
                    for k, v in c_map.items():
                        if k.upper() in ["UID", "CID", "SEID", "KID"] and v:
                            cookie_dict[k.upper()] = str(v)
        except Pan115QRLogin.ResponseError:
            raise
        except (ValueError, TypeError):
            # Some successful responses only set Set-Cookie headers.
            pass

        cookie_parts = [f"{k}={v}" for k, v in cookie_dict.items()]
        cookie_str = "; ".join(cookie_parts)
        logger.info("115 cookie extracted successfully" if cookie_str else "115 cookie extraction returned empty")

        if not cookie_str or "UID=" not in cookie_str:
            raise Pan115QRLogin.ResponseError("115 扫码未返回有效凭证，请重新扫码")

        return {
            "status": "success",
            "cookie": cookie_str,
            "loginApp": app,
            "message": "Cookie 获取成功！"
        }

import httpx
import logging
from typing import Dict, Any, Optional

from app.services.pan115_guard import Pan115GuardRegistry

logger = logging.getLogger("pan115_qr")

class Pan115QRLogin:

    APP_TYPE = "tv"  # "tv" is the official compatible QR login mode for 115 Mobile App scan

    @staticmethod
    async def _request(method: str, url: str, proxy: Optional[str] = None, **kwargs: Any) -> httpx.Response:
        guard = Pan115GuardRegistry.get("qr-login")

        async def operation() -> httpx.Response:
            async with httpx.AsyncClient(proxy=proxy, timeout=15.0, follow_redirects=True) as client:
                return await client.request(method, url, **kwargs)

        response = await guard.execute(operation, kind="read", priority=5)
        response.raise_for_status()
        guard.inspect_payload(response.json(), check_credentials=False)
        return response

    @staticmethod
    def _extract_scan_status(resp_json: dict) -> int:
        if not isinstance(resp_json, dict):
            return 0
        state = bool(resp_json.get("state", False))
        code = resp_json.get("code", -1)

        # If 115 returns state: True and code: 0, it's either scanned (1) or confirmed (2)
        if state and code == 0:
            data = resp_json.get("data")
            if isinstance(data, dict):
                return int(data.get("status", 2))
            elif isinstance(data, (int, str)):
                try:
                    val = int(data)
                    return val if val in [1, 2] else 2
                except ValueError:
                    return 2
            # Key present or state: True with no status implies confirmed (2)
            return 2

        data = resp_json.get("data")
        if isinstance(data, dict):
            return int(data.get("status", 0))
        elif isinstance(data, (int, str)):
            try:
                return int(data)
            except ValueError:
                return 0
        return 0

    @staticmethod
    async def get_token(app: str = "tv", proxy: Optional[str] = None) -> Dict[str, Any]:
        """Gets 115 QRCode login token and QRCode image URL (default app=tv for 115 Mobile App scan compatibility)."""
        url = f"https://qrcodeapi.115.com/api/1.0/{app}/1.0/token/"
        resp = await Pan115QRLogin._request("GET", url, proxy)
        r = resp.json()
        if not r.get("state"):
            raise Exception(f"115 QRCode token request failed: {r.get('message') or r.get('code')}")
        data = r.get("data", {})
        uid = data.get("uid")
        time_val = data.get("time")
        sign = data.get("sign")
        qrcode_img_url = f"https://qrcodeapi.115.com/api/1.0/{app}/1.0/qrcode/?uid={uid}"
        return {
            "uid": uid,
            "time": time_val,
            "sign": sign,
            "app": app,
            "qrcodeUrl": qrcode_img_url
        }

    @staticmethod
    async def poll_status_only(uid: str, time_val: int, sign: str, app: str = "tv", proxy: Optional[str] = None) -> Dict[str, Any]:
        """
        Lightweight poll: checks 115 QRCode scan status only.
        """
        url = f"https://qrcodeapi.115.com/api/1.0/{app}/1.0/status/?uid={uid}&time={time_val}&sign={sign}"
        resp = await Pan115QRLogin._request("GET", url, proxy)
        r = resp.json()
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
        if not state and code in [40199, 40198, -1]:
            return {"status": "expired", "message": "二维码已失效，请重新生成"}

        return {"status": "waiting", "message": "等待确认中..."}

    @staticmethod
    async def exchange_cookie(uid: str, time_val: int, sign: str, app: str = "tv", proxy: Optional[str] = None) -> Dict[str, Any]:
        """
        Exchanges a confirmed QR login token for 115 session Cookies.
        """
        status_url = f"https://qrcodeapi.115.com/api/1.0/{app}/1.0/status/?uid={uid}&time={time_val}&sign={sign}"
        login_url = f"https://passportapi.115.com/app/1.0/{app}/1.0/login/qrcode/"

        status_resp = await Pan115QRLogin._request("GET", status_url, proxy)
        status_json = status_resp.json()
        scan_status = Pan115QRLogin._extract_scan_status(status_json)

        if scan_status != 2 and not (status_json.get("state") and status_json.get("code") == 0):
            logger.warning("QR code was not confirmed before exchange (status=%s)", scan_status)

        form_data = {
            "account": uid,
            "app": app,
            "sign": sign,
            "time": str(time_val),
            "version": "1.0"
        }
        login_resp = await Pan115QRLogin._request("POST", login_url, proxy, data=form_data)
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
                    cookie_dict[k] = cookie.value
        except Exception as e:
            logger.warning("Error reading cookie jar: %s", e)

            # 3. Extract from JSON response payload
        try:
            res_json = login_resp.json()
            data_obj = res_json.get("data", {}) if isinstance(res_json, dict) else {}
            if isinstance(data_obj, dict):
                c_map = data_obj.get("cookie", data_obj)
                if isinstance(c_map, dict):
                    for k, v in c_map.items():
                        if k.upper() in ["UID", "CID", "SEID", "KID"] and v:
                            cookie_dict[k.upper()] = str(v)
        except Exception as e:
            logger.warning("Could not parse JSON from 115 login response: %s", e)

        cookie_parts = [f"{k}={v}" for k, v in cookie_dict.items()]
        cookie_str = "; ".join(cookie_parts)
        logger.info("115 cookie extracted successfully" if cookie_str else "115 cookie extraction returned empty")

        if not cookie_str or "UID=" not in cookie_str:
            raise Exception("Cookie 提取失败，未能获取有效的 UID/CID")

        return {
            "status": "success",
            "cookie": cookie_str,
            "message": "Cookie 获取成功！"
        }
